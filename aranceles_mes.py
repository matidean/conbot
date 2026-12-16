"""
Bot "Aranceles de Comitentes" del mes (BO Cohen) -> ReferidosCohen (libro Egresos QTM)

Qué hace (lo mismo que hacés vos a mano después del cierre):
  1. Entra al BO de Cohen (usuario + clave + código del autenticador), igual que el bot de saldos.
  2. Pide Operaciones > Aranceles de Comitentes, por Concertación, del 1 al último día del mes,
     y baja el mismo Excel que bajás con el botón "Excel".
  3. A cada fila le agrega tus columnas: Duration_cliente, % Aplicable (70% Nuevo / 50% resto),
     Total QTM, Dólar MEP (cierre del último día hábil), Total QTM Ars, Período, Dolarizado.
  4. Lo pega en la pestaña ReferidosCohen. Si ese mes ya estaba, lo reemplaza (nunca duplica).
  5. Deja el resumen para facturar en la pestaña Factura_Cohen (una fila por mes).

Formas de usarlo:
  python aranceles_mes.py --prueba              -> mes anterior, solo muestra, NO toca la planilla
  python aranceles_mes.py                       -> mes anterior, completo
  python aranceles_mes.py --mes 2026-11         -> un mes puntual
  python aranceles_mes.py --mes 2026-11 --mep 1480.5   -> forzando el MEP a mano

También trae un "blueprint" de Flask (al final) para dispararlo con el botón de la planilla.
"""

import argparse
import base64
import io
import os
import sys
import threading
from calendar import monthrange
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pyotp
import requests
from dotenv import dotenv_values, load_dotenv

AQUI = os.path.dirname(os.path.abspath(__file__))
for _env in (os.path.join(AQUI, "..", ".env"), os.path.join(AQUI, ".env")):
    if os.path.exists(_env):
        load_dotenv(_env, override=True)

# Mismas claves del BO que usa el bot de saldos (no se repiten en ningún lado):
#   1) BYMA_... del .env de cohen-api   2) COHEN_... del .env del bot de conversiones
_CONBOT_ENV = os.getenv("CONBOT_ENV", "/root/conbot/.env")
_conbot = dotenv_values(_CONBOT_ENV) if os.path.exists(_CONBOT_ENV) else {}

TZ = ZoneInfo("America/Argentina/Buenos_Aires")
BO_URL = os.getenv("BO_URL", "https://byma.cohen.com.ar").rstrip("/")
BO_USUARIO = os.getenv("BYMA_USERNAME") or _conbot.get("COHEN_USUARIO") or ""
BO_CLAVE = os.getenv("BYMA_PASSWORD") or _conbot.get("COHEN_CLAVE") or ""
BO_OTP_SECRET = os.getenv("BYMA_OTP_SECRET_B32") or _conbot.get("COHEN_2FA") or ""
BO_CLIENT_ID = os.getenv("BO_CLIENT_ID", "Bursatil")

# Planilla destino
EGRESOS_SHEET_ID = os.getenv("EGRESOS_SHEET_ID", "1SMnW7dhD2-BOE59v6z03qCiLgK4y28pYMJH_jQckEmA")
HOJA_DATOS = os.getenv("ARANCELES_HOJA", "ReferidosCohen")
HOJA_FACTURA = os.getenv("ARANCELES_HOJA_FACTURA", "Factura_Cohen")
GOOGLE_SA_JSON = os.getenv("GOOGLE_SA_JSON", "/home/workspace/cohen-api/google-credentials.json")

# Reglas de QTM (las mismas fórmulas de ReferidosCohen)
PCT_NUEVO = 0.7
PCT_RESTO = 0.5
IVA = 0.21
TIPOS_QUE_COBRAN = ("Boletos", "Aranceles")

COLS_ORIGEN = [
    "Comitente - Número", "Comitente - Descripción", "Perfil Comercial", "Comercial",
    "Perfil de Asesor", "Asesor", "Fecha Ingreso", "Antigüedad", "Moneda",
    "Fecha de Concertación", "Fecha de Vencimiento", "Arancel", "Tipo", "Descripcion", "Mercado",
]
COLS_CALCULO = ["Duration_cliente", "% Aplicable", "Total QTM", "Dolar MEP",
                "Total QTM Ars", "Período", "Dolarizado"]
ENCABEZADO_FACTURA = ["Período", "Pesos neto", "Pesos IVA", "Pesos TOTAL A FACTURAR",
                      "USD neto", "USD IVA", "USD TOTAL A FACTURAR", "MEP cierre",
                      "Todo en pesos (ref.)", "Movimientos", "Actualizado"]


# ---------------------------------------------------------------- 1. Login (igual que saldos)
def login_bo() -> requests.Session:
    faltan = [n for n, v in [("usuario", BO_USUARIO), ("clave", BO_CLAVE),
                             ("semilla del autenticador", BO_OTP_SECRET)] if not v]
    if faltan:
        raise RuntimeError(f"Faltan datos del BO en el .env: {', '.join(faltan)}")
    s = requests.Session()
    datos = {"grant_type": "password", "username": BO_USUARIO, "password": BO_CLAVE,
             "codigo": pyotp.TOTP(BO_OTP_SECRET).now(), "client_id": BO_CLIENT_ID}
    r = s.post(f"{BO_URL}/token", data=datos, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Login al BO falló ({r.status_code}): {r.text[:300]}")
    token = r.json().get("access_token")
    if not token:
        raise RuntimeError("Login al BO: la respuesta no trajo token")
    s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})
    return s


# ---------------------------------------------------------------- 2. Bajar el Excel del mes
def _iso_dia(d: date) -> str:
    # La pantalla manda la fecha a la medianoche de Argentina (= 03:00 UTC)
    return f"{d.isoformat()}T03:00:00.000Z"


def bajar_excel(s: requests.Session, desde: date, hasta: date) -> bytes:
    """Hace lo mismo que la pantalla: Buscar por Concertación + botón Excel."""
    consulta = {
        "skip": 0, "take": 20, "currentPage": 1,
        "order": [{"property": "fechaConcertacion", "descending": False}],
        "idPerfil": None, "idMoneda": None, "idTipo": None, "codigoTipo": None,
        "porFecha": "Concertacion",
        "fechaDesde": _iso_dia(desde), "fechaHasta": _iso_dia(hasta),
        "comitentes": [], "comerciales": [], "asesores": [],
        "incluyeMovimientosAnulados": False, "soloSenebi": False,
        "idReporteTipo": 1,  # 1 = Excel
    }
    r = s.post(f"{BO_URL}/api/comitenteArancel/exportComitenteAranceles", json=consulta, timeout=180)
    if r.status_code != 200:
        raise RuntimeError(f"El BO no generó el Excel ({r.status_code}): {r.text[:300]}")
    archivo = r.json()
    guid, nombre = archivo.get("guid"), archivo.get("fileName")
    if not guid:
        raise RuntimeError(f"El BO no devolvió el archivo: {str(archivo)[:300]}")
    r = s.get(f"{BO_URL}/api/temp/getfile", params={"guid": guid, "fileName": nombre}, timeout=180)
    r.raise_for_status()
    if r.content[:2] == b"PK":  # ya vino el Excel crudo
        return r.content
    contenido = r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
    return base64.b64decode(str(contenido).strip().strip('"'))


def leer_excel(contenido: bytes) -> list[dict]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(contenido), data_only=True, read_only=True)
    filas = list(wb.worksheets[0].iter_rows(values_only=True))
    for i, fila in enumerate(filas[:10]):  # busca la fila de títulos
        cab = [str(c).strip() if c is not None else "" for c in fila]
        if "Comitente - Número" in cab:
            salida = []
            for f in filas[i + 1:]:
                d = dict(zip(cab, f))
                if d.get("Comitente - Número") not in (None, ""):
                    salida.append(d)
            return salida
    raise RuntimeError("El Excel del BO no tiene la columna 'Comitente - Número'")


# ---------------------------------------------------------------- 3. Cálculo (tus fórmulas)
def a_fecha(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if v in (None, ""):
        return None
    t = str(v).strip().split(" ")[0]
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    return None


def a_numero(v) -> float:
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace("$", "").replace(" ", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    return float(t)


def calcular(datos: list[dict], mep: float, periodo: date) -> list[dict]:
    salida = []
    for d in datos:
        f_ing, f_conc = a_fecha(d.get("Fecha Ingreso")), a_fecha(d.get("Fecha de Concertación"))
        arancel = a_numero(d.get("Arancel"))
        moneda = str(d.get("Moneda") or "").strip()
        pct = PCT_NUEVO if str(d.get("Antigüedad") or "").strip() == "Nuevo" else PCT_RESTO
        total_qtm = arancel * pct if str(d.get("Tipo") or "").strip() in TIPOS_QUE_COBRAN else 0.0
        es_pesos = moneda == "Pesos"
        fila = dict(d)
        fila.update({
            "Fecha Ingreso": f_ing, "Fecha de Concertación": f_conc,
            "Fecha de Vencimiento": a_fecha(d.get("Fecha de Vencimiento")), "Arancel": arancel,
            "Duration_cliente": (f_conc - f_ing).days if (f_ing and f_conc) else "",
            "% Aplicable": pct, "Total QTM": total_qtm, "Dolar MEP": mep,
            "Total QTM Ars": total_qtm if es_pesos else total_qtm * mep,
            "Período": periodo,
            "Dolarizado": total_qtm / mep if es_pesos else total_qtm,
        })
        salida.append(fila)
    return salida


def resumir(filas: list[dict], mep: float) -> dict:
    ars = sum(f["Total QTM"] for f in filas if f["Moneda"] == "Pesos")
    usd = sum(f["Total QTM"] for f in filas if f["Moneda"] != "Pesos")
    return {"pesos_neto": round(ars, 2), "usd_neto": round(usd, 2), "mep": mep,
            "todo_en_pesos": round(ars + usd * mep, 2), "movimientos": len(filas)}


# ---------------------------------------------------------------- 4. MEP de cierre
def mep_cierre(hasta: date) -> float:
    """Dólar MEP (bolsa, venta) del último día hábil del mes."""
    r = requests.get("https://api.argentinadatos.com/v1/cotizaciones/dolares/bolsa", timeout=30)
    r.raise_for_status()
    tope = hasta.isoformat()
    previos = [x for x in r.json() if x.get("fecha", "") <= tope]
    if not previos:
        raise RuntimeError("No encontré el MEP de cierre. Corrélo con --mep a mano.")
    return float(max(previos, key=lambda x: x["fecha"])["venta"])


# ---------------------------------------------------------------- 5. Pegar en la planilla
def _serial(d: date) -> int:
    return (d - date(1899, 12, 30)).days


def _celda(v):
    if isinstance(v, date):
        return v.strftime("%d/%m/%Y")
    return "" if v is None else v


def pegar_en_sheet(filas: list[dict], periodo: date, resumen: dict) -> int:
    import gspread
    if not os.path.exists(GOOGLE_SA_JSON):
        raise RuntimeError(f"No encuentro el archivo de la cuenta de Google: '{GOOGLE_SA_JSON}'")
    libro = gspread.service_account(filename=GOOGLE_SA_JSON).open_by_key(EGRESOS_SHEET_ID)
    hoja = libro.worksheet(HOJA_DATOS)

    # a) Si el mes ya estaba cargado, lo saco (columna U = Período)
    col_u = hoja.col_values(21, value_render_option="UNFORMATTED_VALUE")
    buscado = _serial(periodo)
    filas_mes = [i + 1 for i, v in enumerate(col_u) if i > 0 and isinstance(v, (int, float)) and int(v) == buscado]
    bloques = []
    for n in filas_mes:
        if bloques and bloques[-1][1] == n - 1:
            bloques[-1][1] = n
        else:
            bloques.append([n, n])
    if bloques:
        pedidos = [{"deleteDimension": {"range": {"sheetId": hoja.id, "dimension": "ROWS",
                                                  "startIndex": a - 1, "endIndex": b}}}
                   for a, b in reversed(bloques)]
        libro.batch_update({"requests": pedidos})

    # b) Pego las filas nuevas debajo del último comitente (columna A).
    #    Si hay fórmulas arrastradas más abajo sin datos, las pisa con los valores.
    valores = [[_celda(f.get(c)) for c in COLS_ORIGEN + COLS_CALCULO] for f in filas]
    for v in valores:
        v[0] = str(v[0])
    inicio = len(hoja.col_values(1)) + 1
    faltan_filas = inicio + len(valores) - 1 - hoja.row_count
    if faltan_filas > 0:
        hoja.add_rows(faltan_filas)
    hoja.update(range_name=f"A{inicio}", values=valores, value_input_option="USER_ENTERED")

    # c) Resumen para facturar (una fila por mes en Factura_Cohen)
    try:
        hf = libro.worksheet(HOJA_FACTURA)
    except gspread.WorksheetNotFound:
        hf = libro.add_worksheet(HOJA_FACTURA, rows=200, cols=len(ENCABEZADO_FACTURA))
        hf.update(range_name="A1", values=[ENCABEZADO_FACTURA])
    p, u = resumen["pesos_neto"], resumen["usd_neto"]
    fila_res = [periodo.strftime("%m/%Y"), p, round(p * IVA, 2), round(p * (1 + IVA), 2),
                u, round(u * IVA, 2), round(u * (1 + IVA), 2), resumen["mep"],
                resumen["todo_en_pesos"], resumen["movimientos"],
                datetime.now(TZ).strftime("%d/%m/%Y %H:%M")]
    existentes = hf.col_values(1)
    donde = existentes.index(fila_res[0]) + 1 if fila_res[0] in existentes else len(existentes) + 1
    hf.update(range_name=f"A{donde}", values=[fila_res], value_input_option="RAW")
    return sum(b - a + 1 for a, b in bloques)


# ---------------------------------------------------------------- Todo junto
_candado = threading.Lock()


def mes_anterior() -> str:
    hoy = datetime.now(TZ).date()
    return (hoy.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def ejecutar(mes: str | None = None, prueba: bool = False, mep: float | None = None) -> dict:
    if not _candado.acquire(blocking=False):
        return {"ok": False, "error": "Ya hay una corrida en curso, probá en un minuto"}
    try:
        mes = mes or mes_anterior()
        anio, m = (int(x) for x in mes.split("-"))
        desde = date(anio, m, 1)
        hasta = date(anio, m, monthrange(anio, m)[1])
        hoy = datetime.now(TZ).date()
        if hasta > hoy:
            hasta = hoy  # mes en curso: hasta hoy
        s = login_bo()
        datos = leer_excel(bajar_excel(s, desde, hasta))
        if not datos:
            return {"ok": False, "error": f"El BO no trajo aranceles para {mes}"}
        mep = mep or mep_cierre(hasta)
        filas = calcular(datos, mep, desde)
        res = resumir(filas, mep)
        reemplazadas = 0 if prueba else pegar_en_sheet(filas, desde, res)
        res.update({"ok": True, "mes": mes, "desde": desde.isoformat(), "hasta": hasta.isoformat(),
                    "pegado_en_sheet": not prueba, "filas_reemplazadas": reemplazadas})
        return res
    finally:
        _candado.release()


def texto_resumen(r: dict) -> str:
    if not r.get("ok"):
        return f"ERROR: {r.get('error')}"
    return (f"Aranceles {r['mes']} ({r['desde']} al {r['hasta']}) - {r['movimientos']} movimientos\n"
            f"MEP cierre: {r['mep']:,.2f}\n"
            f"A FACTURAR A COHEN (neto sin IVA):\n"
            f"  Pesos:   $ {r['pesos_neto']:,.2f}   (con IVA $ {r['pesos_neto'] * (1 + IVA):,.2f})\n"
            f"  Dólares: USD {r['usd_neto']:,.2f}   (con IVA USD {r['usd_neto'] * (1 + IVA):,.2f})\n"
            + ("Pegado en ReferidosCohen y Factura_Cohen." if r["pegado_en_sheet"]
               else "PRUEBA: no se tocó la planilla."))


# ---------------------------------------------------------------- Botón (Flask)
def crear_blueprint():
    from flask import Blueprint, jsonify, request

    bp = Blueprint("aranceles_mes", __name__)

    @bp.route("/api/aranceles-mes/ejecutar", methods=["POST", "GET"])
    def _ejecutar():
        clave = os.getenv("ARANCELES_CLAVE") or os.getenv("SALDOS_CLAVE", "")
        if not clave or request.headers.get("X-Clave") != clave:
            return jsonify({"ok": False, "error": "clave incorrecta"}), 401
        try:
            mep = request.args.get("mep")
            res = ejecutar(mes=request.args.get("mes"), prueba=request.args.get("prueba") == "1",
                           mep=float(mep) if mep else None)
        except Exception as e:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(e)}), 500
        return jsonify(res), (200 if res.get("ok") else 409)

    return bp


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Aranceles del mes (BO Cohen) -> ReferidosCohen")
    p.add_argument("--mes", help="AAAA-MM (por defecto, el mes anterior)")
    p.add_argument("--mep", type=float, help="forzar el dólar MEP a mano")
    p.add_argument("--prueba", action="store_true", help="no toca la planilla, solo muestra")
    a = p.parse_args()
    try:
        r = ejecutar(mes=a.mes, prueba=a.prueba, mep=a.mep)
    except Exception as e:  # noqa: BLE001
        print(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S} ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S}")
    print(texto_resumen(r))
    sys.exit(0 if r.get("ok") else 1)
