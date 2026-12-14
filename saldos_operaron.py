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
from dotenv import load_dotenv

AQUI = os.path.dirname(os.path.abspath(__file__))
# Busca el .env en la carpeta del script y en la de arriba (cohen-api/.env si está dentro de modules/)
for _env in (os.path.join(AQUI, "..", ".env"), os.path.join(AQUI, ".env")):
    if os.path.exists(_env):
        load_dotenv(_env, override=True)

TZ = ZoneInfo("America/Argentina/Buenos_Aires")

BO_URL = os.getenv("BO_URL", "https://byma.cohen.com.ar").rstrip("/")
BO_USUARIO = os.getenv("BO_USUARIO", "")
BO_CLAVE = os.getenv("BO_CLAVE", "")
BO_OTP_SECRET = os.getenv("BO_OTP_SECRET", "")
BO_CLIENT_ID = os.getenv("BO_CLIENT_ID", "Bursatil")  # lo usa la web del BO, no es secreto

SHEET_ID = os.getenv("SHEET_ID", "1lBrdARUWpD8ar_WyWFTlE9R5hbXwwArhyj4dC_qXcJU")
SHEET_HOJA = os.getenv("SHEET_HOJA", "saldos_cttes_operaron")
GOOGLE_SA_JSON = os.getenv("GOOGLE_SA_JSON", "")

ID_PESOS = 1
INCLUYE_CARTERA_PROPIA = os.getenv("INCLUYE_CARTERA_PROPIA", "false").lower() == "true"

ENCABEZADO = [
    "Fecha reporte",
    "Comitente",
    "Nombre",
    "Comercial",
    "Saldo a fecha",
    "Op. CI con boleto pendiente",
    "Rescates",
    "Saldo total",
    "ENTERO (saldo total)",
    "Actualizado",
]


# ---------------------------------------------------------------- 1. Login
def login_bo() -> requests.Session:
    """Entra al BO igual que la pantalla de login y devuelve una sesión con el token puesto."""
    faltan = [n for n, v in [("BO_USUARIO", BO_USUARIO), ("BO_CLAVE", BO_CLAVE),
                             ("BO_OTP_SECRET", BO_OTP_SECRET)] if not v]
    if faltan:
        raise RuntimeError(f"Faltan datos en el .env: {', '.join(faltan)}")

    s = requests.Session()
    datos = {
        "grant_type": "password",
        "username": BO_USUARIO,
        "password": BO_CLAVE,
        "codigo": pyotp.TOTP(BO_OTP_SECRET).now(),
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
    ahora = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    salida = []
    for d in datos:
        saldo_total = a_numero(d.get("saldoTotal"))
        salida.append([
            fecha,
            d.get("comitenteNumero"),
            d.get("comitenteDescripcion", ""),
            d.get("comercial", ""),
            a_numero(d.get("saldoAFecha")),
            a_numero(d.get("importeTotalOperacionesContadoInmediatoConBoletoPendiente")),
            a_numero(d.get("importeTotalRescates")),
            saldo_total,
            entero(saldo_total),
            ahora,
        ])
    salida.sort(key=lambda f: f[7])  # los más negativos arriba
    return salida


# ---------------------------------------------------------------- 4. Pegar en la planilla
def pegar_en_sheet(filas: list[list]) -> None:
    import gspread
    if not GOOGLE_SA_JSON or not os.path.exists(GOOGLE_SA_JSON):
        raise RuntimeError(f"No encuentro el archivo de la cuenta de servicio de Google: '{GOOGLE_SA_JSON}'")
    gc = gspread.service_account(filename=GOOGLE_SA_JSON)
    hoja = gc.open_by_key(SHEET_ID).worksheet(SHEET_HOJA)
    hoja.batch_clear([f"A:{chr(ord('A') + len(ENCABEZADO) - 1)}"])
    hoja.update(range_name="A1", values=[ENCABEZADO] + filas, value_input_option="RAW")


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
            pegar_en_sheet(filas)
        negativas = [f for f in filas if f[7] < 0]
        return {
            "ok": True,
            "fecha": fecha,
            "cuentas": len(filas),
            "en_negativo": len(negativas),
            "con_boleto_pendiente": sum(1 for f in filas if f[5] != 0),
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
        lineas.append(f"{f[1]:>7}  {str(f[2])[:38]:<38}  saldo total {f[7]:>18,.2f}   ENTERO {f[8]:>15,}")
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
