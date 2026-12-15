import xml.etree.ElementTree as ET
import unicodedata
import json
import re
from html.parser import HTMLParser
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# MR. BLACK RIVER MONITOR
# Fuente: Servicio de Hidrografia Naval

URL_SHN = "https://www.hidro.gob.ar/RSS/AHrss.asp"
URL_PRONOSTICO_SHN = "https://www.hidro.gov.ar/oceanografia/pronostico.asp"

ARCHIVO = Path("ultimo_estado.json")
HISTORIAL = Path("historial_san_fernando.json")
PRONOSTICO = Path("pronostico_san_fernando.json")

UMBRAL_ALERTA = 0.50
UMBRAL_ANTIGUEDAD_SHN_MIN = 60

ZONA_ARGENTINA = ZoneInfo("America/Argentina/Buenos_Aires")


def descargar(url, evitar_cache=False):
    if evitar_cache:
        separador = "&" if "?" in url else "?"
        url = (
            f"{url}{separador}_mrblack_ts="
            f"{int(datetime.now(timezone.utc).timestamp())}"
        )

    solicitud = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
            "Cache-Control": "no-cache, no-store, max-age=0",
            "Pragma": "no-cache"
        }
    )

    with urllib.request.urlopen(solicitud, timeout=30) as respuesta:
        return respuesta.read()


def normalizar_columna(texto):
    texto = unicodedata.normalize("NFKD", texto or "")
    return "".join(
        c for c in texto if not unicodedata.combining(c)
    ).casefold().strip()


import shutil
import subprocess
from html import unescape
import time
import socket


def pagina_shn(nombre):
    driver = shutil.which("chromedriver")
    if not driver:
        raise RuntimeError("Falta chromedriver en el entorno de ejecución")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        puerto = sock.getsockname()[1]
    base = f"http://127.0.0.1:{puerto}"

    def api(ruta, datos=None):
        req = urllib.request.Request(base + ruta,
            data=None if datos is None else json.dumps(datos).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=35) as resp:
                return json.load(resp)["value"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(e.read().decode(errors="replace")[:400]) from e

    proc = subprocess.Popen([driver, f"--port={puerto}"], stdout=subprocess.DEVNULL)
    sesion = None
    try:
        for _ in range(50):
            try:
                if api("/status")["ready"]:
                    break
            except OSError:
                pass
            time.sleep(.1)
        opciones = {"browserName": "chrome", "pageLoadStrategy": "eager",
                    "timeouts": {"pageLoad": 30000},
                    "goog:chromeOptions": {"args": ["--headless", "--disable-dev-shm-usage",
                                                     "--window-size=1440,1000"]}}
        sesion = "/session/" + api("/session", {"capabilities": {"alwaysMatch": opciones}})["sessionId"]
        api(sesion + "/url", {"url": "https://www.hidro.gob.ar/oceanografia/" + nombre + ".asp"})
        limite = time.monotonic() + 30
        muestra = ""
        while time.monotonic() < limite:
            texto, tabla = api(sesion + "/execute/sync", {
                "script": """
                    const m = document.querySelector('main') || document.body;
                    return [m.innerText, Array.from(m.querySelectorAll('table'))
                       .filter(t=>t.getClientRects().length).map(t=>t.outerHTML).join(' ')];
                """, "args": []})
            muestra = " ".join(texto.split())[:650]
            try:
                if nombre == "AlturasMareas":
                    lineas = alturas_web(texto, datetime.now(ZONA_ARGENTINA))
                    if len(lineas.splitlines()) >= 3 or time.monotonic() + 2 >= limite:
                        return texto
                else:
                    html = texto.split("Valores corregidos")[0] + "\n" + tabla
                    extraer_pronostico_shn(html)
                    return html
            except ValueError as exc:
                muestra += " | " + str(exc)
            time.sleep(1)
        raise RuntimeError(f"{nombre} sin datos reconocibles tras 30 s. Texto visible: {muestra}")
    finally:
        if sesion:
            try:
                urllib.request.urlopen(urllib.request.Request(base + sesion, method="DELETE"), timeout=4).close()
            except OSError:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def alturas_web(html, ahora):
    texto = normalizar_columna(unescape(re.sub(r"<[^>]+>", " ", html)))
    texto = " ".join(texto.split())
    patron = (r"\b(san fernando|martin garcia|pilote norden)\s*(?:\(\s*\*+\s*\))?\s*"
              r"([+-]?\d+(?:[.,]\d+)?)\s*m\s*(\d{2}/\d{2})\s+(\d{2}:\d{2})\b")
    lineas = []
    for nombre, altura, dia, hora in re.findall(patron, texto):
        for anio in (ahora.year, ahora.year - 1, ahora.year + 1):
            try:
                fecha = datetime.strptime(f"{dia}/{anio} {hora}", "%d/%m/%Y %H:%M")
            except ValueError:
                continue
            edad = ahora - fecha.replace(tzinfo=ZONA_ARGENTINA)
            if timedelta(minutes=-2) <= edad <= timedelta(hours=24) and -5 < float(altura.replace(",", ".")) < 10:
                lineas.append(f"{nombre}: {altura} m ({dia}/{anio} {hora})")
                break
    if not lineas:
        raise ValueError("Web SHN sin alturas recientes reconocibles")
    return "\n".join(lineas)


def consultar_estaciones_shn():
    try:
        return leer_estaciones(texto_rss())
    except (OSError, ET.ParseError, RuntimeError, ValueError) as error:
        print("Alturas RSS:", error, "Consultando web SHN")
        return leer_estaciones(alturas_web(pagina_shn("AlturasMareas"), datetime.now(ZONA_ARGENTINA)))


def texto_rss():
    contenido = descargar(URL_SHN)
    item = ET.fromstring(contenido).find("./channel/item")
    if item is None or not item.findtext("description"):
        raise RuntimeError("RSS SHN sin datos")
    return normalizar_columna(item.findtext("description"))


def leer_estaciones(texto):
    estaciones = {
        "san_fernando": ("San Fernando", ["san fernando"]),
        "pilote_norden": ("Pilote Norden", ["pilote norden"]),
        "martin_garcia": ("Martín García", ["martin garcia"]),
    }
    mediciones = {}
    disponibles = set()
    ahora = datetime.now(ZONA_ARGENTINA)
    for clave, (nombre, alternativas) in estaciones.items():
        ruta = Path(f"historial_{clave}.json")
        anteriores = json.loads(ruta.read_text(encoding="utf-8"))["mediciones"] if ruta.exists() else []
        if not isinstance(anteriores, list):
            raise ValueError(f"Historial invalido: {clave}")
        por_fecha = {d["fecha"]: d for d in anteriores}
        patron = re.escape(alternativas[0]) + r"[^:<]*:\s*(-?\d+(?:[.,]\d+)?)\s*m\s*\((\d{2}/\d{2}/\d{4} \d{2}:\d{2})\)"
        m = re.search(patron, texto)
        if m:
            altura = float(m.group(1).replace(",", "."))
            fecha = datetime.strptime(m.group(2), "%d/%m/%Y %H:%M")
            if -5 < altura < 10 and fecha.replace(tzinfo=ZONA_ARGENTINA) <= ahora + timedelta(minutes=2):
                por_fecha[fecha.isoformat()] = {"fecha": fecha.isoformat(), "altura_m": altura}
                disponibles.add(clave)
        mediciones[clave] = sorted(por_fecha.values(), key=lambda d: d["fecha"])
    if not disponibles:
        raise RuntimeError("RSS SHN sin mediciones validas")

    resultado = {}
    ahora = datetime.now(ZONA_ARGENTINA)

    for clave, (nombre, _) in estaciones.items():
        datos = sorted(
            mediciones[clave],
            key=lambda x: x["fecha"]
        )

        if not datos or clave not in disponibles:
            resultado[clave] = None
            print(
                f"AVISO SHN: {nombre} "
                "sin mediciones disponibles"
            )
            continue

        ultimo = datos[-1]
        anterior = datos[-2] if len(datos) > 1 else None

        diferencia = (
            round(
                ultimo["altura_m"] - anterior["altura_m"],
                2
            )
            if anterior else None
        )

        tendencia = (
            "SIN DATOS ANTERIORES" if diferencia is None else
            "SUBIENDO" if diferencia > 0 else
            "BAJANDO" if diferencia < 0 else
            "ESTABLE"
        )

        fecha_ultima = datetime.fromisoformat(
            ultimo["fecha"]
        ).replace(tzinfo=ZONA_ARGENTINA)

        antiguedad = round(
            (ahora - fecha_ultima).total_seconds() / 60,
            1
        )

        resultado[clave] = {
            "estacion": nombre,
            "fuente": "Servicio de Hidrografia Naval",
            "altura_m": ultimo["altura_m"],
            "fecha_medicion": ultimo["fecha"],
            "altura_anterior_m": (
                anterior["altura_m"] if anterior else None
            ),
            "diferencia_m": diferencia,
            "tendencia": tendencia,
            "antiguedad_min": antiguedad,
            "medicion_antigua": (
                antiguedad > UMBRAL_ANTIGUEDAD_SHN_MIN
            ),
            "umbral_antiguedad_min": (
                UMBRAL_ANTIGUEDAD_SHN_MIN
            ),
            "cantidad_mediciones": len(datos),
        }

        print(
            f"SHN {nombre}: {ultimo['altura_m']} m; "
            f"Fecha: {ultimo['fecha']}; "
            f"Tendencia: {tendencia}"
        )

    if not any(resultado.values()):
        raise RuntimeError(
            "SHN no devolvio mediciones "
            "para ninguna de las tres estaciones"
        )

    return resultado, mediciones


class LectorTablasSHN(HTMLParser):
    """Extrae filas de tablas HTML."""

    def __init__(self):
        super().__init__()
        self.filas = []
        self.en_fila = False
        self.en_celda = False
        self.celdas = []
        self.texto_celda = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.en_fila = True
            self.celdas = []

        elif tag in ("td", "th") and self.en_fila:
            self.en_celda = True
            self.texto_celda = []

    def handle_data(self, data):
        if self.en_celda:
            self.texto_celda.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.en_celda:
            self.celdas.append(
                " ".join("".join(self.texto_celda).split())
            )
            self.en_celda = False

        elif tag == "tr" and self.en_fila:
            if self.celdas:
                self.filas.append(self.celdas)

            self.en_fila = False


def extraer_pronostico_shn(html, ahora=None):
    """Lee solo el boletin oficial vigente."""

    ahora = ahora or datetime.now(ZONA_ARGENTINA)

    texto = re.sub(r"<[^>]+>", " ", html)
    texto = " ".join(texto.replace("&nbsp;", " ").split())

    patron = (
        r"V[AÁ]LIDO\s+DESDE\s+LAS\s+(\d{1,2}:\d{2})\s*Hs\s*DE\s*"
        r"(\d{1,2}/\d{1,2}/\d{4})\s+HASTA\s+LAS\s+"
        r"(\d{1,2}:\d{2})\s*Hs\s*DE\s*(\d{1,2}/\d{1,2}/\d{4})"
    )

    m = re.search(patron, texto, re.IGNORECASE)

    if not m:
        raise ValueError(
            "No se pudo leer el período de validez del boletín SHN"
        )

    def fecha(d, h):
        return datetime.strptime(
            d + " " + h,
            "%d/%m/%Y %H:%M"
        ).replace(tzinfo=ZONA_ARGENTINA)

    desde = fecha(m.group(2), m.group(1))
    hasta = fecha(m.group(4), m.group(3))

    if hasta <= desde or (hasta - desde) > timedelta(hours=24):
        raise ValueError("Período de validez anómalo")

    if not (desde - timedelta(minutes=30) <= ahora <= hasta):
        raise ValueError("Boletín SHN fuera de vigencia")

    lector = LectorTablasSHN()
    lector.feed(html)

    eventos = []
    dentro = False

    for fila in lector.filas:
        if dentro and len(fila) == 4 and fila[0].upper() in ("PLEAMAR", "BAJAMAR"):
            fila = [""] + fila
        if not fila or len(fila) < 5:
            continue

        lugar, estado, hora, altura, dia = [
            v.strip() for v in fila[:5]
        ]

        if lugar.upper() == "SAN FERNANDO":
            dentro = True

        elif lugar and dentro:
            break

        if not dentro:
            continue

        if estado.upper() not in ("PLEAMAR", "BAJAMAR"):
            continue

        if not re.fullmatch(r"\d{1,2}:\d{2}", hora):
            continue

        if not re.fullmatch(
            r"\d{1,2}/\d{1,2}/\d{4}", dia
        ):
            continue

        try:
            instante = fecha(dia, hora)
            metros = float(altura.replace(",", "."))
        except ValueError:
            continue

        if not (-2 < metros < 8):
            continue

        eventos.append({
            "tipo": estado.upper(),
            "fecha": instante.isoformat(),
            "altura_m": metros
        })

    if not eventos:
        raise ValueError(
            "No se encontraron pleamares/bajamares "
            "de San Fernando"
        )

    return {
        "estacion": "San Fernando",
        "fuente": "Servicio de Hidrografía Naval (SHN)",
        "url_fuente": URL_PRONOSTICO_SHN,
        "valido_desde": desde.isoformat(),
        "valido_hasta": hasta.isoformat(),
        "consulta_utc": datetime.now(timezone.utc).isoformat(),
        "eventos": sorted(
            eventos,
            key=lambda e: e["fecha"]
        ),
        "advertencia": (
            "Predicción para San Fernando; no equivale "
            "a profundidad real en Canal Villanueva."
        )
    }


def consultar_pronostico_shn():
    try:
        return pronostico_rss()
    except (OSError, ET.ParseError, RuntimeError, ValueError) as error:
        print("Pronostico RSS:", error, "Consultando web SHN")
        return extraer_pronostico_shn(pagina_shn("pronostico"))


def pronostico_rss():
    url_rss = "https://www.hidro.gob.ar/RSS/PMrss.asp"

    contenido = descargar(url_rss)

    root = ET.fromstring(contenido)
    item = root.find("./channel/item")

    if item is None:
        raise RuntimeError("RSS pronostico SHN sin boletin")

    html = item.findtext("description")

    if not html:
        raise RuntimeError("RSS pronostico SHN sin contenido")

    return extraer_pronostico_shn(html)


def ejecutar():
    ahora = datetime.now(timezone.utc)

    print(
        "INICIO EJECUCION UTC:",
        ahora.isoformat(),
        flush=True
    )

    print(
        "INICIO EJECUCION ARG:",
        ahora.astimezone(ZONA_ARGENTINA).isoformat(),
        flush=True
    )

    # Conservamos los datos existentes si alguna fuente falla.

    if ARCHIVO.exists():
        try:
            informe = json.loads(
                ARCHIVO.read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            informe = {}
    else:
        informe = {}

    informe["monitor"] = "Mr. Black River Monitor"
    informe["consulta_utc"] = ahora.isoformat()
    informe["umbral_alerta_m"] = UMBRAL_ALERTA

    informe["advertencia"] = (
        "Las alturas de las estaciones SHN no equivalen "
        "a la profundidad real disponible para navegar "
        "en Canal Villanueva."
    )

    # Eliminamos las claves INA heredadas.

    for clave in (
        "dique_lujan",
        "error_ina",
        "ultima_consulta_ina_utc",
        "siteCode",
        "seriesId",
        "altura_m",
        "fecha_medicion",
        "fecha_actualizacion",
        "altura_anterior_m",
        "diferencia_m",
        "tendencia",
        "alerta",
        "estacion"
    ):
        informe.pop(clave, None)

    fuentes_actualizadas = 0

    try:
        estaciones, mediciones_por_estacion = (
            consultar_estaciones_shn()
        )

        for clave, valor in estaciones.items():
            informe[clave] = valor

        informe["ultima_consulta_shn_utc"] = ahora.isoformat()
        informe["error_shn"] = None

        for clave, nombre in (
            ("san_fernando", "San Fernando"),
            ("pilote_norden", "Pilote Norden"),
            ("martin_garcia", "Martín García")
        ):
            ruta = Path(f"historial_{clave}.json")

            ruta.write_text(
                json.dumps({
                    "estacion": nombre,
                    "fuente": "Servicio de Hidrografia Naval",
                    "consulta_utc": ahora.isoformat(),
                    "mediciones": mediciones_por_estacion[clave],
                }, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )

        fuentes_actualizadas += 1

    except Exception as error:
        informe["error_shn"] = str(error)
        print("ERROR SHN:", error)

    # PLEAMARES Y BAJAMARES PREVISTAS - SHN

    try:
        pronostico = consultar_pronostico_shn()

        PRONOSTICO.write_text(
            json.dumps(
                pronostico,
                ensure_ascii=False,
                indent=2
            ),
            encoding="utf-8"
        )

        fuentes_actualizadas += 1
        if informe.get("error_shn"):
            for clave in ("san_fernando", "pilote_norden", "martin_garcia"):
                if informe.get(clave):
                    informe[clave]["medicion_antigua"] = True
        print(
            "PRONOSTICO SHN:",
            len(pronostico["eventos"]),
            "eventos"
        )

    except Exception as error:
        print("AVISO PRONOSTICO SHN:", error)

        # Evitar publicar boletines vencidos.

        if PRONOSTICO.exists():
            try:
                viejo = json.loads(
                    PRONOSTICO.read_text(encoding="utf-8")
                )

                hasta = datetime.fromisoformat(
                    viejo["valido_hasta"]
                )

                if datetime.now(ZONA_ARGENTINA) > hasta:
                    PRONOSTICO.unlink()

            except (OSError, ValueError, KeyError, TypeError):
                PRONOSTICO.unlink(missing_ok=True)

    if fuentes_actualizadas == 0:
        raise RuntimeError(
            "No se pudo actualizar ninguna fuente. "
            "Se conserva el archivo anterior."
        )

    ARCHIVO.write_text(
        json.dumps(
            informe,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    print(
        "FIN EJECUCION UTC:",
        datetime.now(timezone.utc).isoformat()
    )

    print("Archivo actualizado:", ARCHIVO)
    print("Fuentes actualizadas:", fuentes_actualizadas)


if __name__ == "__main__":
    ejecutar()

