"""
Bot "Saldos de Comitentes que Operaron" (BO Cohen) -> hoja saldos_cttes_operaron

Qué hace (lo mismo que hace Fede a mano):
  1. Entra al BO de Cohen (usuario + clave + código del autenticador).
  2. Pide el reporte Monedas > Reportes > Saldos de Comitentes que Operaron, en PESOS.
  3. A cada cuenta le calcula =ENTERO(saldo) (igual que en Google Sheets).
  4. Pega todo en la hoja "saldos_cttes_operaron" de Tenencias_Cohen.

Formas de usarlo:
  python saldos_operaron.py --prueba        -> solo muestra en pantalla, NO toca la planilla
  python saldos_operaron.py                 -> corre completo y pega en la planilla
  python saldos_operaron.py --fecha 2026-12-10   -> para otro día

También trae un "blueprint" de Flask (al final) para dispararlo con un botón.
"""

import argparse
import math
import os
import sys
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pyotp
import requests
from dotenv import dotenv_values, load_dotenv

AQUI = os.path.dirname(os.path.abspath(__file__))
# Busca el .env en la carpeta del script y en la de arriba (cohen-api/.env si está dentro de modules/)
for _env in (os.path.join(AQUI, "..", ".env"), os.path.join(AQUI, ".env")):
    if os.path.exists(_env):
        load_dotenv(_env, override=True)

# Claves del BO, sin repetirlas en ningún lado. Se usan, en este orden:
#   1) las BYMA_... del .env de cohen-api (las que usa el bot de Aranceles)
#   2) las COHEN_... del .env del bot de conversión (~/conbot/.env)
_CONBOT_ENV = os.getenv("CONBOT_ENV", "/root/conbot/.env")
_conbot = dotenv_values(_CONBOT_ENV) if os.path.exists(_CONBOT_ENV) else {}

TZ = ZoneInfo("America/Argentina/Buenos_Aires")

BO_URL = os.getenv("BO_URL", "https://byma.cohen.com.ar").rstrip("/")
BO_USUARIO = os.getenv("BYMA_USERNAME") or _conbot.get("COHEN_USUARIO") or ""
BO_CLAVE = os.getenv("BYMA_PASSWORD") or _conbot.get("COHEN_CLAVE") or ""
BO_OTP_SECRET = os.getenv("BYMA_OTP_SECRET_B32") or _conbot.get("COHEN_2FA") or ""
# El código del BO cambia cada 30 segundos (verificado contra el autenticador del celular).
# Variable propia a propósito: no se usa BYMA_TOTP_PERIOD (dice 60 y no coincide).
BO_TOTP_PERIODO = int(os.getenv("SALDOS_TOTP_PERIODO", "30") or 30)
BO_CLIENT_ID = os.getenv("BO_CLIENT_ID", "Bursatil")  # lo usa la web del BO, no es secreto

SHEET_ID = os.getenv("SHEET_ID", "1lBrdARUWpD8ar_WyWFTlE9R5hbXwwArhyj4dC_qXcJU")
SHEET_HOJA = os.getenv("SHEET_HOJA", "saldos_cttes_operaron")
GOOGLE_SA_JSON = os.getenv("GOOGLE_SA_JSON", "/home/workspace/cohen-api/google-credentials.json")

ID_PESOS = 1
INCLUYE_CARTERA_PROPIA = os.getenv("INCLUYE_CARTERA_PROPIA", "false").lower() == "true"

# Mismo orden que la hoja de Fede: A..H = reporte del BO + ENTERO
ENCABEZADO = [
    "Comitente",
    "Nombre",
    "Moneda",
    "Saldo a Fecha",
    "Op. Contado Inmediato c/ boleto pendiente",
    "Rescates",
    "Saldo Total",
    "ENTERO",
]
# Índices de columnas (para no confundirse)
C_COMIT, C_NOMBRE, C_MON, C_SALDO, C_CI, C_RESC, C_TOTAL, C_ENT = range(8)


# ---------------------------------------------------------------- 1. Login
def _semilla_2fa(valor: str) -> str:
    """Acepta la semilla del autenticador en cualquiera de sus formas:
    texto base32, 'otpauth://...' o 'otpauth-migration://...' (exportado de Google Authenticator)."""
    import base64
    from urllib.parse import parse_qs, unquote, urlparse

    v = valor.strip()
    if v.startswith("otpauth://"):
        return parse_qs(urlparse(v).query)["secret"][0]
    if v.startswith("otpauth-migration://"):
        datos = base64.b64decode(unquote(parse_qs(urlparse(v).query)["data"][0]) + "==")

        def varint(b, i):
            n = s = 0
            while True:
                c = b[i]; i += 1
                n |= (c & 0x7F) << s; s += 7
                if c < 0x80:
                    return n, i

        def campos(b):
            i = 0
            while i < len(b):
                k, i = varint(b, i)
                num, tipo = k >> 3, k & 7
                if tipo == 0:
                    val, i = varint(b, i)
                elif tipo == 2:
                    largo, i = varint(b, i)
                    val, i = b[i:i + largo], i + largo
                else:
                    raise ValueError("Formato de 2FA no reconocido")
                yield num, val

        for num, val in campos(datos):
            if num == 1:  # primera cuenta del exportado
                for n2, v2 in campos(val):
                    if n2 == 1:
                        return base64.b32encode(v2).decode().rstrip("=")
        raise ValueError("No encontré la semilla dentro del otpauth-migration")
    return v.replace(" ", "")


def login_bo() -> requests.Session:
    """Entra al BO igual que la pantalla de login y devuelve una sesión con el token puesto."""
    faltan = [n for n, v in [("usuario (BYMA_USERNAME)", BO_USUARIO), ("clave (BYMA_PASSWORD)", BO_CLAVE),
                             ("2FA (BYMA_OTP_SECRET_B32)", BO_OTP_SECRET)] if not v]
    if faltan:
        raise RuntimeError(f"Falta {', '.join(faltan)} en cohen-api/.env (ni lo encontré en {_CONBOT_ENV})")

    s = requests.Session()
    datos = {
        "grant_type": "password",
        "username": BO_USUARIO,
        "password": BO_CLAVE,
        "codigo": pyotp.TOTP(_semilla_2fa(BO_OTP_SECRET), interval=BO_TOTP_PERIODO).now(),
        "client_id": BO_CLIENT_ID,
    }
    r = s.post(f"{BO_URL}/token", data=datos, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Login al BO falló ({r.status_code}): {r.text[:300]}")
    token = r.json().get("access_token")
    if not token:
        raise RuntimeError("Login al BO: la respuesta no trajo token")
    s.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    return s


# ---------------------------------------------------------------- 2. Traer reporte
def traer_reporte(s: requests.Session, fecha: str) -> list[dict]:
    """Trae TODAS las cuentas que operaron en pesos para la fecha (YYYY-MM-DD)."""
    filas, skip, tanda = [], 0, 500
    while True:
        cuerpo = {
            "skip": skip,
            "take": tanda,
            "currentPage": skip // tanda + 1,
            "comitentes": [],
            "comerciales": [],
            "asesores": [],
            "idMoneda": ID_PESOS,
            "fecha": f"{fecha}T00:00:00-03:00",
            "incluyeCarteraPropia": INCLUYE_CARTERA_PROPIA,
            "monedaDescripcion": "Pesos",
        }
        r = s.post(f"{BO_URL}/api/reporteSaldosComitentesQueOperaron/list", json=cuerpo, timeout=60)
        r.raise_for_status()
        js = r.json()
        datos = js.get("data") or []
        filas.extend(datos)
        total = js.get("totalCount", len(filas))
        skip += tanda
        if not datos or len(filas) >= total:
            return filas


# ---------------------------------------------------------------- 3. Cálculo
def a_numero(v) -> float:
    """El BO ya manda números (ej. -722293841.91). Por las dudas, también entiende '1.234,56'."""
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace("$", "").replace(" ", "")
    if "," in t:  # formato argentino: punto = miles, coma = decimales
        t = t.replace(".", "").replace(",", ".")
    return float(t)


def entero(x: float) -> int:
    """Igual que =ENTERO() de Sheets/Excel: redondea hacia abajo. -1500,20 -> -1501 ; 1500,80 -> 1500."""
    return math.floor(x)


def armar_filas(datos: list[dict], fecha: str) -> list[list]:
    salida = []
    for d in datos:
        saldo_total = a_numero(d.get("saldoTotal"))
        salida.append([
            d.get("comitenteNumero"),
            d.get("comitenteDescripcion", ""),
            d.get("monedaDescripcion", "Pesos"),
            a_numero(d.get("saldoAFecha")),
            a_numero(d.get("importeTotalOperacionesContadoInmediatoConBoletoPendiente")),
            a_numero(d.get("importeTotalRescates")),
            saldo_total,
            entero(saldo_total),
        ])
    salida.sort(key=lambda f: f[C_TOTAL])  # los más negativos arriba
    return salida


def lista_mesa(filas: list[list]) -> list[list]:
    """La lista que se copia para la mesa: solo cuentas en negativo -> comitente, nombre, ENTERO."""
    return [[f[C_COMIT], f[C_NOMBRE], f[C_ENT]] for f in filas if f[C_TOTAL] < 0]


# ---------------------------------------------------------------- 4. Pegar en la planilla
def pegar_en_sheet(filas: list[list], fecha: str) -> None:
    """Deja la hoja así:
       A:H  -> reporte completo (igual que lo pega Fede) con ENTERO en H
       J:L  -> PARA LA MESA: solo las cuentas en negativo (comitente, nombre, ENTERO)
       N1:N2 -> fecha del reporte y hora de actualización
    """
    import gspread
    if not GOOGLE_SA_JSON or not os.path.exists(GOOGLE_SA_JSON):
        raise RuntimeError(f"No encuentro el archivo de la cuenta de servicio de Google: '{GOOGLE_SA_JSON}'")
    gc = gspread.service_account(filename=GOOGLE_SA_JSON)
    hoja = gc.open_by_key(SHEET_ID).worksheet(SHEET_HOJA)

    mesa = lista_mesa(filas)
    ahora = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    fecha_ar = datetime.strptime(fecha, "%Y-%m-%d").strftime("%d/%m/%Y")

    hoja.batch_clear(["A:N"])
    hoja.batch_update([
        {"range": "A1", "values": [ENCABEZADO] + filas},
        {"range": "J1", "values": [["PARA LA MESA", "Nombre", "ENTERO"]] + (mesa or [["(ninguna cuenta en negativo)", "", ""]])},
        {"range": "N1", "values": [[f"Reporte del {fecha_ar}"], [f"Actualizado {ahora}"]]},
    ], value_input_option="RAW")
    hoja.format("D:G", {"numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"}})
    hoja.format("H:H", {"numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"}})
    hoja.format("L:L", {"numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"}})
    hoja.format("A1:L1", {"textFormat": {"bold": True}})


# ---------------------------------------------------------------- Todo junto
_candado = threading.Lock()


def ejecutar(fecha: str | None = None, prueba: bool = False) -> dict:
    """Corre el proceso completo. Devuelve un resumen."""
    if not _candado.acquire(blocking=False):
        return {"ok": False, "error": "Ya hay una corrida en curso, probá en un minuto"}
    try:
        fecha = fecha or datetime.now(TZ).strftime("%Y-%m-%d")
        s = login_bo()
        datos = traer_reporte(s, fecha)
        filas = armar_filas(datos, fecha)
        if not prueba:
            pegar_en_sheet(filas, fecha)
        negativas = lista_mesa(filas)
        return {
            "ok": True,
            "fecha": fecha,
            "cuentas": len(filas),
            "en_negativo": len(negativas),
            "con_boleto_pendiente": sum(1 for f in filas if f[C_CI] != 0),
            "pegado_en_sheet": not prueba,
            "filas": filas,
        }
    finally:
        _candado.release()


def texto_resumen(res: dict) -> str:
    if not res.get("ok"):
        return f"ERROR: {res.get('error')}"
    lineas = [f"Saldos en pesos de cuentas que operaron - {res['fecha']}",
              f"{res['cuentas']} cuentas | {res['en_negativo']} en negativo | "
              f"{res['con_boleto_pendiente']} con boleto CI pendiente", ""]
    for f in res["filas"]:
        lineas.append(f"{f[C_COMIT]:>7}  {str(f[C_NOMBRE])[:38]:<38}  saldo total {f[C_TOTAL]:>18,.2f}   ENTERO {f[C_ENT]:>15,}")
    lineas += ["", "PARA LA MESA:"] + [f"{c}  {str(n)[:38]:<38}  {e:,}" for c, n, e in lista_mesa(res["filas"])]
    if not res.get("en_negativo"):
        lineas.append("(ninguna cuenta en negativo)")
    if res.get("pegado_en_sheet"):
        lineas.append(f"\nPegado en la hoja '{SHEET_HOJA}'.")
    return "\n".join(lineas)


# ---------------------------------------------------------------- Botón (Flask)
def crear_blueprint():
    """Endpoint para dispararlo con un clic. Protegido con la clave SALDOS_CLAVE del .env."""
    from flask import Blueprint, jsonify, request

    bp = Blueprint("saldos_operaron", __name__)

    @bp.route("/api/saldos-operaron/ejecutar", methods=["POST", "GET"])
    def _ejecutar():
        clave = os.getenv("SALDOS_CLAVE", "")
        if not clave or request.headers.get("X-Clave") != clave:
            return jsonify({"ok": False, "error": "clave incorrecta"}), 401
        try:
            res = ejecutar(fecha=request.args.get("fecha"),
                           prueba=request.args.get("prueba") == "1")
        except Exception as e:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(e)}), 500
        res.pop("filas", None)
        return jsonify(res), (200 if res.get("ok") else 409)

    return bp


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Saldos de comitentes que operaron -> Google Sheet")
    p.add_argument("--fecha", help="YYYY-MM-DD (por defecto hoy)")
    p.add_argument("--prueba", action="store_true", help="no pega en la planilla, solo muestra")
    a = p.parse_args()
    try:
        r = ejecutar(fecha=a.fecha, prueba=a.prueba)
    except Exception as e:  # noqa: BLE001
        print(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S} ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(texto_resumen(r))
    sys.exit(0 if r.get("ok") else 1)
