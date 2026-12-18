#!/usr/bin/env python3
"""Garaje64 - servidor de colección diecast para la Raspberry Pi.

Solo usa la librería estándar de Python (sin pip install).
Arranque:  python3 garaje64.py           (puerto en config.json, por defecto 8796)
"""
import base64
import http.cookiejar
import difflib
import ast
import json
import math
import statistics
import os
import re
import sqlite3
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.6.1"
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "datos")
PHOTOS = os.path.join(DATA, "fotos")
DB_PATH = os.path.join(DATA, "garaje64.db")
CONFIG_PATH = os.path.join(DATA, "config.json")
STATIC = os.path.join(BASE, "panel")
os.makedirs(PHOTOS, exist_ok=True)

UA = "Garaje64/0.1 (coleccion personal; python-urllib)"

DEFAULT_CONFIG = {
    "puerto": 8796,
    "gemini_api_key": "",
    "gemini_modelo": "gemini-3.8-flash",
    "gemini_respaldo": "gemini-flash-lite-latest",  # alias estable de Google; se usa si el principal está saturado
    "gemini_razonamiento": "low",   # que piense poco: para leer un blister basta y responde antes
    "gemini_timeout": 120,
    "moneda": "€",
    # Tasación diaria (cartera)
    "tasacion_auto": True,
    "hora_tasacion": "04:30",
    "fuentes_precio": ["wallapop", "vinted", "ebay", "ebay_imagen"],  # ebay_vendidos: bloqueado por antibots desde la Pi 3
    "catalogo_wikis": False,   # False = el catálogo solo tiene los modelos que subes tú
    "peso_vendidos": 2,
    "solo_embalado": True,     # descarta anuncios de coches sueltos al tasar        # una venta cerrada cuenta como N anuncios
    "ebay_app_id": "",
    "ebay_cert_id": "",
    "suavizado": 0.5,          # 0 = precio del día tal cual; 0.8 = muy estable
    "pausa_tasacion": 4,       # segundos entre búsquedas
    "ubicacion": [40.4168, -3.7038],
    "ultima_tasacion": "",
    # Pi Monitor (pi-agent en la misma Pi): latido cada minuto y avisos de la tasación
    "pihub_url": "http://127.0.0.1:8790",
    "pihub_unit": "garaje64.service",
    "config_version": 3,
    # Fuentes del catálogo: wikis MediaWiki con listas por año.
    # {anio} se sustituye por cada año del rango.
    "fuentes": [
        {"marca": "Hot Wheels", "wiki": "https://hotwheels.fandom.com",
         "pagina": "List_of_{anio}_Hot_Wheels", "desde": 2015, "hasta": 2026},
        {"marca": "Matchbox", "wiki": "https://matchbox.fandom.com",
         "pagina": "List_of_{anio}_Matchbox", "desde": 2015, "hasta": 2026},
    ],
}


# ----------------------------------------------------------------- config
_cfg_lock = threading.Lock()


def load_config():
    with _cfg_lock:
        cfg = dict(DEFAULT_CONFIG)
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    guardada = json.load(f)
                cfg.update(guardada)
            except Exception:
                traceback.print_exc()
                guardada = {"config_version": 2}
            if int(guardada.get("config_version", 1)) < 2:  # v0.2.5: añade la búsqueda por imagen de eBay
                fp = cfg.get("fuentes_precio") or []
                if "ebay" in fp and "ebay_imagen" not in fp:
                    fp.append("ebay_imagen")
                cfg["fuentes_precio"], cfg["config_version"] = fp, 2
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
            if int(cfg.get("config_version", 1)) < 3:  # v0.3.4: eBay vendidos desactivado (antibots)
                cfg["fuentes_precio"] = [x for x in (cfg.get("fuentes_precio") or []) if x != "ebay_vendidos"]
                cfg["config_version"] = 3
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
        else:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        return cfg


def save_config(cfg):
    with _cfg_lock:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except Exception:
            pass


# --------------------------------------------------------------------- db
SCHEMA = """
CREATE TABLE IF NOT EXISTS catalogo (
  id INTEGER PRIMARY KEY,
  marca TEXT NOT NULL,
  anio INTEGER,
  toy TEXT,
  col TEXT,
  nombre TEXT NOT NULL,
  serie TEXT,
  serie_num TEXT,
  color TEXT,
  imagen TEXT,
  fuente TEXT,
  creado REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cat ON catalogo(marca, anio, nombre, serie, toy);
CREATE INDEX IF NOT EXISTS ix_cat_nombre ON catalogo(nombre);
CREATE TABLE IF NOT EXISTS piezas (
  id INTEGER PRIMARY KEY,
  catalogo_id INTEGER REFERENCES catalogo(id) ON DELETE SET NULL,
  estado TEXT NOT NULL DEFAULT 'garaje',   -- garaje | wishlist
  marca TEXT, nombre TEXT NOT NULL, serie TEXT, anio INTEGER, color TEXT,
  formato TEXT DEFAULT 'blister',          -- blister | suelto | caja
  cantidad INTEGER DEFAULT 1,
  precio_pagado REAL,
  valor_estimado REAL,
  precio_venta REAL,
  en_venta INTEGER DEFAULT 0,
  etiquetas TEXT,                           -- TH, STH, RLC, Premium...
  notas TEXT,
  foto TEXT,
  creado REAL, actualizado REAL
);
CREATE INDEX IF NOT EXISTS ix_piezas_estado ON piezas(estado);
CREATE TABLE IF NOT EXISTS cotizaciones (
  pieza_id INTEGER, fecha TEXT, mediana REAL, minimo REAL, maximo REAL,
  muestras INTEGER, fuentes TEXT, consulta TEXT,
  PRIMARY KEY (pieza_id, fecha)
);
CREATE TABLE IF NOT EXISTS cartera_diaria (
  fecha TEXT, pieza_id INTEGER, nombre TEXT, marca TEXT, serie TEXT, etiquetas TEXT,
  cantidad INTEGER, valor_unit REAL, coste_unit REAL,
  PRIMARY KEY (fecha, pieza_id)
);
CREATE INDEX IF NOT EXISTS ix_cd_fecha ON cartera_diaria(fecha);
"""

MIGRACIONES = [
    """CREATE TABLE IF NOT EXISTS lote (id INTEGER PRIMARY KEY, creado REAL, foto TEXT, estado TEXT DEFAULT 'pendiente',
       ident TEXT, error TEXT, intentos INTEGER DEFAULT 0)""",
    "ALTER TABLE piezas ADD COLUMN tasar INTEGER DEFAULT 1",
    "ALTER TABLE piezas ADD COLUMN busqueda TEXT",
    "ALTER TABLE piezas ADD COLUMN valor_mercado REAL",
    "ALTER TABLE piezas ADD COLUMN valor_mercado_fecha TEXT",
    "ALTER TABLE piezas ADD COLUMN fotos_extra TEXT",   # JSON con las fotos de galería (la principal es «foto»)
]

# valor que cuenta para la cartera: mercado si se tasa; si no, el manual; si no, lo pagado
VALOR_SQL = ("CASE WHEN ifnull(tasar,1)=1 AND valor_mercado IS NOT NULL THEN valor_mercado "
             "ELSE COALESCE(valor_estimado, precio_pagado, 0) END")

_db_lock = threading.Lock()


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    with db() as con:
        con.executescript(SCHEMA)
        for m in MIGRACIONES:
            try:
                con.execute(m)
            except sqlite3.OperationalError:
                pass  # ya existe
        con.execute("DROP VIEW IF EXISTS v_piezas")
        con.execute(f"CREATE VIEW v_piezas AS SELECT *, {VALOR_SQL} AS valor_actual FROM piezas")
        con.execute("PRAGMA journal_mode=WAL")


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


# ------------------------------------------------------ importador de wiki
def http_get_json(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def limpiar_wiki(txt):
    """Quita marcado MediaWiki de una celda y devuelve texto plano."""
    if not txt:
        return ""
    t = txt
    t = re.sub(r"<ref[^>]*/>", "", t)
    t = re.sub(r"<ref[^>]*>.*?</ref>", "", t, flags=re.S)
    t = re.sub(r"<br\s*/?>", " / ", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"\[\[(?:File|Image|Archivo):[^\]]*\]\]", "", t, flags=re.I)
    t = re.sub(r"\[\[([^\]|]*)\|([^\]]*)\]\]", r"\2", t)
    t = re.sub(r"\[\[([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[https?://\S+\s+([^\]]*)\]", r"\1", t)
    t = re.sub(r"\{\{[^{}]*\}\}", "", t)
    t = t.replace("'''", "").replace("''", "")
    t = re.sub(r"\s+", " ", t)
    return t.strip(" |-").strip()


def extraer_imagen(celda, wiki):
    m = re.search(r"\[\[(?:File|Image):([^\]|]+)", celda or "", re.I)
    if not m:
        m = re.search(r"([\w\-\.\(\) ,']+\.(?:jpe?g|png|gif|webp))", celda or "", re.I)
    if not m:
        return ""
    nombre = m.group(1).strip().replace(" ", "_")
    return f"{wiki}/wiki/Special:FilePath/{urllib.parse.quote(nombre)}"


def partir_celdas(linea, sep):
    """Parte '| a || b || c' respetando enlaces [[x|y]] y plantillas {{x|y}}."""
    linea = linea[1:]
    celdas, buf, prof = [], "", 0
    i = 0
    while i < len(linea):
        dos = linea[i:i + 2]
        if dos in ("[[", "{{"):
            prof += 1; buf += dos; i += 2; continue
        if dos in ("]]", "}}"):
            prof = max(0, prof - 1); buf += dos; i += 2; continue
        if prof == 0 and dos == sep * 2:
            celdas.append(buf); buf = ""; i += 2; continue
        buf += linea[i]; i += 1
    celdas.append(buf)
    out = []
    for c in celdas:
        # quitar atributos tipo  style="..." | contenido
        partes, b2, p2 = [], "", 0
        for j, ch in enumerate(c):
            if c[j:j + 2] in ("[[", "{{"):
                p2 += 1
            if c[j:j + 2] in ("]]", "}}"):
                p2 = max(0, p2 - 1)
            if ch == "|" and p2 == 0:
                partes.append(b2); b2 = ""; continue
            b2 += ch
        partes.append(b2)
        if len(partes) > 1 and re.search(r"(style|align|rowspan|colspan|class|width)\s*=", partes[0]):
            c = "|".join(partes[1:])
        out.append(c.strip())
    return out


def parse_tablas(wikitext):
    """Devuelve lista de tablas: cada una {cabecera:[...], filas:[[...]]}."""
    tablas, actual, fila = [], None, None
    for raw in wikitext.splitlines():
        ln = raw.strip()
        if ln.startswith("{|"):
            actual = {"cabecera": [], "filas": []}; fila = None; continue
        if actual is None:
            continue
        if ln.startswith("|}"):
            if fila:
                actual["filas"].append(fila)
            tablas.append(actual); actual = None; fila = None; continue
        if ln.startswith("|-"):
            if fila:
                actual["filas"].append(fila)
            fila = []; continue
        if ln.startswith("|+"):
            continue
        if ln.startswith("!"):
            actual["cabecera"].extend(limpiar_wiki(c).lower() for c in partir_celdas(ln, "!"))
            continue
        if ln.startswith("|"):
            if fila is None:
                fila = []
            fila.extend(partir_celdas(ln, "|"))
        elif fila:
            fila[-1] += " " + ln
    return tablas


def mapear_columnas(cab):
    idx = {}
    for i, h in enumerate(cab):
        if "toy" in h and "toy" not in idx:
            idx["toy"] = i
        elif re.search(r"col(\.|lection)?\s*#|^col", h) and "col" not in idx:
            idx["col"] = i
        elif re.search(r"model|casting|name|nombre", h) and "nombre" not in idx:
            idx["nombre"] = i
        elif re.search(r"series\s*#|serie\s*#|series no", h) and "serie_num" not in idx:
            idx["serie_num"] = i
        elif re.search(r"series|serie|segment", h) and "serie" not in idx:
            idx["serie"] = i
        elif re.search(r"colou?r", h) and "color" not in idx:
            idx["color"] = i
        elif re.search(r"photo|image|picture|foto", h) and "imagen" not in idx:
            idx["imagen"] = i
    return idx


def piezas_de_wikitext(wikitext, marca, anio, wiki):
    salida = []
    for t in parse_tablas(wikitext):
        idx = mapear_columnas(t["cabecera"])
        if "nombre" not in idx:
            continue
        for f in t["filas"]:
            if len(f) <= idx["nombre"]:
                continue
            g = lambda k: limpiar_wiki(f[idx[k]]) if k in idx and idx[k] < len(f) else ""
            nombre = g("nombre")
            if not nombre or len(nombre) > 120:
                continue
            img = ""
            if "imagen" in idx and idx["imagen"] < len(f):
                img = extraer_imagen(f[idx["imagen"]], wiki)
            if not img:
                img = extraer_imagen(" ".join(f), wiki)
            salida.append({
                "marca": marca, "anio": anio, "toy": g("toy"), "col": g("col"),
                "nombre": nombre, "serie": g("serie"), "serie_num": g("serie_num"),
                "color": g("color"), "imagen": img, "fuente": wiki,
            })
    return salida


IMPORT = {"activo": False, "log": [], "insertados": 0, "inicio": None, "fin": None}


def log_import(msg):
    IMPORT["log"].append(time.strftime("%H:%M:%S ") + msg)
    IMPORT["log"] = IMPORT["log"][-200:]
    print("[import]", msg, flush=True)


def importar(marca=None, anio=None):
    cfg = load_config()
    IMPORT.update(activo=True, log=[], insertados=0, inicio=time.time(), fin=None)
    try:
        for fu in cfg.get("fuentes", []):
            if marca and fu["marca"].lower() != marca.lower():
                continue
            anios = [anio] if anio else range(int(fu["desde"]), int(fu["hasta"]) + 1)
            for a in anios:
                pagina = fu["pagina"].replace("{anio}", str(a))
                url = (f"{fu['wiki']}/api.php?action=parse&prop=wikitext&format=json"
                       f"&redirects=1&page={urllib.parse.quote(pagina)}")
                try:
                    js = http_get_json(url)
                except Exception as e:
                    log_import(f"{fu['marca']} {a}: error de red ({e})")
                    continue
                if "error" in js:
                    log_import(f"{fu['marca']} {a}: página no encontrada")
                    continue
                wt = js["parse"]["wikitext"]["*"]
                lista = piezas_de_wikitext(wt, fu["marca"], a, fu["wiki"])
                n = guardar_catalogo(lista)
                IMPORT["insertados"] += n
                log_import(f"{fu['marca']} {a}: {len(lista)} leídos, {n} nuevos")
                time.sleep(1.5)  # ser amable con la wiki
    except Exception as e:
        log_import("Error: " + repr(e))
        traceback.print_exc()
    finally:
        IMPORT.update(activo=False, fin=time.time())
        log_import(f"Terminado. Nuevos en total: {IMPORT['insertados']}")


def guardar_catalogo(lista):
    n = 0
    with _db_lock, db() as con:
        for p in lista:
            cur = con.execute(
                """INSERT OR IGNORE INTO catalogo
                   (marca,anio,toy,col,nombre,serie,serie_num,color,imagen,fuente,creado)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (p["marca"], p.get("anio"), p.get("toy", ""), p.get("col", ""), p["nombre"],
                 p.get("serie", ""), p.get("serie_num", ""), p.get("color", ""),
                 p.get("imagen", ""), p.get("fuente", "manual"), time.time()))
            n += cur.rowcount
    return n


# ---------------------------------------------------------------- escáner
PROMPT_SCAN = """Eres un experto en coches de colección diecast a escala 1:64
(Hot Wheels, Matchbox, Majorette, Mini GT, Tarmac Works, Trends Hobby, Inno64, Kaido House,
Pop Race, Tomica, Tomytec, Time Micro, BBR, Spark...).
Identifica el coche de la foto. Siempre está en su embalaje: blister (carta) o caja; a veces
el coche está fuera, encima de su caja.
REGLAS:
- "marca" es el fabricante de la MINIATURA (el logo del embalaje: Hot Wheels, Mini GT, Trends Hobby...),
  NUNCA la marca del coche real (Porsche, Nissan...).
- "nombre" es el modelo tal y como está IMPRESO en el embalaje (p.ej. "Porsche 911 GT3 R").
  Si el embalaje indica dorsal, equipo o carrera, añádelos (p.ej. "#91 ... 24h Le Mans 2024").
  NO inventes carrera, año ni equipo por la decoración: si no está impreso y no estás seguro,
  no lo pongas y baja la confianza.
- "anio" es el año impreso en el embalaje (de la carrera o de la edición), o null si no aparece.
- Lee todo el texto visible (frontal, laterales, trasera). Si hay varias fotos, son del mismo coche
  desde varios ángulos: combínalas.
Usa la forma y la decoración solo para confirmar o desempatar. Responde SOLO con JSON con estas claves:
{"marca": str, "nombre": str,
 "serie": str, "anio": int|null, "color": str, "formato": "blister"|"caja",
 "etiquetas": [str] (p.ej. "Treasure Hunt", "Super Treasure Hunt", "RLC", "Premium"),
 "confianza": numero 0-1, "alternativas": [str] (otros modelos posibles)}"""


SATURADO = (500, 502, 503, 504)
PAUSAS_SATURADO = (3, 6, 12)  # segundos entre reintentos si Gemini está saturado


MODELOS_LIGEROS = ("gemini-flash-lite-latest", "gemini-3.1-flash-lite-preview")  # cuota gratuita propia de cada uno


def gemini_identificar(img_b64, mime, _reintento=True, _con_razonamiento=True, _modelo=None, _intento=0,
                       _probados=(), extra=(), pista=""):
    """extra: más fotos del mismo coche [(mime, b64)]; pista: texto del usuario para orientar a la IA."""
    cfg = load_config()
    key = cfg.get("gemini_api_key", "").strip()
    if not key:
        raise ValueError("Falta la API key de Gemini (pestaña Ajustes)")
    modelo = _modelo or cfg.get("gemini_modelo") or DEFAULT_CONFIG["gemini_modelo"]
    sigue = dict(_reintento=_reintento, _con_razonamiento=_con_razonamiento, _modelo=_modelo, _probados=_probados,
                 extra=extra, pista=pista)
    texto = PROMPT_SCAN + (f"\nPista del coleccionista (úsala, pero comprueba que encaja con la foto): {pista[:200]}"
                           if pista else "")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{modelo}:generateContent")
    body = {
        "contents": [{"parts": [
            {"text": texto},
            {"inline_data": {"mime_type": mime, "data": img_b64}},
            *[{"inline_data": {"mime_type": m2, "data": b2}} for m2, b2 in list(extra)[:3]],
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    nivel = cfg.get("gemini_razonamiento", "low")
    if nivel and _con_razonamiento:
        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": nivel}
    espera = int(cfg.get("gemini_timeout", 120) or 120)
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "x-goog-api-key": key, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=espera) as r:
            js = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        cuerpo = e.read().decode(errors="replace")
        if e.code == 400 and _con_razonamiento and re.search(r"thinking", cuerpo, re.I):
            return gemini_identificar(img_b64, mime, **{**sigue, "_con_razonamiento": False},
                                      _intento=_intento)  # modelo sin esa opción
        # modelo retirado: Google indica cuál usar; se cambia solo y se reintenta una vez
        m = re.search(r"use (?:models/)?(gemini-[\w.\-]+)", cuerpo) if e.code in (400, 404) else None
        if m and _reintento and not _modelo and m.group(1).rstrip(".") != modelo:
            cfg = load_config()
            cfg["gemini_modelo"] = m.group(1).rstrip(".")
            save_config(cfg)
            print(f"[gemini] modelo {modelo} retirado; paso a {cfg['gemini_modelo']}", flush=True)
            return gemini_identificar(img_b64, mime, **{**sigue, "_reintento": False})
        if e.code in SATURADO:
            if _intento < len(PAUSAS_SATURADO):  # saturado: esperar y reintentar
                print(f"[gemini] {modelo} saturado ({e.code}); reintento en {PAUSAS_SATURADO[_intento]} s", flush=True)
                time.sleep(PAUSAS_SATURADO[_intento])
                return gemini_identificar(img_b64, mime, **sigue, _intento=_intento + 1)
            respaldo = (cfg.get("gemini_respaldo") or "").strip() or DEFAULT_CONFIG["gemini_respaldo"]
            if respaldo and respaldo != modelo:  # sigue saturado: probar el modelo de respaldo
                print(f"[gemini] {modelo} sigue saturado; pruebo {respaldo}", flush=True)
                return gemini_identificar(img_b64, mime, **{**sigue, "_modelo": respaldo}, _intento=1)
            raise ValueError(f"Gemini ({modelo}) está saturado ahora mismo; es temporal en los servidores de Google. "
                             "Vuelve a probar en unos minutos" + ("." if respaldo else
                             " o pon un modelo de respaldo en Ajustes."))
        if e.code == 429:
            # cuota agotada en este modelo: cada modelo tiene la suya, así que se prueba el de respaldo
            # (si el campo de respaldo está vacío se usan igualmente los modelos ligeros)
            probados = set(_probados) | {modelo}
            candidatos = [(cfg.get("gemini_respaldo") or "").strip(), *MODELOS_LIGEROS]
            siguiente = next((c for c in candidatos if c and c not in probados), None)
            if siguiente:
                print(f"[gemini] cuota de {modelo} agotada; pruebo {siguiente}", flush=True)
                return gemini_identificar(img_b64, mime, **{**sigue, "_modelo": siguiente,
                                                            "_probados": tuple(probados)}, _intento=_intento)
            raise ValueError(mensaje_cuota(cuerpo, modelo))
        raise ValueError(f"Gemini respondió {e.code}: {cuerpo[:300]}")
    except (TimeoutError, OSError) as e:
        if isinstance(e, urllib.error.URLError) and not isinstance(getattr(e, "reason", None), TimeoutError):
            raise ValueError(f"No se pudo conectar con Gemini desde la Pi: {getattr(e, 'reason', e)}")
        raise ValueError(f"Gemini no ha respondido en {espera} s ({modelo}). Prueba otra vez; si se repite, "
                         "cambia el modelo en Ajustes o revisa la conexión de la Pi.")
    try:
        partes = js["candidates"][0]["content"]["parts"]
        texto = "".join(pt.get("text", "") for pt in partes if not pt.get("thought"))
    except (KeyError, IndexError, TypeError):
        texto = ""
    datos = leer_json_ia(texto)
    if datos is not None:
        return datos
    print(f"[gemini] respuesta no válida de {modelo}: {texto[:500]!r}", flush=True)
    if _intento < 9:  # JSON mal formado (pasa a veces con los modelos ligeros): se repite una vez
        return gemini_identificar(img_b64, mime, **sigue, _intento=9)
    raise ValueError(f"La IA ({modelo}) ha devuelto una respuesta que no se entiende. Vuelve a probar; "
                     "si se repite, haz la foto con el nombre del blíster más visible.")


def leer_json_ia(texto):
    """Lee el JSON de la IA aunque venga con fallos típicos: ```json, texto alrededor, comas de sobra..."""
    t = re.sub(r"^```(?:json)?|```$", "", (texto or "").strip()).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0:
        return None
    t = t[i:j + 1] if j > i else t[i:]
    intentos = [t]
    t2 = t.replace("\u201c", '"').replace("\u201d", '"')
    t2 = re.sub(r",\s*([}\]])", r"\1", t2)               # coma antes de cerrar
    t2 = re.sub(r"//[^\n\"]*$", "", t2, flags=re.M)        # comentarios
    intentos.append(t2)
    if t2.count("{") > t2.count("}"):                     # respuesta cortada
        cerrado = re.sub(r",\s*$", "", t2.rstrip()) + "]" * max(0, t2.count("[") - t2.count("]")) \
            + "}" * (t2.count("{") - t2.count("}"))
        intentos.append(cerrado)
    for c in intentos:
        try:
            d = json.loads(c)
            if isinstance(d, dict):
                return d
        except ValueError:
            pass
    try:  # comillas simples, True/None al estilo Python
        d = ast.literal_eval(t2)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def mensaje_cuota(cuerpo, modelo):
    """Explica en claro un 429 de Gemini: qué límite se ha agotado y cuándo se puede volver a probar."""
    print(f"[gemini] cuota agotada ({modelo}): {cuerpo[:2000]}", flush=True)
    metricas = " ".join(re.findall(r'"quotaId"\s*:\s*"([^"]+)"', cuerpo)) + " " + cuerpo
    espera = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', cuerpo)
    if re.search(r"PerDay|per_day|PerProjectPerDay", metricas, re.I):
        limite = "el límite diario"
        cuando = "Se renueva cada día a las 9:00 (hora de España, medianoche en California)."
    elif re.search(r"PerMinute|per_minute", metricas, re.I):
        limite = "el límite por minuto"
        cuando = "Espera un minuto y vuelve a probar."
    else:
        limite = "la cuota"
        cuando = ""
    if espera:
        seg = int(float(espera.group(1)))
        if seg < 120:
            cuando = f"Podrás volver a probar en {seg} s."
        elif seg < 5400:
            cuando = f"Podrás volver a probar en unos {round(seg / 60)} min."
        else:
            cuando = f"Podrás volver a probar en unas {round(seg / 3600)} h."
    return (f"Has agotado {limite} del plan gratuito de Gemini ({modelo}). {cuando} "
            "La cuota es por proyecto de Google: si usas la misma API key en otras apps, la comparten.").strip()


def normal(s):
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def candidatos_catalogo(nombre, marca=None, anio=None, limite=8):
    n = normal(nombre)
    if not n:
        return []
    with db() as con:
        palabras = [w for w in n.split() if len(w) > 2][:4]
        q = "SELECT * FROM catalogo WHERE 1=1"
        args = []
        if marca:
            q += " AND lower(marca)=lower(?)"; args.append(marca)
        if palabras:
            q += " AND (" + " OR ".join("lower(nombre) LIKE ?" for _ in palabras) + ")"
            args += [f"%{w}%" for w in palabras]
        lista = rows(con.execute(q + " LIMIT 400", args))
    for c in lista:
        s = difflib.SequenceMatcher(None, n, normal(c["nombre"])).ratio()
        if anio and c.get("anio") == anio:
            s += 0.15
        c["puntuacion"] = round(s, 3)
    lista.sort(key=lambda c: -c["puntuacion"])
    return marcar_poseidos(lista[:limite])


def modelo_propio(con, d, foto=None):
    """Busca el modelo en tu catálogo o lo crea; devuelve su id. (con ya tiene el lock)"""
    marca, nombre = (d.get("marca") or "").strip(), (d.get("nombre") or "").strip()
    anio, serie = d.get("anio"), (d.get("serie") or "").strip()
    r = con.execute("SELECT id, imagen FROM catalogo WHERE lower(marca)=lower(?) AND lower(nombre)=lower(?) "
                    "AND ifnull(anio,0)=ifnull(?,0) AND lower(ifnull(serie,''))=lower(?) LIMIT 1",
                    (marca, nombre, anio, serie)).fetchone()
    if r:
        if foto and not r["imagen"]:
            con.execute("UPDATE catalogo SET imagen=? WHERE id=?", ("/fotos/" + foto, r["id"]))
        return r["id"]
    cur = con.execute("""INSERT INTO catalogo (marca,anio,toy,col,nombre,serie,serie_num,color,imagen,fuente,creado)
                         VALUES (?,?,'','',?,?,'',?,?,'manual',?)""",
                      (marca, anio, nombre, serie, d.get("color") or "", ("/fotos/" + foto) if foto else "",
                       time.time()))
    return cur.lastrowid


def marcar_poseidos(lista):
    if not lista:
        return lista
    ids = [c["id"] for c in lista]
    with db() as con:
        q = ("SELECT catalogo_id, estado, SUM(cantidad) c FROM piezas WHERE catalogo_id IN (%s) "
             "GROUP BY catalogo_id, estado" % ",".join("?" * len(ids)))
        info = {}
        for r in con.execute(q, ids):
            info.setdefault(r["catalogo_id"], {})[r["estado"]] = r["c"]
    for c in lista:
        d = info.get(c["id"], {})
        c["tengo"] = d.get("garaje", 0) or 0
        c["en_wishlist"] = bool(d.get("wishlist"))
    return lista


# ------------------------------------------------------------------ fotos
def guardar_foto(data_url):
    m = re.match(r"data:(image/[\w+]+);base64,(.*)$", data_url or "", re.S)
    if not m:
        raise ValueError("Imagen no válida")
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(m.group(1), "jpg")
    raw = base64.b64decode(m.group(2))
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Imagen demasiado grande")
    nombre = f"{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(PHOTOS, nombre), "wb") as f:
        f.write(raw)
    return nombre


NOMBRE_FOTO = re.compile(r"[0-9a-f]{32}\.\w+")
MAX_FOTOS = 12


def fotos_extra(p):
    try:
        lista = json.loads(p.get("fotos_extra") or "[]")
    except (TypeError, ValueError):
        return []
    return [n for n in lista if isinstance(n, str) and NOMBRE_FOTO.fullmatch(n)]


def procesar_fotos(lista, previas):
    """lista ordenada de {"archivo": nombre} (ya guardada) o {"data": dataURL} (nueva); la primera es
    la principal. Devuelve (principal, extras, a_borrar). Si algo falla, borra lo recién guardado."""
    nuevas, creadas = [], []
    try:
        for f in (lista or [])[:MAX_FOTOS]:
            if not isinstance(f, dict):
                continue
            if f.get("archivo") in previas and f["archivo"] not in nuevas:
                nuevas.append(f["archivo"])
            elif f.get("data"):
                n = guardar_foto(f["data"])
                creadas.append(n)
                nuevas.append(n)
    except Exception:
        for n in creadas:
            borrar_foto(n)
        raise
    return (nuevas[0] if nuevas else None), nuevas[1:], [n for n in previas if n not in nuevas]


def borrar_foto(nombre):
    if nombre and re.fullmatch(r"[0-9a-f]{32}\.\w+", nombre):
        try:
            os.remove(os.path.join(PHOTOS, nombre))
        except FileNotFoundError:
            pass


# ------------------------------------------------------------------ piezas
def crear_pieza(d, previas=()):
    """Da de alta una pieza (o suma cantidad si ya está en el garaje). previas: fotos ya guardadas que
    se pueden reutilizar por nombre (las del lote)."""
    if isinstance(d.get("fotos"), list):
        foto, extras, _ = procesar_fotos(d["fotos"], list(previas))
    else:  # compatibilidad: una sola foto
        foto, extras = (guardar_foto(d["foto_data"]) if d.get("foto_data") else None), []
    datos = limpiar_pieza(d)
    datos["foto"] = foto
    datos["fotos_extra"] = json.dumps(extras)
    datos["creado"] = datos["actualizado"] = time.time()
    with _db_lock, db() as con:
        if not datos.get("catalogo_id"):
            datos["catalogo_id"] = modelo_propio(con, datos, foto)
        # si ya existe en garaje la misma pieza de catálogo, suma cantidad
        if datos.get("catalogo_id") and datos["estado"] == "garaje" and d.get("sumar", True):
            ya = con.execute("SELECT id FROM piezas WHERE catalogo_id=? AND estado='garaje'"
                             " AND ifnull(formato,'')=ifnull(?, '')",
                             (datos["catalogo_id"], datos.get("formato"))).fetchone()
            if ya:
                con.execute("UPDATE piezas SET cantidad=cantidad+?, actualizado=? WHERE id=?",
                            (datos.get("cantidad") or 1, time.time(), ya["id"]))
                for n in [foto] + extras:
                    if n:
                        borrar_foto(n)
                return {"id": ya["id"], "sumado": True}
        cols = ",".join(datos)
        cur = con.execute(f"INSERT INTO piezas ({cols}) VALUES ({','.join('?' * len(datos))})",
                          list(datos.values()))
    return {"id": cur.lastrowid, "_tasable": datos["estado"] == "garaje" and datos.get("tasar", 1) != 0}


# ------------------------------------------------------------------ escáner por lotes
# Las fotos se guardan en una cola y un hilo las va identificando una a una, con pausa entre
# medias para no gastar la cuota de golpe. Sobrevive a reinicios.
LOTE = {"evento": threading.Event(), "pausa_hasta": 0, "aviso": "", "actual": None}


def lote_listar():
    with db() as con:
        items = rows(con.execute("SELECT * FROM lote ORDER BY id"))
    for it in items:
        try:
            it["ident"] = json.loads(it["ident"]) if it.get("ident") else None
        except ValueError:
            it["ident"] = None
    pausa = max(0, int(LOTE["pausa_hasta"] - time.time()))
    return {"items": items, "pausa": pausa, "aviso": LOTE["aviso"] if pausa else ""}


def lote_anadir(fotos):
    nuevos = []
    try:
        for f in (fotos or [])[:60]:
            if isinstance(f, dict) and f.get("data"):
                nuevos.append(guardar_foto(f["data"]))
    except Exception:
        for n in nuevos:
            borrar_foto(n)
        raise
    with _db_lock, db() as con:
        for n in nuevos:
            con.execute("INSERT INTO lote (creado, foto, estado) VALUES (?,?, 'pendiente')", (time.time(), n))
    LOTE["evento"].set()
    return len(nuevos)


def lote_borrar(ids=None, terminados=False):
    """Quita elementos del lote y su foto (si ninguna pieza la usa ya)."""
    with _db_lock, db() as con:
        if terminados:
            filas = rows(con.execute("SELECT id, foto FROM lote WHERE estado IN ('hecho','error')"))
        else:
            filas = rows(con.execute(f"SELECT id, foto FROM lote WHERE id IN ({','.join('?' * len(ids))})", ids))
        for r in filas:
            con.execute("DELETE FROM lote WHERE id=?", (r["id"],))
            usada = con.execute("SELECT 1 FROM piezas WHERE foto=? OR fotos_extra LIKE ? LIMIT 1",
                                (r["foto"], f'%"{r["foto"]}"%')).fetchone()
            if not usada:
                borrar_foto(r["foto"])
    return len(filas)


def lote_reintentar(ids):
    with _db_lock, db() as con:
        con.executemany("UPDATE lote SET estado='pendiente', error=NULL WHERE id=? AND estado='error'",
                        [(i,) for i in ids])
    LOTE["pausa_hasta"] = 0
    LOTE["evento"].set()


def lote_a_pieza(it, estado="garaje"):
    i = it.get("ident") or {}
    etq = i.get("etiquetas")
    return {"nombre": i.get("nombre") or "Sin identificar", "marca": i.get("marca"), "anio": i.get("anio"),
            "serie": i.get("serie"), "color": i.get("color"),
            "formato": i.get("formato") if i.get("formato") in ("blister", "caja") else "blister",
            "etiquetas": ", ".join(etq) if isinstance(etq, list) else etq, "estado": estado, "cantidad": 1,
            "fotos": [{"archivo": it["foto"]}]}


def lote_anadir_todos(ids=None, estado="garaje"):
    """Da de alta de golpe las identificadas (todas o las indicadas) y las tasa en segundo plano."""
    datos = lote_listar()["items"]
    elegidos = [it for it in datos if it["estado"] == "hecho" and (not ids or it["id"] in ids)]
    creadas, sumadas = [], 0
    for it in elegidos:
        r = crear_pieza(lote_a_pieza(it, estado), [it["foto"]])
        with _db_lock, db() as con:
            con.execute("DELETE FROM lote WHERE id=?", (it["id"],))
        if r.get("sumado"):
            sumadas += 1
        elif r.get("_tasable"):
            creadas.append(r["id"])
    if creadas and not TASA["activo"]:
        threading.Thread(target=tasar_todo, args=(creadas,), daemon=True).start()
    return {"anadidas": len(elegidos), "sumadas": sumadas, "tasando": bool(creadas)}


def lote_trabajador():
    with _db_lock, db() as con:  # lo que se quedó a medias al reiniciar vuelve a la cola
        con.execute("UPDATE lote SET estado='pendiente' WHERE estado='procesando'")
    while True:
        espera = LOTE["pausa_hasta"] - time.time()
        if espera > 0:
            LOTE["evento"].wait(min(espera, 60))
            LOTE["evento"].clear()
            continue
        with db() as con:
            it = con.execute("SELECT * FROM lote WHERE estado='pendiente' ORDER BY id LIMIT 1").fetchone()
        if not it:
            LOTE["evento"].wait(300)
            LOTE["evento"].clear()
            continue
        it = dict(it)
        LOTE["actual"] = it["id"]
        with _db_lock, db() as con:
            con.execute("UPDATE lote SET estado='procesando', intentos=intentos+1 WHERE id=?", (it["id"],))
        estado, ident, error = "hecho", None, None
        try:
            ruta = os.path.join(PHOTOS, it["foto"])
            ext = it["foto"].rsplit(".", 1)[-1].lower()
            mime = {"png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
            with open(ruta, "rb") as fh:
                ident = gemini_identificar(base64.b64encode(fh.read()).decode(), mime)
        except Exception as e:
            msg = str(e) or repr(e)
            if "límite" in msg or "cuota" in msg.lower():
                # sin cuota en ningún modelo: se deja en la cola y se reintenta más tarde
                estado = "pendiente"
                LOTE["pausa_hasta"] = time.time() + 30 * 60
                LOTE["aviso"] = msg
            else:
                estado, error = "error", msg[:300]
        with _db_lock, db() as con:
            con.execute("UPDATE lote SET estado=?, ident=?, error=? WHERE id=?",
                        (estado, json.dumps(ident, ensure_ascii=False) if ident else None, error, it["id"]))
        LOTE["actual"] = None
        if estado == "hecho":
            LOTE["aviso"] = ""
            time.sleep(float(load_config().get("pausa_lote", 4)))
CAMPOS_PIEZA = ["tasar", "busqueda", "catalogo_id", "estado", "marca", "nombre", "serie", "anio", "color", "formato",
                "cantidad", "precio_pagado", "valor_estimado", "precio_venta", "en_venta",
                "etiquetas", "notas"]


def limpiar_pieza(d, parcial=False):
    out = {}
    for k in CAMPOS_PIEZA:
        if k not in d:
            continue
        v = d[k]
        if k in ("anio", "cantidad", "catalogo_id", "en_venta", "tasar"):
            v = int(v) if v not in (None, "") else None
        elif k in ("precio_pagado", "valor_estimado", "precio_venta"):
            v = float(str(v).replace(",", ".")) if v not in (None, "") else None
        elif k == "etiquetas" and isinstance(v, list):
            v = ", ".join(v)
        elif v is not None:
            v = str(v).strip()
        out[k] = v
    if out.get("estado") not in (None, "garaje", "wishlist"):
        raise ValueError("estado debe ser garaje o wishlist")
    if not parcial:
        if out.get("catalogo_id") and not out.get("nombre"):
            with db() as con:
                c = con.execute("SELECT * FROM catalogo WHERE id=?", (out["catalogo_id"],)).fetchone()
            if c:
                for k in ("marca", "nombre", "serie", "anio", "color"):
                    out.setdefault(k, c[k])
                    if not out.get(k):
                        out[k] = c[k]
        if not out.get("nombre"):
            raise ValueError("Falta el nombre")
        out.setdefault("estado", "garaje")
        if not out.get("formato"):
            out["formato"] = "blister"
        if not out.get("cantidad"):
            out["cantidad"] = 1
    return out


SQL_PIEZA = """SELECT p.*, c.imagen AS cat_imagen, c.toy AS cat_toy, c.col AS cat_col
               FROM v_piezas p LEFT JOIN catalogo c ON c.id=p.catalogo_id"""


def listar_piezas(qs):
    q = SQL_PIEZA + " WHERE 1=1"
    args = []
    estado = qs.get("estado")
    if estado:
        q += " AND p.estado=?"; args.append(estado)
    for campo in ("marca", "serie", "color", "formato"):
        if qs.get(campo):
            q += f" AND lower(p.{campo})=lower(?)"; args.append(qs[campo])
    if qs.get("anio"):
        q += " AND p.anio=?"; args.append(int(qs["anio"]))
    if qs.get("venta") == "1":
        q += " AND (p.en_venta=1 OR p.cantidad>1) AND p.estado='garaje'"
    if qs.get("pendiente") in PENDIENTES:
        q += " AND " + PENDIENTES[qs["pendiente"]].replace("{t}", "p.")
    if qs.get("etiqueta"):
        q += " AND lower(p.etiquetas) LIKE ?"; args.append(f"%{qs['etiqueta'].lower()}%")
    if qs.get("q"):
        for w in qs["q"].split():
            q += " AND lower(p.nombre||' '||ifnull(p.serie,'')||' '||ifnull(p.marca,'')||' '||ifnull(p.notas,'')) LIKE ?"
            args.append(f"%{w.lower()}%")
    orden = {"nombre": "p.nombre COLLATE NOCASE", "anio": "p.anio DESC, p.nombre",
             "valor": "p.valor_actual DESC",
             "marca": "p.marca, p.serie, p.nombre"}.get(qs.get("orden"), "p.creado DESC")
    q += " ORDER BY " + orden
    with db() as con:
        return rows(con.execute(q, args))


# piezas a las que les falta un dato: sin precio de mercado ni valor manual / sin precio de compra
PENDIENTES = {"sin_tasar": "{t}valor_mercado IS NULL AND {t}valor_estimado IS NULL",
              "sin_compra": "{t}precio_pagado IS NULL"}


def facetas_piezas(estado):
    out = {}
    with db() as con:
        for k, cond in PENDIENTES.items():
            out[k] = con.execute(f"SELECT COUNT(*) FROM piezas WHERE estado=? AND {cond.replace('{t}', '')}",
                                 (estado,)).fetchone()[0]
        for campo in ("marca", "serie", "anio", "color"):
            out[campo] = [r[0] for r in con.execute(
                f"SELECT DISTINCT {campo} FROM piezas WHERE estado=? AND {campo} IS NOT NULL "
                f"AND {campo}<>'' ORDER BY {campo}", (estado,))]
    return out


def stats():
    with db() as con:
        g = con.execute("""SELECT COUNT(*) modelos, ifnull(SUM(cantidad),0) piezas,
                    ifnull(SUM(precio_pagado*cantidad),0) gastado,
                    ifnull(SUM(valor_actual*cantidad),0) valor,
                    ifnull(SUM(CASE WHEN cantidad>1 THEN cantidad-1 ELSE 0 END),0) repes,
                    ifnull(SUM(en_venta),0) en_venta
                    FROM v_piezas WHERE estado='garaje'""").fetchone()
        w = con.execute("SELECT COUNT(*) n, ifnull(SUM(valor_estimado),0) v "
                        "FROM v_piezas WHERE estado='wishlist'").fetchone()

        def agrupa(campo, limite=12):
            return rows(con.execute(
                f"""SELECT ifnull(nullif({campo},''),'(sin dato)') k, SUM(cantidad) n,
                    ifnull(SUM(valor_actual*cantidad),0) valor
                    FROM v_piezas WHERE estado='garaje' GROUP BY k ORDER BY n DESC LIMIT ?""", (limite,)))

        top = rows(con.execute(
            """SELECT id,nombre,marca,serie,anio,valor_actual valor
               FROM v_piezas WHERE estado='garaje' AND valor_actual IS NOT NULL
               ORDER BY valor DESC LIMIT 10"""))
        meses = rows(con.execute(
            """SELECT strftime('%Y-%m', creado,'unixepoch') k, SUM(cantidad) n,
                      ifnull(SUM(precio_pagado*cantidad),0) gastado
               FROM v_piezas WHERE estado='garaje' GROUP BY k ORDER BY k DESC LIMIT 12"""))
        cat = con.execute("SELECT COUNT(*) FROM catalogo").fetchone()[0]
    return {"garaje": dict(g), "wishlist": dict(w), "por_marca": agrupa("marca"),
            "por_serie": agrupa("serie"), "por_anio": agrupa("anio"),
            "top_valor": top, "por_mes": meses[::-1], "catalogo": cat}


# --------------------------------------------------------------- catálogo
def buscar_catalogo(qs):
    q = "SELECT * FROM catalogo WHERE 1=1"
    args = []
    for campo in ("marca", "serie"):
        if qs.get(campo):
            q += f" AND lower({campo})=lower(?)"; args.append(qs[campo])
    if qs.get("anio"):
        q += " AND anio=?"; args.append(int(qs["anio"]))
    if qs.get("q"):
        for w in qs["q"].split():
            q += " AND lower(nombre||' '||ifnull(serie,'')||' '||ifnull(toy,'')||' '||ifnull(col,'')) LIKE ?"
            args.append(f"%{w.lower()}%")
    lim = min(int(qs.get("limit", 60)), 200)
    off = int(qs.get("offset", 0))
    q += " ORDER BY anio DESC, CAST(col AS INTEGER), nombre LIMIT ? OFFSET ?"
    args += [lim, off]
    with db() as con:
        return marcar_poseidos(rows(con.execute(q, args)))


def facetas_catalogo(qs):
    with db() as con:
        marcas = [r[0] for r in con.execute("SELECT DISTINCT marca FROM catalogo ORDER BY marca")]
        a_q, a_args = "SELECT DISTINCT anio FROM catalogo WHERE anio IS NOT NULL", []
        s_q, s_args = "SELECT serie, COUNT(*) n FROM catalogo WHERE serie<>''", []
        if qs.get("marca"):
            a_q += " AND marca=?"; a_args.append(qs["marca"])
            s_q += " AND marca=?"; s_args.append(qs["marca"])
        if qs.get("anio"):
            s_q += " AND anio=?"; s_args.append(int(qs["anio"]))
        anios = [r[0] for r in con.execute(a_q + " ORDER BY anio DESC", a_args)]
        series = [r[0] for r in con.execute(s_q + " GROUP BY serie ORDER BY n DESC LIMIT 150", s_args)]
    return {"marcas": marcas, "anios": anios, "series": series}


# ---------------------------------------------------------------- tasación
def hoy():
    return time.strftime("%Y-%m-%d")


def foto_diaria(fecha=None):
    """Guarda cómo está la colección hoy (una fila por pieza). Es la base del gráfico."""
    fecha = fecha or hoy()
    with _db_lock, db() as con:
        con.execute("DELETE FROM cartera_diaria WHERE fecha=?", (fecha,))
        con.execute("""INSERT INTO cartera_diaria
            (fecha,pieza_id,nombre,marca,serie,etiquetas,cantidad,valor_unit,coste_unit)
            SELECT ?, id, nombre, ifnull(nullif(marca,''),'(sin marca)'), serie, etiquetas,
                   cantidad, valor_actual, precio_pagado
            FROM v_piezas WHERE estado='garaje'""", (fecha,))


UA_WEB = ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/126.0 Mobile Safari/537.36")


def _items_wallapop(obj, out):
    """Recorre la respuesta buscando anuncios ({title, price}), sea cual sea su anidación."""
    if isinstance(obj, dict):
        t, p = obj.get("title"), obj.get("price")
        if isinstance(t, str) and p is not None:
            v = p.get("amount") if isinstance(p, dict) else p
            res = obj.get("reserved")
            reservado = res.get("flag") if isinstance(res, dict) else bool(res)
            try:
                if not reservado:
                    slug = obj.get("web_slug")
                    out.append({"precio": float(v), "titulo": t, "fuente": "wallapop",
                                "url": f"https://es.wallapop.com/item/{slug}" if slug else None})
            except (TypeError, ValueError):
                pass
            return
        for v in obj.values():
            _items_wallapop(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _items_wallapop(v, out)


def precios_wallapop(q, cfg):
    lat, lon = (cfg.get("ubicacion") or [40.4168, -3.7038])[:2]
    params = {"keywords": q, "source": "search_box", "order_by": "most_relevance",
              "latitude": lat, "longitude": lon}
    req = urllib.request.Request(
        "https://api.wallapop.com/api/v3/search?" + urllib.parse.urlencode(params),
        headers={"User-Agent": UA_WEB, "Accept": "application/json, text/plain, */*",
                 "Accept-Language": "es-ES,es;q=0.9", "X-DeviceOS": "0",
                 "Origin": "https://es.wallapop.com", "Referer": "https://es.wallapop.com/"})
    with urllib.request.urlopen(req, timeout=30) as r:
        js = json.loads(r.read().decode())
    out = []
    _items_wallapop(js, out)
    return out


PAISES_UE = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT",
              "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"}

_ebay_tok = {"t": None, "exp": 0.0}


def ebay_token(cfg):
    if _ebay_tok["t"] and time.time() < _ebay_tok["exp"] - 120:
        return _ebay_tok["t"]
    cred = base64.b64encode(f"{cfg['ebay_app_id']}:{cfg['ebay_cert_id']}".encode()).decode()
    data = urllib.parse.urlencode({"grant_type": "client_credentials",
                                   "scope": "https://api.ebay.com/oauth/api_scope"}).encode()
    req = urllib.request.Request("https://api.ebay.com/identity/v1/oauth2/token", data=data,
                                 method="POST", headers={
                                     "Authorization": "Basic " + cred,
                                     "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        js = json.loads(r.read().decode())
    _ebay_tok.update(t=js["access_token"], exp=time.time() + int(js.get("expires_in", 7200)))
    return _ebay_tok["t"]


def precios_ebay(q, cfg):
    if not (cfg.get("ebay_app_id") and cfg.get("ebay_cert_id")):
        return []
    params = {"q": q, "limit": "100",
              "filter": "buyingOptions:{FIXED_PRICE},priceCurrency:EUR,deliveryCountry:ES"}
    req = urllib.request.Request(
        "https://api.ebay.com/buy/browse/v1/item_summary/search?" + urllib.parse.urlencode(params),
        headers={"Authorization": "Bearer " + ebay_token(cfg), "X-EBAY-C-MARKETPLACE-ID": "EBAY_ES",
                 "Accept-Language": "es-ES", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        js = json.loads(r.read().decode())
    out = []
    for it in js.get("itemSummaries") or []:
        pr = it.get("price") or {}
        pais = ((it.get("itemLocation") or {}).get("country") or "").upper()
        if pais not in PAISES_UE:
            continue  # solo vendedores de la Unión Europea
        if pr.get("currency") == "EUR":
            try:
                out.append({"precio": float(pr["value"]), "titulo": it.get("title", ""),
                            "fuente": "ebay", "url": it.get("itemWebUrl"), "id": it.get("itemId")})
            except (KeyError, TypeError, ValueError):
                pass
    return out


_vinted = {"op": None, "cj": None, "t": 0.0}


def _vinted_sesion(nueva=False):
    """Sesión anónima de vinted.es: la portada da las cookies access_token_web y anon_id."""
    if _vinted["op"] and not nueva and time.time() - _vinted["t"] < 1800:
        return _vinted["op"], _vinted["cj"]
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", UA_WEB), ("Accept-Language", "es-ES,es;q=0.9")]
    op.open("https://www.vinted.es/", timeout=30).read()
    _vinted.update(op=op, cj=cj, t=time.time())
    return op, cj


def _items_vinted(js):
    """Anuncios de la respuesta, venga en js['items'] o anidada en otra clave."""
    lista = js.get("items") if isinstance(js, dict) else None
    if not isinstance(lista, list):
        lista = []

        def buscar(o):
            if isinstance(o, dict):
                if isinstance(o.get("title"), str) and "price" in o:
                    lista.append(o)
                    return
                for v in o.values():
                    buscar(v)
            elif isinstance(o, list):
                for v in o:
                    buscar(v)
        buscar(js)
    out = []
    for it in lista:
        p = it.get("price")
        if isinstance(p, dict):
            v, mon = p.get("amount"), p.get("currency_code") or p.get("currency") or "EUR"
        else:
            v, mon = p, it.get("currency") or "EUR"
        if mon != "EUR" or it.get("is_reserved") or it.get("is_closed"):
            continue
        try:
            out.append({"precio": float(str(v).replace(",", ".")), "titulo": it.get("title") or "",
                        "fuente": "vinted", "url": it.get("url")})
        except (TypeError, ValueError):
            pass
    return out


def precios_vinted(q, cfg):
    # desde sep. 2026 la búsqueda está en api.vinted.es/svc-catalogue/items, con el token de la
    # cookie access_token_web como Bearer y la cookie anon_id en x-anon-id (sin filtros vacíos)
    url = "https://api.vinted.es/svc-catalogue/items?" + urllib.parse.urlencode(
        {"search_text": q, "page": 1, "per_page": 96, "order": "relevance", "currency": "EUR"})
    for intento in (0, 1):
        op, cj = _vinted_sesion(nueva=bool(intento))
        galletas = {c.name: c.value for c in cj}
        cab = {"Accept": "application/json, text/plain, */*", "Origin": "https://www.vinted.es",
               "Referer": "https://www.vinted.es/catalog?search_text=" + urllib.parse.quote(q)}
        if galletas.get("access_token_web"):
            cab["Authorization"] = "Bearer " + galletas["access_token_web"]
        if galletas.get("anon_id"):
            cab["x-anon-id"] = galletas["anon_id"]
        try:
            with op.open(urllib.request.Request(url, headers=cab), timeout=30) as r:
                return _items_vinted(json.loads(r.read().decode()))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and not intento:
                continue  # token caducado: nueva sesión y otro intento
            raise
    return []


# --- eBay vendidos: la API pública no da ventas cerradas, así que se lee la búsqueda
# «Artículos vendidos» de ebay.es (últimos ~90 días) y se filtra por país del vendedor.
PAISES_UE_ES = {"alemania", "austria", "belgica", "bulgaria", "chipre", "croacia", "dinamarca", "eslovaquia",
                "eslovenia", "espana", "estonia", "finlandia", "francia", "grecia", "hungria", "irlanda", "italia",
                "letonia", "lituania", "luxemburgo", "malta", "paises bajos", "holanda", "polonia", "portugal",
                "republica checa", "chequia", "rumania", "rumanía", "suecia"}
PAISES_FUERA_ES = {"reino unido", "estados unidos", "china", "hong kong", "japon", "canada", "australia", "suiza",
                   "noruega", "turquia", "tailandia", "malasia", "taiwan", "corea del sur", "mexico", "brasil",
                   "israel", "ucrania", "serbia", "singapur", "indonesia", "filipinas", "india", "rusia",
                   "nueva zelanda", "emiratos arabes unidos", "sudafrica", "argentina", "chile", "islandia",
                   "bosnia y herzegovina", "macedonia del norte", "albania", "moldavia", "georgia", "vietnam"}


def _sin_acentos(t):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


def _precio_eur(txt):
    if not txt or re.search(r"\b(?:a|to)\s+(?:EUR|€|US|\d)", txt):  # rangos «10,00 EUR a 15,00 EUR»
        return None
    if re.search(r"\b(GBP|USD|US \$|£|\$|CHF|PLN|SEK|DKK|CZK|HUF)\b", txt) and "EUR" not in txt and "€" not in txt:
        return None
    m = re.search(r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}|\d+)\s*(?:EUR|€)|(?:EUR|€)\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}|\d+)", txt)
    if not m:
        return None
    n = (m.group(1) or m.group(2)).replace(".", "").replace(",", ".")
    try:
        return float(n)
    except ValueError:
        return None


def _texto(html):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", "|", t)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#x27;", "'").replace("&quot;", '"')
    return [p.strip() for p in t.split("|") if p.strip()]


def _clase(chunk, nombres):
    m = re.search(r'<(div|span|h3|a|p)\b[^>]*class="[^"]*(?:%s)[^"]*"[^>]*>(.*?)</\1>' % nombres, chunk, re.S)
    return " ".join(_texto(m.group(2))) if m else ""


def _items_ebay_vendidos(html):
    out = []
    trozos = re.split(r'(?=<li[^>]*class="[^"]*\bs-(?:item|card)\b)', html)
    for ch in trozos[1:]:
        piezas = _texto(ch)
        todo = " ".join(piezas)
        if not re.search(r"\bVendid[oa]s?\b", todo):
            continue  # anuncios patrocinados o sugerencias, no ventas
        titulo = _clase(ch, r"s-item__title|s-card__title")
        titulo = re.sub(r"^(Nuevo anuncio|NUEVO ANUNCIO)\s*", "", titulo)
        titulo = titulo.replace("Se abre en una ventana o pestaña nueva", "").strip()
        if not titulo or titulo.lower().startswith("shop on ebay"):
            continue
        precio = _precio_eur(_clase(ch, r"s-item__price|s-card__price"))
        if precio is None:
            continue
        pais = "espana"  # sin país = vendedor en España
        for p in piezas:
            m = re.match(r"^(?:de|desde)\s+(.+)$", p, re.I)
            if m:
                c = _sin_acentos(m.group(1).strip().lower())
                if c in PAISES_UE_ES or c in PAISES_FUERA_ES:
                    pais = c
                    break
        if pais not in PAISES_UE_ES:
            continue  # solo ventas de vendedores de la UE
        url = None
        mu = re.search(r'href="(https://www\.ebay\.[a-z.]+/itm/[^"?]+)', ch)
        if mu:
            url = mu.group(1)
        out.append({"precio": precio, "titulo": titulo, "fuente": "ebay_vendidos", "url": url, "vendido": True})
    return out


_ebay_web = {"op": None, "t": 0.0}
CAB_NAVEGADOR = [("User-Agent", UA_WEB), ("Accept-Language", "es-ES,es;q=0.9,en;q=0.8"),
                 ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"),
                 ("Upgrade-Insecure-Requests", "1"), ("Sec-Fetch-Dest", "document"), ("Sec-Fetch-Mode", "navigate"),
                 ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-User", "?1")]


def _ebay_sesion(nueva=False):
    """Como un navegador: entra primero en la portada para recoger las cookies de eBay."""
    if _ebay_web["op"] and not nueva and time.time() - _ebay_web["t"] < 3600:
        return _ebay_web["op"]
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    op.addheaders = CAB_NAVEGADOR
    try:
        op.open("https://www.ebay.es/", timeout=30).read()
    except urllib.error.HTTPError:
        pass  # aunque la portada falle, se intenta la búsqueda
    _ebay_web.update(op=op, t=time.time())
    return op


def precios_ebay_vendidos(q, cfg):
    params = {"_nkw": q, "LH_Sold": "1", "LH_Complete": "1", "_ipg": "120", "_sop": "13"}
    url = "https://www.ebay.es/sch/i.html?" + urllib.parse.urlencode(params)
    for intento in (0, 1):
        op = _ebay_sesion(nueva=bool(intento))
        try:
            with op.open(urllib.request.Request(url, headers={"Referer": "https://www.ebay.es/"}), timeout=40) as r:
                html = r.read().decode("utf-8", "replace")
            return _items_ebay_vendidos(html)
        except urllib.error.HTTPError as e:
            if e.code == 403 and not intento:
                continue
            if e.code == 403:
                raise RuntimeError("eBay bloquea la lectura de vendidos desde la Pi (403, antibots)")
            raise
    return []


def imagen_pieza(p):
    """Bytes de la foto de la pieza: la tuya o, si no, la de su modelo en el catálogo."""
    if p.get("foto"):
        ruta = os.path.join(PHOTOS, p["foto"])
        if os.path.isfile(ruta):
            with open(ruta, "rb") as fh:
                return fh.read()
    url = p.get("cat_imagen")
    if not url and p.get("catalogo_id"):
        with db() as con:
            r = con.execute("SELECT imagen FROM catalogo WHERE id=?", (p["catalogo_id"],)).fetchone()
        url = r["imagen"] if r else None
    if url and url.startswith("/fotos/"):
        ruta = os.path.join(PHOTOS, url[len("/fotos/"):])
        if os.path.isfile(ruta):
            with open(ruta, "rb") as fh:
                return fh.read()
    elif url and url.startswith("http"):
        req = urllib.request.Request(url, headers={"User-Agent": UA_WEB})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read(6 * 1024 * 1024)
    return None


def precios_ebay_imagen(q, cfg, p=None):
    """Búsqueda por imagen de la API de eBay (anuncios activos, vendedores de la UE)."""
    if not p or not (cfg.get("ebay_app_id") and cfg.get("ebay_cert_id")):
        return []
    img = imagen_pieza(p)
    if not img:
        return []
    params = {"limit": "50",
              "filter": "buyingOptions:{FIXED_PRICE},priceCurrency:EUR,deliveryCountry:ES"}
    datos = json.dumps({"image": base64.b64encode(img).decode()}).encode()
    js, ultimo = None, None
    # la búsqueda por imagen no está en todos los mercados: si eBay España responde 409,
    # se prueba en otros mercados del euro (el filtro de vendedor UE se mantiene)
    for mercado in cfg.get("ebay_mercados_imagen") or ["EBAY_ES", "EBAY_DE", "EBAY_FR", "EBAY_IT"]:
        req = urllib.request.Request(
            "https://api.ebay.com/buy/browse/v1/item_summary/search_by_image?" + urllib.parse.urlencode(params),
            data=datos, method="POST",
            headers={"Authorization": "Bearer " + ebay_token(cfg), "X-EBAY-C-MARKETPLACE-ID": mercado,
                     "Content-Type": "application/json", "Accept-Language": "es-ES", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                js = json.loads(r.read().decode())
            break
        except urllib.error.HTTPError as e:
            ultimo = e
            if e.code != 409:
                raise
    if js is None:
        raise ultimo
    out = []
    for it in js.get("itemSummaries") or []:
        pr = it.get("price") or {}
        pais = ((it.get("itemLocation") or {}).get("country") or "").upper()
        if pais not in PAISES_UE or pr.get("currency") != "EUR":
            continue
        try:
            out.append({"precio": float(pr["value"]), "titulo": it.get("title", ""), "fuente": "ebay_imagen",
                        "url": it.get("itemWebUrl"), "id": it.get("itemId")})
        except (KeyError, TypeError, ValueError):
            pass
    return out


FUENTES_PRECIO = {"wallapop": precios_wallapop, "vinted": precios_vinted, "ebay": precios_ebay,
                  "ebay_vendidos": precios_ebay_vendidos, "ebay_imagen": precios_ebay_imagen}
RUIDO = re.compile(r"\b(lote|lot|pack|bundle|set de|coleccion completa|\d{1,3} ?(coches|cars|unidades|uds)"
                   r"|x ?\d{1,2}|caja vac\w*|solo caja|custom|repuesto|ruedas?|pegatinas?|vitrina|expositor)\b",
                   re.I)
SUELTO = re.compile(r"\b(suelt[oa]s?|loose|unboxed|sin (?:blister|blíster|caja|carta|cart[oó]n|embalaje|packaging)"
                    r"|out of (?:box|package|blister)|no (?:box|package|blister)|ohne (?:ovp|blister|karton|verpackung)"
                    r"|lose|sans (?:boite|boîte|blister)|sfus[oi]|senza (?:scatola|blister))\b", re.I)
VARIANTE = re.compile(r"\b(sth|\$th|super ?treasure|treasure ?hunt|t ?hunt|rlc|red ?line ?club|chase|zamac"
                      r"|elite ?64|mattel ?creations)\b", re.I)
# ediciones de coleccionista: si la pieza es una, el anuncio tiene que decirlo (si no, es el básico de 5 €)
PREMIUM = re.compile(r"\b(rlc|red ?line ?club|mattel ?creations|creations exclusive|elite ?64)\b", re.I)
STH = re.compile(r"\b(sth|\$th|super ?treasure)\b", re.I)


def edicion(p):
    """'super treasure hunt', 'elite 64', 'rlc' o '' según etiquetas, serie y nombre de la pieza."""
    txt = " ".join(str(p.get(k) or "") for k in ("etiquetas", "serie", "nombre")).lower()
    if STH.search(txt):
        return "super treasure hunt"
    if re.search(r"\belite ?64\b", txt):
        return "elite 64"
    if PREMIUM.search(txt):
        return "rlc"
    return ""
STOP = {"the", "and", "con", "del", "los", "las", "hot", "wheels", "matchbox", "diecast", "escala", "164"}


def consulta_auto(p):
    q = f"{p.get('marca') or ''} {p.get('nombre') or ''}"
    q = re.sub(r"[()\[\]\"“”]", " ", q)
    ed = edicion(p)
    if ed and ed not in normal(q):
        q += " " + ed
    return re.sub(r"\s+", " ", q).strip()


def relevantes(items, referencia, marca, umbral=0.6, solo_embalado=True):
    marca_w = set(normal(marca).split())
    toks = [w for w in normal(referencia).split() if len(w) > 1 and w not in marca_w and w not in STOP]
    necesarios = max(1, math.ceil(len(toks) * umbral))
    ref = normal(referencia)
    ok = []
    for it in items:
        if RUIDO.search(it["titulo"]):
            continue
        if solo_embalado and SUELTO.search(it["titulo"]):
            continue  # coche suelto: vale menos que en blister o caja
        # las variantes caras (TH, STH, RLC...) solo cuentan si la pieza lo es
        variante = VARIANTE.search(it["titulo"])
        if variante and not VARIANTE.search(ref):
            continue
        # y al revés: si la pieza es RLC/Elite/STH, el anuncio tiene que serlo también
        if STH.search(ref) and not STH.search(it["titulo"]):
            continue
        if PREMIUM.search(ref) and not PREMIUM.search(it["titulo"]):
            continue
        tt = normal(it["titulo"])
        palabras = set(tt.split())
        if sum(1 for w in toks if w in palabras or (len(w) > 3 and w in tt)) >= necesarios:
            ok.append(it)
    return ok


def resumen_precios(items, peso_vendidos=2):
    ps = []
    for i in items:
        if 0.3 <= i["precio"] <= 5000:
            ps += [i["precio"]] * (max(1, int(peso_vendidos)) if i.get("vendido") else 1)
    ps.sort()
    if len(ps) >= 4:  # quita extremos (rango intercuartílico)
        q1, _, q3 = statistics.quantiles(ps, n=4)
        iqr = q3 - q1
        ps = [p for p in ps if q1 - 1.5 * iqr <= p <= q3 + 1.5 * iqr]
    if not ps:
        return None
    validos = set(ps)
    return {"mediana": round(statistics.median(ps), 2), "minimo": ps[0], "maximo": ps[-1],
            "muestras": sum(1 for i in items if i["precio"] in validos),
            "vendidos": sum(1 for i in items if i.get("vendido") and i["precio"] in validos)}


def tasar_pieza(p, cfg):
    """Busca la pieza en las fuentes y devuelve el resumen de precios (no guarda nada)."""
    personal = (p.get("busqueda") or "").strip()
    q = personal or consulta_auto(p)
    items, por_fuente, errores, vistos = [], {}, [], set()
    for f in cfg.get("fuentes_precio") or []:
        fn = FUENTES_PRECIO.get(f)
        if not fn:
            continue
        try:
            lst = fn(q, cfg, p) if f == "ebay_imagen" else fn(q, cfg)
        except Exception as e:
            detalle = ""
            if isinstance(e, urllib.error.HTTPError):
                try:  # el mensaje de la web explica el motivo mejor que el código
                    cuerpo = e.read().decode(errors="replace")
                    m = re.search(r'"(?:message|longMessage|error_description)"\s*:\s*"([^"]{1,200})', cuerpo)
                    detalle = " (" + (m.group(1) if m else cuerpo[:150].strip()) + ")"
                except Exception:
                    pass
            errores.append(f"{f}: {e}{detalle}")
            lst = []
        # a los de imagen se les exige menos título (la foto ya filtra), pero algo sí: devuelve coches parecidos
        lst = relevantes(lst, q, p.get("marca") or "", 0.4 if f == "ebay_imagen" else 0.6,
                         cfg.get("solo_embalado", True))
        lst = [i for i in lst if not i.get("id") or i["id"] not in vistos]
        vistos.update(i["id"] for i in lst if i.get("id"))
        por_fuente[f] = len(lst)
        items += lst
    res = resumen_precios(items, cfg.get("peso_vendidos", 2))
    items.sort(key=lambda i: i["precio"])
    return {"consulta": q, "resumen": res, "por_fuente": por_fuente, "errores": errores,
            "muestras": items[:40]}


def guardar_cotizacion(p, r, cfg):
    res = r.get("resumen")
    prev = p.get("valor_mercado")
    with db() as con:  # si ha cambiado la búsqueda, el valor anterior era de otra cosa: no vale
        ult = con.execute("SELECT consulta FROM cotizaciones WHERE pieza_id=? AND fecha<=? "
                          "ORDER BY fecha DESC LIMIT 1", (p["id"], hoy())).fetchone()
    if ult and (ult[0] or "").lower() != (r.get("consulta") or "").lower():
        prev = None
        if not res or res["muestras"] < 2:  # y sin datos nuevos, mejor sin tasar que mal tasada
            with _db_lock, db() as con:
                con.execute("UPDATE piezas SET valor_mercado=NULL, valor_mercado_fecha=NULL WHERE id=?", (p["id"],))
                con.execute("DELETE FROM cotizaciones WHERE pieza_id=? AND fecha=?", (p["id"], hoy()))
            return None
    if not res or res["muestras"] < 2:
        return None
    s = min(0.95, max(0.0, float(cfg.get("suavizado", 0.5) or 0)))
    nuevo = res["mediana"] if prev is None else round(prev * s + res["mediana"] * (1 - s), 2)
    with _db_lock, db() as con:
        con.execute("""INSERT OR REPLACE INTO cotizaciones
            (pieza_id,fecha,mediana,minimo,maximo,muestras,fuentes,consulta) VALUES (?,?,?,?,?,?,?,?)""",
                    (p["id"], hoy(), res["mediana"], res["minimo"], res["maximo"], res["muestras"],
                     json.dumps(r["por_fuente"]), r["consulta"]))
        con.execute("UPDATE piezas SET valor_mercado=?, valor_mercado_fecha=? WHERE id=?",
                    (nuevo, hoy(), p["id"]))
    return nuevo


TASA = {"activo": False, "log": [], "hechas": 0, "total": 0, "inicio": None, "fin": None}


def log_tasa(msg):
    TASA["log"].append(time.strftime("%H:%M:%S ") + msg)
    TASA["log"] = TASA["log"][-300:]
    print("[tasar]", msg, flush=True)


def tasar_todo(solo_id=None):
    if TASA["activo"]:
        return
    cfg = load_config()
    TASA.update(activo=True, log=[], hechas=0, total=0, inicio=time.time(), fin=None)
    try:
        q = "SELECT * FROM piezas WHERE estado='garaje' AND ifnull(tasar,1)=1"
        with db() as con:
            if isinstance(solo_id, (list, tuple)):  # varias concretas (p. ej. las añadidas desde un lote)
                ps = rows(con.execute(q + f" AND id IN ({','.join('?' * len(solo_id))})", list(solo_id)))
            else:
                ps = rows(con.execute(q + " AND id=?", (solo_id,)) if solo_id else con.execute(q))
        TASA["total"] = len(ps)
        if not cfg.get("fuentes_precio"):
            log_tasa("No hay fuentes de precio activadas (Ajustes)")
        cache, fuentes_con_error = {}, set()
        for n, p in enumerate(ps):
            clave = (((p.get("busqueda") or "").strip() or consulta_auto(p)).lower(),
                     p.get("foto") or p.get("catalogo_id"))
            if clave not in cache:
                if n:
                    time.sleep(float(cfg.get("pausa_tasacion", 4)))
                cache[clave] = tasar_pieza(p, cfg)
            r = cache[clave]
            nuevo = guardar_cotizacion(p, r, cfg)
            for e in r["errores"]:
                log_tasa(f"{p['nombre']}: error {e}")
                fuentes_con_error.add(e.split(":")[0])
            if nuevo is None:
                log_tasa(f"{p['nombre']}: sin anuncios suficientes ({r['consulta']})")
            else:
                res = r["resumen"]
                log_tasa(f"{p['nombre']}: {nuevo:.2f} (mediana {res['mediana']:.2f}, {res['muestras']} anuncios)")
            TASA["hechas"] = n + 1
        if not solo_id:
            cfg = load_config()
            cfg["ultima_tasacion"] = hoy()
            save_config(cfg)
    except Exception as e:
        log_tasa("Error: " + repr(e))
        traceback.print_exc()
        if not solo_id:
            aviso_pihub("Garaje64: la tasación ha fallado", repr(e)[:300], 4)
        solo_id = solo_id or -1  # ya avisado
    finally:
        foto_diaria()
        TASA.update(activo=False, fin=time.time())
        log_tasa("Tasación terminada")
    if not solo_id:
        try:
            aviso_tasacion(len(ps), fuentes_con_error)
        except Exception:
            traceback.print_exc()


def tasar_una(pid):
    """Tasa una pieza al momento (botón de la tarjeta o de la ficha) y devuelve la pieza actualizada."""
    if TASA["activo"]:
        raise ValueError("Hay una tasación general en marcha; espera a que termine")
    with db() as con:
        p = con.execute("SELECT * FROM piezas WHERE id=?", (pid,)).fetchone()
    if not p:
        raise ValueError("No existe esa pieza")
    p = dict(p)
    if p.get("tasar") == 0:
        raise ValueError("Esta pieza tiene «Tasar a diario: No (mi valor)». Cámbialo en Editar para tasarla.")
    cfg = load_config()
    if not cfg.get("fuentes_precio"):
        raise ValueError("No hay fuentes de precio activadas (Ajustes)")
    antes = p.get("valor_mercado")
    r = tasar_pieza(p, cfg)
    nuevo = guardar_cotizacion(p, r, cfg)
    log_tasa(f"{p['nombre']}: " + (f"{nuevo:.2f}" if nuevo is not None else f"sin anuncios suficientes ({r['consulta']})"))
    try:
        foto_diaria()
    except Exception:
        traceback.print_exc()
    with db() as con:
        pieza = rows(con.execute(SQL_PIEZA + " WHERE p.id=?", (pid,)))[0]
    return {"pieza": pieza, "antes": antes, "valor": nuevo, "consulta": r["consulta"],
            "resumen": r["resumen"], "por_fuente": r["por_fuente"], "errores": r["errores"]}


# ---------------------------------------------------------- Pi Monitor
def _pihub(ruta, datos):
    cfg = load_config()
    base = (cfg.get("pihub_url") or "").rstrip("/")
    if not base:
        return None
    req = urllib.request.Request(base + ruta, data=json.dumps(datos).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode() or "{}")


def aviso_pihub(titulo, msg, prio=3):
    """Evento para el feed de Pi Monitor (pi-agent lo acepta desde la propia Pi sin token)."""
    try:
        _pihub("/api/evento", {"unit": load_config().get("pihub_unit"), "bot": load_config().get("pihub_unit"),
                               "titulo": titulo, "msg": msg, "prio": prio, "cat": "diecast"})
    except Exception as e:
        print(f"[pihub] no se pudo enviar el aviso: {e}", flush=True)


def aviso_tasacion(n_piezas, fuentes_con_error):
    r = cartera({"rango": "7D"})["resumen"]
    mon = load_config().get("moneda", "€")
    eur = lambda v: f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + f" {mon}"
    signo = lambda v: ("+" if v >= 0 else "−") + eur(abs(v))
    pct = f" ({r['cambio_dia_pct'] * 100:+.1f} %)".replace(".", ",") if r.get("cambio_dia_pct") is not None else ""
    msg = f"Hoy {signo(r['cambio_dia'])}{pct} · {r['piezas']} pieza{'s' if r['piezas'] != 1 else ''} · ganancia total {signo(r['ganancia'])}"
    if fuentes_con_error:
        msg += " · fuentes con error: " + ", ".join(sorted(fuentes_con_error))
    aviso_pihub(f"Garaje64: colección {eur(r['valor'])}", msg, 4 if fuentes_con_error else 2)


def latidos():
    """Señal de vida cada minuto para que pi-agent detecte si Garaje64 se cuelga."""
    while True:
        try:
            _pihub("/api/latido", {"unit": load_config().get("pihub_unit")})
        except Exception:
            pass  # pi-agent apagado o Garaje64 aún sin enlazar: no es un error de Garaje64
        time.sleep(60)


def planificador():
    """Cada minuto: asegura la foto de hoy y lanza la tasación diaria a su hora."""
    while True:
        try:
            with db() as con:
                hay = con.execute("SELECT 1 FROM cartera_diaria WHERE fecha=? LIMIT 1", (hoy(),)).fetchone()
            if not hay:
                foto_diaria()
            cfg = load_config()
            if (cfg.get("tasacion_auto", True) and cfg.get("ultima_tasacion") != hoy()
                    and time.strftime("%H:%M") >= (cfg.get("hora_tasacion") or "04:30")
                    and not TASA["activo"]):
                tasar_todo()
        except Exception:
            traceback.print_exc()
        time.sleep(60)


RANGOS = {"7D": 7, "1M": 30, "3M": 91, "6M": 182, "1A": 365, "TODO": 100000}


def reducir(lista, n=40):
    if len(lista) <= n:
        return lista
    paso = (len(lista) - 1) / (n - 1)
    return [lista[round(i * paso)] for i in range(n)]


def cartera(qs):
    marcas = [m for m in (qs.get("marcas") or "").split("|") if m]
    rango = (qs.get("rango") or "1M").upper()
    dias = RANGOS.get(rango, 30)
    desde = time.strftime("%Y-%m-%d", time.localtime(time.time() - dias * 86400))
    filtro, args = "", [desde]
    if marcas:
        filtro = " AND marca IN (%s)" % ",".join("?" * len(marcas))
        args += marcas
    with db() as con:
        serie = rows(con.execute(f"""SELECT fecha, ROUND(SUM(cantidad*valor_unit),2) valor,
                ROUND(SUM(CASE WHEN coste_unit IS NOT NULL THEN cantidad*coste_unit END),2) coste,
                SUM(cantidad) piezas
                FROM cartera_diaria WHERE fecha>=?{filtro} GROUP BY fecha ORDER BY fecha""", args))
        det = rows(con.execute(f"""SELECT fecha,pieza_id,nombre,marca,serie,cantidad,valor_unit,coste_unit
                FROM cartera_diaria WHERE fecha>=?{filtro} ORDER BY fecha""", args))
        ult = con.execute("SELECT MAX(fecha) FROM cartera_diaria").fetchone()[0]
        todas = [r[0] for r in con.execute(
            "SELECT marca, SUM(cantidad*valor_unit) v FROM cartera_diaria WHERE fecha=? "
            "GROUP BY marca ORDER BY v DESC", (ult,))]
        imgs = {r["id"]: (("/fotos/" + r["foto"]) if r["foto"] else r["cat_imagen"])
                for r in con.execute(SQL_PIEZA)}
    fechas = [s["fecha"] for s in serie]
    fin = fechas[-1] if fechas else None
    prev = fechas[-2] if len(fechas) > 1 else None
    porp = {}
    for d in det:
        porp.setdefault(d["pieza_id"], []).append(d)
    pos, var_dia, base_dia, var_rango, base_rango, ganancia, coste_g = [], 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    for pid, hist in porp.items():
        u = hist[-1]
        if u["fecha"] != fin:
            continue  # ya no está en la colección
        vu = u["valor_unit"] or 0
        v0 = hist[0]["valor_unit"] or 0
        vprev = next((h["valor_unit"] for h in hist if h["fecha"] == prev), None)
        cant = u["cantidad"] or 1
        var_rango += cant * (vu - v0)
        base_rango += cant * v0
        if vprev is not None:
            var_dia += cant * (vu - vprev)
            base_dia += cant * vprev
        if u["coste_unit"] is not None:
            ganancia += cant * (vu - u["coste_unit"])
            coste_g += cant * u["coste_unit"]
        pos.append({"pieza_id": pid, "nombre": u["nombre"], "marca": u["marca"], "serie": u["serie"],
                    "cantidad": cant, "valor_unit": vu, "valor_total": round(cant * vu, 2),
                    "coste_unit": u["coste_unit"], "imagen": imgs.get(pid),
                    "cambio_dia_pct": ((vu - vprev) / vprev) if vprev else None,
                    "cambio_rango_pct": ((vu - v0) / v0) if v0 else None,
                    "spark": [h["valor_unit"] for h in reducir(hist, 30)]})
    u = serie[-1] if serie else {"valor": 0, "coste": 0, "piezas": 0}
    cfg = load_config()
    return {
        "serie": serie, "posiciones": pos, "marcas": todas, "rango": rango,
        "resumen": {"valor": u["valor"] or 0, "coste": u["coste"] or 0, "piezas": u["piezas"] or 0,
                    "ganancia": round(ganancia, 2), "ganancia_pct": (ganancia / coste_g) if coste_g else None,
                    "cambio_dia": round(var_dia, 2), "cambio_dia_pct": (var_dia / base_dia) if base_dia else None,
                    "cambio_rango": round(var_rango, 2),
                    "cambio_rango_pct": (var_rango / base_rango) if base_rango else None},
        "ultima_tasacion": cfg.get("ultima_tasacion"), "tasando": TASA["activo"],
    }


def historial_pieza(pid):
    with db() as con:
        serie = rows(con.execute("SELECT fecha, valor_unit valor FROM cartera_diaria WHERE pieza_id=? "
                                 "ORDER BY fecha", (pid,)))
        cot = rows(con.execute("SELECT * FROM cotizaciones WHERE pieza_id=? ORDER BY fecha DESC LIMIT 30",
                               (pid,)))
    return {"serie": serie, "cotizaciones": cot}


# ------------------------------------------------------------------ excel
def informe_hojas():
    import datetime as dt
    import exportar_excel as X
    from exportar_excel import F, CABECERA, EURO, PCT, TITULO, NEGRITA, EURO_N, PCT_N, SUBTIT, ENTERO, MUTED

    cfg = load_config()
    mon = cfg.get("moneda", "€")
    ahora = dt.datetime.now()
    fecha = lambda s: dt.date.fromisoformat(s) if s else None
    with db() as con:
        stock = rows(con.execute(SQL_PIEZA + " WHERE p.estado='garaje' ORDER BY p.marca, p.serie, p.nombre"))
        wish = rows(con.execute(SQL_PIEZA + " WHERE p.estado='wishlist' ORDER BY p.marca, p.nombre"))
        ult_cot = {r["pieza_id"]: r for r in rows(con.execute(
            "SELECT c.* FROM cotizaciones c JOIN (SELECT pieza_id, MAX(fecha) f FROM cotizaciones GROUP BY pieza_id) u "
            "ON u.pieza_id=c.pieza_id AND u.f=c.fecha"))}
        desde = (ahora - dt.timedelta(days=90)).strftime("%Y-%m-%d")
        cots = rows(con.execute(
            "SELECT c.*, p.nombre, p.marca FROM cotizaciones c LEFT JOIN piezas p ON p.id=c.pieza_id "
            "WHERE c.fecha>=? ORDER BY c.fecha DESC, p.nombre", (desde,)))
        hist = rows(con.execute(
            "SELECT fecha, marca, SUM(cantidad*valor_unit) v, "
            "SUM(CASE WHEN coste_unit IS NOT NULL THEN cantidad*coste_unit END) c, SUM(cantidad) n "
            "FROM cartera_diaria GROUP BY fecha, marca ORDER BY fecha"))
        n_cat = con.execute("SELECT COUNT(*) FROM catalogo").fetchone()[0]

    # ---------------- Stock (con fórmulas)
    st = X.Hoja("Stock")
    cab = ["ID", "Modelo", "Marca", "Año", "Serie", "Color", "Formato", "Etiquetas", "Cantidad",
           f"Precio pagado/ud", f"Valor actual/ud", "Coste total", "Valor total", "Ganancia", "% ganancia",
           "Origen del valor", "Mercado/ud", "Fecha tasación", "Mín. mercado", "Máx. mercado", "Anuncios",
           "Tasar a diario", "Búsqueda para tasar", "En venta", "Precio venta", "Toy #", "Col #", "Alta", "Notas"]
    st.fila(cab, CABECERA)
    for i, p in enumerate(stock, 2):
        cant = p["cantidad"] or 1
        pag = p["precio_pagado"]
        val = p["valor_actual"] or 0
        if (p.get("tasar") in (None, 1)) and p.get("valor_mercado") is not None:
            origen = "Mercado"
        elif p.get("valor_estimado") is not None:
            origen = "Manual"
        elif pag is not None:
            origen = "Precio pagado"
        else:
            origen = "Sin valor"
        c = ult_cot.get(p["id"]) or {}
        coste = None if pag is None else round(cant * pag, 2)
        vt = round(cant * val, 2)
        gan = None if pag is None else round(vt - coste, 2)
        st.fila([p["id"], p["nombre"], p["marca"], p["anio"], p["serie"], p["color"], p["formato"], p["etiquetas"],
                 cant, pag, val,
                 F(f'IF(J{i}="","",I{i}*J{i})', coste if coste is not None else ""),
                 F(f"I{i}*K{i}", vt),
                 F(f'IF(J{i}="","",M{i}-L{i})', gan if gan is not None else ""),
                 F(f'IF(OR(J{i}="",J{i}=0),"",N{i}/L{i})', (gan / coste) if coste else ""),
                 origen, p.get("valor_mercado"), fecha(p.get("valor_mercado_fecha")),
                 c.get("minimo"), c.get("maximo"), c.get("muestras"),
                 p.get("tasar") in (None, 1), p.get("busqueda"), bool(p.get("en_venta")), p.get("precio_venta"),
                 p.get("cat_toy"), p.get("cat_col"),
                 dt.date.fromtimestamp(p["creado"]) if p.get("creado") else None, p.get("notas")],
                estilos=[ENTERO, None, None, ENTERO, None, None, None, None, ENTERO, EURO, EURO, EURO, EURO, EURO,
                         PCT, None, EURO, None, EURO, EURO, ENTERO, None, None, None, EURO])
    n = len(stock) + 1
    if stock:  # fila de totales (no va al CSV)
        st.fila_total = len(st.filas) + 1
        st.fila(["", "TOTAL", "", "", "", "", "", "", F(f"SUM(I2:I{n})", sum(p["cantidad"] or 1 for p in stock)),
                 "", "", F(f"SUM(L2:L{n})"), F(f"SUM(M2:M{n})"), F(f"SUM(N2:N{n})"),
                 F(f'IF(L{n + 1}=0,"",N{n + 1}/L{n + 1})')],
                SUBTIT, estilos=[None] * 11 + [EURO_N, EURO_N, EURO_N, PCT_N])
    st.congelar = 1
    st.filtro = (1, len(cab), n)
    st.anchos = {1: 6, 2: 34, 3: 14, 4: 7, 5: 20, 6: 12, 7: 10, 8: 18, 9: 9, 10: 13, 11: 13, 12: 13, 13: 13,
                 14: 13, 15: 11, 16: 15, 17: 12, 18: 13, 19: 12, 20: 12, 21: 9, 22: 10, 23: 26, 24: 9, 25: 12,
                 26: 10, 27: 7, 28: 11, 29: 30}

    # ---------------- Resumen
    rs = X.Hoja("Resumen")
    rs.fila(["Garaje64 · Informe de la colección"], TITULO)
    rs.fila([f"Exportado el {ahora.strftime('%d/%m/%Y %H:%M')} · versión {VERSION}"], MUTED)
    rs.vacia()
    rs.fila(["Métrica", "Valor"], CABECERA)
    T = n + 1  # fila de totales en Stock
    tot_v = sum((p["cantidad"] or 1) * (p["valor_actual"] or 0) for p in stock)
    tot_c = sum((p["cantidad"] or 1) * p["precio_pagado"] for p in stock if p["precio_pagado"] is not None)
    tot_g = sum((p["cantidad"] or 1) * ((p["valor_actual"] or 0) - p["precio_pagado"])
                for p in stock if p["precio_pagado"] is not None)
    met = [
        ("Valor de la colección", F(f"Stock!M{T}", round(tot_v, 2)) if stock else 0, EURO),
        ("Invertido (piezas con precio)", F(f"Stock!L{T}", round(tot_c, 2)) if stock else 0, EURO),
        ("Ganancia", F(f"Stock!N{T}", round(tot_g, 2)) if stock else 0, EURO),
        ("% ganancia", F(f"Stock!O{T}", (tot_g / tot_c) if tot_c else "") if stock else "", PCT),
        ("Piezas", F(f"Stock!I{T}", sum(p["cantidad"] or 1 for p in stock)) if stock else 0, ENTERO),
        ("Modelos distintos", len(stock), ENTERO),
        ("Repetidos (piezas de más)", sum(max(0, (p["cantidad"] or 1) - 1) for p in stock), ENTERO),
        ("En venta", sum(1 for p in stock if p.get("en_venta")), ENTERO),
        ("Valor medio por pieza", (tot_v / max(1, sum(p["cantidad"] or 1 for p in stock))) if stock else 0, EURO),
        ("Piezas tasadas a mercado", sum(1 for p in stock if p.get("tasar") in (None, 1) and p.get("valor_mercado") is not None), ENTERO),
        ("En wishlist", len(wish), ENTERO),
        ("Modelos en el catálogo", n_cat, ENTERO),
        ("Última tasación", fecha(cfg.get("ultima_tasacion")) or "Nunca", None),
    ]
    for etq, rango in (("hoy", "7D"), ("en 1 mes", "1M"), ("en 3 meses", "3M"), ("en 1 año", "1A")):
        r = cartera({"rango": rango})["resumen"]
        if etq == "hoy":
            met.append(("Variación de mercado hoy", r["cambio_dia"], EURO))
            met.append(("Variación de mercado hoy (%)", r["cambio_dia_pct"] if r["cambio_dia_pct"] is not None else "", PCT))
        else:
            met.append((f"Variación de mercado {etq}", r["cambio_rango"], EURO))
            met.append((f"Variación de mercado {etq} (%)", r["cambio_rango_pct"] if r["cambio_rango_pct"] is not None else "", PCT))
    for etq, v, s in met:
        rs.fila([etq, v], estilos=[None, s])

    def desglose(titulo, clave):
        g = {}
        for p in stock:
            k = p.get(clave) or "(sin dato)"
            d = g.setdefault(k, {"m": 0, "n": 0, "v": 0.0, "c": 0.0, "gan": 0.0, "conp": 0})
            cant = p["cantidad"] or 1
            d["m"] += 1
            d["n"] += cant
            d["v"] += cant * (p["valor_actual"] or 0)
            if p["precio_pagado"] is not None:
                d["conp"] += 1
                d["c"] += cant * p["precio_pagado"]
                d["gan"] += cant * ((p["valor_actual"] or 0) - p["precio_pagado"])
        rs.vacia()
        rs.fila([titulo, "Modelos", "Piezas", "Valor", "Invertido", "Ganancia", "% ganancia", "% del valor"], CABECERA)
        for k, d in sorted(g.items(), key=lambda kv: -kv[1]["v"])[:25]:
            rs.fila([str(k), d["m"], d["n"], round(d["v"], 2), round(d["c"], 2) if d["conp"] else "",
                     round(d["gan"], 2) if d["conp"] else "",
                     (d["gan"] / d["c"]) if d["c"] else "", (d["v"] / tot_v) if tot_v else ""],
                    estilos=[None, ENTERO, ENTERO, EURO, EURO, EURO, PCT, PCT])

    desglose("Por marca", "marca")
    desglose("Por serie", "serie")
    desglose("Por año", "anio")
    rs.vacia()
    rs.fila(["Las 10 más valiosas", "Marca", "Año", "Cantidad", "Valor/ud", "Valor total"], CABECERA)
    for p in sorted(stock, key=lambda p: -(p["valor_actual"] or 0))[:10]:
        rs.fila([p["nombre"], p["marca"], p["anio"], p["cantidad"] or 1, p["valor_actual"] or 0,
                 (p["cantidad"] or 1) * (p["valor_actual"] or 0)], estilos=[None, None, ENTERO, ENTERO, EURO, EURO])
    rs.anchos = {1: 36, 2: 16, 3: 10, 4: 13, 5: 13, 6: 13, 7: 12, 8: 12}

    # ---------------- Wishlist
    wl = X.Hoja("Wishlist")
    wl.fila(["Modelo", "Marca", "Año", "Serie", "Color", "Etiquetas", "Valor estimado", "Toy #", "Añadido", "Notas"], CABECERA)
    for p in wish:
        wl.fila([p["nombre"], p["marca"], p["anio"], p["serie"], p["color"], p["etiquetas"], p["valor_estimado"],
                 p.get("cat_toy"), dt.date.fromtimestamp(p["creado"]) if p.get("creado") else None, p["notas"]],
                estilos=[None, None, ENTERO, None, None, None, EURO])
    wl.congelar, wl.filtro = 1, (1, 10, len(wish) + 1)
    wl.anchos = {1: 34, 2: 14, 3: 7, 4: 20, 5: 12, 6: 18, 7: 13, 8: 10, 9: 11, 10: 30}

    # ---------------- Histórico diario (total y por marca)
    hi = X.Hoja("Histórico")
    marcas = sorted({h["marca"] for h in hist})
    hi.fila(["Fecha", "Valor total", "Invertido", "Piezas"] + [f"Valor {m}" for m in marcas], CABECERA)
    por_fecha = {}
    for h in hist:
        por_fecha.setdefault(h["fecha"], {})[h["marca"]] = h
    for f_, d in por_fecha.items():
        hi.fila([fecha(f_), round(sum(x["v"] or 0 for x in d.values()), 2),
                 round(sum(x["c"] or 0 for x in d.values()), 2), sum(x["n"] or 0 for x in d.values())]
                + [round(d[m]["v"], 2) if m in d else "" for m in marcas],
                estilos=[None, EURO, EURO, ENTERO] + [EURO] * len(marcas))
    hi.congelar, hi.filtro = 1, (1, 4 + len(marcas), len(por_fecha) + 1)
    hi.anchos = {1: 12, 2: 13, 3: 13, 4: 8, **{5 + i: 14 for i in range(len(marcas))}}

    # ---------------- Tasaciones (últimos 90 días)
    ta = X.Hoja("Tasaciones")
    ta.fila(["Fecha", "Modelo", "Marca", "Mediana", "Mínimo", "Máximo", "Anuncios", "Por fuente", "Búsqueda"], CABECERA)
    for c in cots:
        try:
            fu = ", ".join(f"{k} {v}" for k, v in json.loads(c["fuentes"] or "{}").items())
        except ValueError:
            fu = c["fuentes"]
        ta.fila([fecha(c["fecha"]), c["nombre"], c["marca"], c["mediana"], c["minimo"], c["maximo"], c["muestras"],
                 fu, c["consulta"]], estilos=[None, None, None, EURO, EURO, EURO, ENTERO])
    ta.congelar, ta.filtro = 1, (1, 9, len(cots) + 1)
    ta.anchos = {1: 11, 2: 34, 3: 14, 4: 11, 5: 11, 6: 11, 7: 9, 8: 40, 9: 40}

    # ---------------- Parámetros (sin claves)
    pa = X.Hoja("Parámetros")
    pa.fila(["Parámetro", "Valor", "Qué es"], CABECERA)
    fu_cat = "; ".join(f"{f['marca']} {f['desde']}-{f['hasta']}" for f in cfg.get("fuentes", []))
    for k, v, d in [
        ("Versión", VERSION, "Versión del servidor Garaje64"),
        ("Exportado", ahora.strftime("%d/%m/%Y %H:%M"), "Fecha y hora de este informe"),
        ("Moneda", mon, "Símbolo usado en los importes"),
        ("Tasación automática", bool(cfg.get("tasacion_auto", True)), "Tasa la colección cada día"),
        ("Hora de tasación", cfg.get("hora_tasacion", "04:30"), "Hora diaria a la que se tasa"),
        ("Fuentes de precio", ", ".join(cfg.get("fuentes_precio") or []), "Dónde se buscan precios"),
        ("Peso de una venta cerrada", cfg.get("peso_vendidos", 2), "Cuántos anuncios vale una venta real en la mediana"),
        ("Suavizado", cfg.get("suavizado", 0.5), "0 = precio del día tal cual; 0,8 = muy estable"),
        ("Pausa entre búsquedas (s)", cfg.get("pausa_tasacion", 4), "Para no saturar las webs"),
        ("Filtro eBay", "Solo vendedores de la UE", "Anuncios por nombre, por imagen y ventas cerradas"),
        ("Gemini configurado", bool(cfg.get("gemini_api_key")), "API key para el escáner (no se exporta)"),
        ("Modelo de Gemini", cfg.get("gemini_modelo"), "Modelo usado por el escáner"),
        ("eBay App ID configurado", bool(cfg.get("ebay_app_id")), "Para los anuncios de eBay (no se exporta)"),
        ("eBay Cert ID configurado", bool(cfg.get("ebay_cert_id")), "Para los anuncios de eBay (no se exporta)"),
        ("Catálogo", fu_cat if cfg.get("catalogo_wikis") else "Solo modelos propios",
         "Los modelos que subes tú (las wikis están desactivadas)" if not cfg.get("catalogo_wikis") else "Wikis y años que se importan"),
        ("Modelos en el catálogo", n_cat, "Modelos disponibles para buscar"),
        ("Última tasación", cfg.get("ultima_tasacion") or "Nunca", "Último día que se tasó toda la colección"),
        ("Puerto", cfg.get("puerto", 8796), "Puerto del panel web"),
    ]:
        pa.fila([k, v, d], estilos=[NEGRITA, None, MUTED])
    pa.anchos = {1: 28, 2: 40, 3: 52}

    return {"resumen": rs, "stock": st, "wishlist": wl, "historico": hi, "tasaciones": ta, "parametros": pa}, mon


def informe_excel():
    import exportar_excel as X
    h, mon = informe_hojas()
    return X.construir(list(h.values()), mon)


TABLAS_CSV = ("stock", "wishlist", "historico", "tasaciones")


def informe_csv(tabla):
    """CSV pensado para abrirse bien en Excel en español: ';', coma decimal, fechas dd/mm/aaaa y BOM UTF-8."""
    import csv
    import datetime as dt
    import io
    from exportar_excel import F, PCT, PCT_N
    if tabla not in TABLAS_CSV:
        raise ValueError("Tabla no válida")
    hojas, _ = informe_hojas()
    h = hojas[tabla]
    salto = getattr(h, "fila_total", None)

    def fmt(v, estilo):
        if isinstance(v, F):
            v = v.valor
        if estilo in (PCT, PCT_N) and isinstance(v, (int, float)) and not isinstance(v, bool):
            v = round(v * 100, 2)  # en CSV los % van en tanto por ciento
        if v is None:
            return ""
        if isinstance(v, bool):
            return "Sí" if v else "No"
        if isinstance(v, (dt.date, dt.datetime)):
            return v.strftime("%d/%m/%Y")
        if isinstance(v, int):
            return str(v)
        if isinstance(v, float):
            return ("%.6f" % v).rstrip("0").rstrip(".").replace(".", ",")
        return str(v)

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    for i, fila in enumerate(h.filas, 1):
        if i == salto:
            continue
        w.writerow([fmt(v, s) for v, s in fila])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


# ------------------------------------------------------------------ http
class H(BaseHTTPRequestHandler):
    server_version = "Garaje64/" + VERSION

    def log_message(self, fmt, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _file(self, path, ctype=None, cache=False):
        if not os.path.isfile(path):
            return self._json({"error": "no encontrado"}, 404)
        if not ctype:
            ext = path.rsplit(".", 1)[-1].lower()
            ctype = {"html": "text/html; charset=utf-8", "js": "text/javascript", "css": "text/css",
                     "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                     "webp": "image/webp", "svg": "image/svg+xml", "json": "application/json"
                     }.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            b = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 15 * 1024 * 1024:
            raise ValueError("Petición demasiado grande")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode() or "{}")

    def _route(self, metodo):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path.rstrip("/") or "/"
        try:
            r = self._dispatch(metodo, p, qs)
            if metodo != "GET" and (p.startswith("/api/piezas") or p == "/api/lote/anadir"):
                foto_diaria()  # el gráfico de hoy refleja altas, bajas y cambios
            return r
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            return self._json({"error": "Error interno: " + repr(e)}, 500)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    def _dispatch(self, m, p, qs):
        # ---- estáticos
        if m == "GET" and p in ("/", "/index.html"):
            return self._file(os.path.join(STATIC, "index.html"))
        if m == "GET" and p.startswith("/panel/"):
            f = os.path.normpath(os.path.join(STATIC, p[len("/panel/"):]))
            if f.startswith(STATIC):
                return self._file(f, cache=True)
        if m == "GET" and p.startswith("/fotos/"):
            nombre = p[len("/fotos/"):]
            if re.fullmatch(r"[0-9a-f]{32}\.\w+", nombre):
                return self._file(os.path.join(PHOTOS, nombre), cache=True)
            return self._json({"error": "no encontrado"}, 404)

        # ---- api
        if p == "/api/estado" and m == "GET":
            cfg = load_config()
            return self._json({"version": VERSION, "gemini": bool(cfg.get("gemini_api_key")),
                               "moneda": cfg.get("moneda", "€")})

        if p == "/api/piezas":
            if m == "GET":
                return self._json(listar_piezas(qs))
            if m == "POST":
                d = self._body()
                previas = []
                if d.get("lote_id"):  # viene del escáner por lotes: su foto ya está guardada
                    with db() as con:
                        lr = con.execute("SELECT foto FROM lote WHERE id=?", (int(d["lote_id"]),)).fetchone()
                    previas = [lr["foto"]] if lr and lr["foto"] else []
                r = crear_pieza(d, previas)
                if d.get("lote_id"):
                    with _db_lock, db() as con:
                        con.execute("DELETE FROM lote WHERE id=?", (int(d["lote_id"]),))
                if r.get("id") and not r.get("sumado") and r.get("_tasable") and not TASA["activo"]:
                    threading.Thread(target=tasar_todo, args=(r["id"],), daemon=True).start()
                    r["tasando"] = True
                r.pop("_tasable", None)
                return self._json(r)

        mt = re.fullmatch(r"/api/piezas/(\d+)", p)
        if mt:
            pid = int(mt.group(1))
            with db() as con:
                actual = con.execute(SQL_PIEZA + " WHERE p.id=?", (pid,)).fetchone()
            if not actual:
                return self._json({"error": "no existe"}, 404)
            if m == "GET":
                return self._json(dict(actual))
            if m == "PUT":
                d = self._body()
                datos = limpiar_pieza(d, parcial=True)
                previas = [n for n in [actual["foto"]] + fotos_extra(dict(actual)) if n]
                a_borrar = []
                if isinstance(d.get("fotos"), list):
                    foto, extras, a_borrar = procesar_fotos(d["fotos"], previas)
                    datos["foto"], datos["fotos_extra"] = foto, json.dumps(extras)
                elif "foto_data" in d:  # compatibilidad: una sola foto
                    a_borrar = [actual["foto"]] if actual["foto"] else []
                    datos["foto"] = guardar_foto(d["foto_data"]) if d["foto_data"] else None
                datos["actualizado"] = time.time()
                with _db_lock, db() as con:
                    con.execute(f"UPDATE piezas SET {', '.join(k + '=?' for k in datos)} WHERE id=?",
                                list(datos.values()) + [pid])
                    # el modelo del catálogo sigue a la foto principal de la pieza
                    if "foto" in datos and actual["catalogo_id"]:
                        c = con.execute("SELECT imagen FROM catalogo WHERE id=?", (actual["catalogo_id"],)).fetchone()
                        if c and (not c["imagen"] or c["imagen"] in ["/fotos/" + n for n in previas]):
                            con.execute("UPDATE catalogo SET imagen=? WHERE id=?",
                                        ("/fotos/" + datos["foto"] if datos["foto"] else "", actual["catalogo_id"]))
                for n in a_borrar:
                    borrar_foto(n)
                return self._json({"ok": True})
            if m == "DELETE":
                with _db_lock, db() as con:
                    con.execute("DELETE FROM piezas WHERE id=?", (pid,))
                    for n in [actual["foto"]] + fotos_extra(dict(actual)):
                        if n:  # el modelo del catálogo no debe quedarse con una foto borrada
                            con.execute("UPDATE catalogo SET imagen='' WHERE imagen=?", ("/fotos/" + n,))
                for n in [actual["foto"]] + fotos_extra(dict(actual)):
                    if n:
                        borrar_foto(n)
                return self._json({"ok": True})

        if p == "/api/piezas/facetas" and m == "GET":
            return self._json(facetas_piezas(qs.get("estado", "garaje")))

        if p == "/api/catalogo":
            if m == "GET":
                return self._json(buscar_catalogo(qs))
            if m == "POST":
                d = self._body()
                if not d.get("nombre") or not d.get("marca"):
                    raise ValueError("Marca y nombre son obligatorios")
                d["fuente"] = "manual"
                d["anio"] = int(d["anio"]) if d.get("anio") else None
                guardar_catalogo([d])
                with db() as con:
                    r = con.execute("SELECT id FROM catalogo WHERE marca=? AND nombre=? ORDER BY id DESC",
                                    (d["marca"], d["nombre"])).fetchone()
                return self._json({"id": r["id"] if r else None})
        if p == "/api/catalogo/importados" and m == "DELETE":
            with _db_lock, db() as con:
                # tus piezas enlazadas a modelos importados pasan a modelos propios
                enlazadas = [r[0] for r in con.execute("SELECT id FROM piezas WHERE catalogo_id IN "
                                                       "(SELECT id FROM catalogo WHERE fuente<>'manual')")]
                n = con.execute("DELETE FROM catalogo WHERE fuente<>'manual'").rowcount
                for pid_ in enlazadas:
                    pz = dict(con.execute("SELECT * FROM piezas WHERE id=?", (pid_,)).fetchone())
                    con.execute("UPDATE piezas SET catalogo_id=? WHERE id=?",
                                (modelo_propio(con, pz, pz.get("foto")), pid_))
            return self._json({"borrados": n})

        if p == "/api/catalogo/facetas" and m == "GET":
            return self._json(facetas_catalogo(qs))

        if p == "/api/importar":
            if m == "POST":
                if not load_config().get("catalogo_wikis"):
                    raise ValueError("La importación de las wikis está desactivada (catalogo_wikis en config.json)")
                if IMPORT["activo"]:
                    raise ValueError("Ya hay una importación en marcha")
                d = self._body()
                anio = int(d["anio"]) if d.get("anio") else None
                threading.Thread(target=importar, args=(d.get("marca"), anio), daemon=True).start()
                return self._json({"ok": True})
            return self._json(IMPORT)

        if p == "/api/escanear" and m == "POST":
            d = self._body()
            mm = re.match(r"data:(image/[\w+]+);base64,(.*)$", d.get("foto_data", ""), re.S)
            if not mm:
                raise ValueError("Imagen no válida")
            extra = []
            for fd in (d.get("fotos_extra") or [])[:3]:  # «probar con todas las fotos»
                m2 = re.match(r"data:(image/[\w+]+);base64,(.*)$", fd or "", re.S)
                if m2:
                    extra.append((m2.group(1), m2.group(2)))
            ident = gemini_identificar(mm.group(2), mm.group(1), extra=extra,
                                       pista=str(d.get("pista") or "").strip())
            if ident.get("formato") not in ("blister", "caja"):
                ident["formato"] = "blister"
            cands = candidatos_catalogo(ident.get("nombre"), ident.get("marca"), ident.get("anio"))
            if len(cands) < 3:  # probar sin marca por si la IA la nombra distinto
                extra = candidatos_catalogo(ident.get("nombre"), None, ident.get("anio"))
                vistos = {c["id"] for c in cands}
                cands += [c for c in extra if c["id"] not in vistos]
            for alt in (ident.get("alternativas") or [])[:2]:
                vistos = {c["id"] for c in cands}
                cands += [c for c in candidatos_catalogo(alt, ident.get("marca"), None, 3) if c["id"] not in vistos]
            return self._json({"identificado": ident, "candidatos": cands[:10]})

        if p == "/api/lote":
            if m == "GET":
                return self._json(lote_listar())
            if m == "POST":
                return self._json({"anadidas": lote_anadir(self._body().get("fotos"))})
            if m == "DELETE":
                d = self._body()
                return self._json({"borradas": lote_borrar([int(i) for i in d.get("ids") or []],
                                                            terminados=bool(d.get("terminados")))})
        if p == "/api/lote/reintentar" and m == "POST":
            lote_reintentar([int(i) for i in self._body().get("ids") or []])
            return self._json({"ok": True})
        if p == "/api/lote/anadir" and m == "POST":
            d = self._body()
            return self._json(lote_anadir_todos([int(i) for i in d.get("ids") or []] or None,
                                                "wishlist" if d.get("estado") == "wishlist" else "garaje"))

        if p == "/api/cartera" and m == "GET":
            return self._json(cartera(qs))

        mh = re.fullmatch(r"/api/piezas/(\d+)/historial", p)
        if mh and m == "GET":
            return self._json(historial_pieza(int(mh.group(1))))

        if p == "/api/tasar":
            if m == "POST":
                if TASA["activo"]:
                    raise ValueError("Ya hay una tasación en marcha")
                d = self._body()
                solo = int(d["pieza_id"]) if d.get("pieza_id") else None
                threading.Thread(target=tasar_todo, args=(solo,), daemon=True).start()
                return self._json({"ok": True})
            return self._json(TASA)

        mt = re.fullmatch(r"/api/piezas/(\d+)/tasar", p)
        if mt and m == "POST":
            return self._json(tasar_una(int(mt.group(1))))

        if p == "/api/tasar/probar" and m == "POST":
            d = self._body()
            if d.get("pieza_id"):  # pieza ya guardada: usa también su foto para eBay por imagen
                with db() as con:
                    r = con.execute(SQL_PIEZA + " WHERE p.id=?", (int(d["pieza_id"]),)).fetchone()
                if r:
                    d = {**dict(r), **{k: v for k, v in d.items() if v not in (None, "")}}
            if not d.get("nombre") and not d.get("busqueda"):
                raise ValueError("Pon el nombre o una búsqueda")
            return self._json(tasar_pieza(d, load_config()))

        if p == "/api/stats" and m == "GET":
            return self._json(stats())

        if p == "/api/ajustes":
            cfg = load_config()
            if m == "GET":
                k = cfg.get("gemini_api_key", "")
                ec = cfg.get("ebay_cert_id", "")
                return self._json({"gemini_api_key": ("••••" + k[-4:]) if k else "",
                                   "ebay_cert_id": ("••••" + ec[-4:]) if ec else "",
                                   "ebay_app_id": cfg.get("ebay_app_id", ""),
                                   "tasacion_auto": cfg.get("tasacion_auto", True),
                                   "hora_tasacion": cfg.get("hora_tasacion", "04:30"),
                                   "fuentes_precio": cfg.get("fuentes_precio", []),
                                   "suavizado": cfg.get("suavizado", 0.5),
                                   "catalogo_wikis": bool(cfg.get("catalogo_wikis")),
                                   "importados": db().execute("SELECT COUNT(*) FROM catalogo WHERE fuente<>'manual'").fetchone()[0],
                                   "gemini_modelo": cfg.get("gemini_modelo"),
                                   "gemini_respaldo": cfg.get("gemini_respaldo", ""),
                                   "moneda": cfg.get("moneda"), "fuentes": cfg.get("fuentes"),
                                   "version": VERSION})
            if m == "POST":
                d = self._body()
                if d.get("gemini_api_key") and not d["gemini_api_key"].startswith("••••"):
                    cfg["gemini_api_key"] = d["gemini_api_key"].strip()
                for k in ("gemini_modelo", "moneda", "hora_tasacion"):
                    if d.get(k):
                        cfg[k] = d[k].strip()
                if "gemini_respaldo" in d:
                    cfg["gemini_respaldo"] = (d["gemini_respaldo"] or "").strip()
                if d.get("ebay_cert_id") and not d["ebay_cert_id"].startswith("••••"):
                    cfg["ebay_cert_id"] = d["ebay_cert_id"].strip()
                if "ebay_app_id" in d:
                    cfg["ebay_app_id"] = (d["ebay_app_id"] or "").strip()
                if "tasacion_auto" in d:
                    cfg["tasacion_auto"] = bool(d["tasacion_auto"])
                if isinstance(d.get("fuentes_precio"), list):
                    cfg["fuentes_precio"] = [f for f in d["fuentes_precio"] if f in FUENTES_PRECIO]
                if d.get("suavizado") not in (None, ""):
                    cfg["suavizado"] = min(0.95, max(0.0, float(str(d["suavizado"]).replace(",", "."))))
                if isinstance(d.get("fuentes"), list):
                    cfg["fuentes"] = d["fuentes"]
                save_config(cfg)
                return self._json({"ok": True})

        if p == "/api/exportar.xlsx" and m == "GET":
            b = informe_excel()
            nombre = f"garaje64-{time.strftime('%Y-%m-%d')}.xlsx"
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f"attachment; filename={nombre}")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
            return

        if p == "/api/exportar.csv" and m == "GET":
            tabla = qs.get("tabla", "stock")
            b = informe_csv(tabla)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition",
                             f"attachment; filename=garaje64-{tabla}-{time.strftime('%Y-%m-%d')}.csv")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)
            return

        if p == "/api/exportar" and m == "GET":
            with db() as con:
                data = {"piezas": rows(con.execute("SELECT * FROM piezas")),
                        "catalogo_manual": rows(con.execute("SELECT * FROM catalogo WHERE fuente='manual'"))}
            b = json.dumps(data, ensure_ascii=False, indent=1).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Disposition", f"attachment; filename=garaje64-copia-{time.strftime('%Y-%m-%d')}.json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return

        return self._json({"error": "ruta no encontrada"}, 404)


def main():
    cfg = load_config()
    init_db()
    puerto = int(os.environ.get("GARAJE64_PUERTO") or cfg.get("puerto", 8796))
    threading.Thread(target=planificador, daemon=True).start()
    threading.Thread(target=latidos, daemon=True).start()
    threading.Thread(target=lote_trabajador, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", puerto), H)
    print(f"Garaje64 v{VERSION} escuchando en http://0.0.0.0:{puerto}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
