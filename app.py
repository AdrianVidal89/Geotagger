import os
import math
import subprocess
import re
import io
import time
import json
import ctypes
import base64
import hashlib
import html
import uuid
import tempfile
import shutil
import sqlite3
import threading
import zipfile
import smtplib
from contextlib import contextmanager
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from flask import Flask, jsonify, request, render_template, send_file
from PIL import Image, ImageOps, ImageChops, ImageFilter
import piexif
import requests
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

app = Flask(__name__)
# Las claves en el orden en que se escriben: ordenarlas no aporta nada y, en
# un listado de 60.000 fotos, es trabajo en cada respuesta
app.json.sort_keys = False

# Raiz del NAS visible DENTRO del contenedor: todo lo que la app puede
# recorrer cuelga de aqui. Se puede fijar con la variable de entorno NAS_ROOT;
# si no, se usa el primer punto de montaje que exista.
# IMPORTANTE: para poder navegar por mas carpetas del NAS hay que montarlas en
# el contenedor (p. ej. -v /share:/nas) y apuntar NAS_ROOT a ese montaje.
def _detect_nas_root():
    env = os.environ.get("NAS_ROOT", "").strip()
    if env:
        return env
    for candidate in ("/nas", "/share", "/photos"):
        if os.path.isdir(candidate):
            return candidate
    return "/photos"

NAS_ROOT = _detect_nas_root()
# Carpeta de trabajo inicial (relativa a NAS_ROOT) mientras no se elija otra
DEFAULT_WORK_ROOT = os.environ.get("WORK_ROOT", "").strip().strip("/")

SETTINGS_DIR = "/app/data"
SETTINGS_FILE = SETTINGS_DIR + "/settings.json"
THUMB_CACHE_DIR = SETTINGS_DIR + "/thumb_cache"
# Los archivos grandes que la app arma al vuelo (el ZIP de una descarga) se
# montan AQUI, no en memoria: un ZIP de veinte fotos son cientos de MB que el
# contenedor tendria retenidos hasta que el navegador termine de bajarlo.
TMP_DIR = SETTINGS_DIR + "/tmp"
os.makedirs(SETTINGS_DIR, exist_ok=True)
os.makedirs(THUMB_CACHE_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)

JPG_EXTS = {".jpg", ".jpeg", ".tiff", ".tif"}
PNG_EXTS = {".png"}
RAW_EXTS = {".cr3", ".jpr", ".cr2", ".nef", ".arw", ".raf", ".dng"}
WEBP_EXTS = {".webp"}
HEIC_EXTS = {".heic", ".heif"}

# pillow-heif registra un DECODIFICADOR HEIC/HEIF en Pillow (fotos de
# iPhone/iPad). Solo afecta a la LECTURA para miniaturas y previews; la
# escritura de GPS sigue siendo exclusiva de ExifTool, que soporta HEIC.
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_SUPPORT = True
except Exception:
    HEIF_SUPPORT = False

# Conjunto de todo lo que la app muestra y sabe geoetiquetar. PNG incluido:
# ExifTool escribe GPS en PNG (chunk eXIf) y Pillow genera su miniatura.
# WebP tambien: ExifTool escribe EXIF/GPS en WebP extendido. HEIC solo se
# muestra si pillow-heif esta instalado (sin el no habria miniatura/preview).
SUPPORTED_EXTS = JPG_EXTS | PNG_EXTS | RAW_EXTS | WEBP_EXTS
if HEIF_SUPPORT:
    SUPPORTED_EXTS = SUPPORTED_EXTS | HEIC_EXTS
# Extensiones permitidas al SUBIR fotos. Incluye las que ya soporta la app
# mas los formatos habituales de la galeria de iPhone/iPad (HEIC/HEIF).
UPLOAD_EXTS = SUPPORTED_EXTS | HEIC_EXTS | WEBP_EXTS

# Hosts (host:puerto) extra desde los que se aceptan peticiones que cambian
# algo, separados por comas. Solo hace falta con un proxy inverso raro.
ALLOWED_ORIGINS = {h.strip().split("://", 1)[-1].rstrip("/")
                   for h in os.environ.get("ALLOWED_ORIGINS", "").split(",") if h.strip()}

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = os.environ.get("SMTP_USER", "ecostruxureatlas@gmail.com")
SMTP_PASS = os.environ.get("SMTP_PASS", "")

# =============================================================================
# PRINCIPIO FUNDAMENTAL DE ESTA APP:
# NUNCA se recomprimen ni se re-codifican las imagenes originales.
# Toda escritura de metadatos (GPS, etc.) se hace EXCLUSIVAMENTE con ExifTool,
# que reescribe solo los segmentos de metadatos y copia los datos de pixel
# byte a byte, sin tocar la calidad de la imagen.
# Pillow se usa UNICAMENTE para LEER y generar miniaturas en memoria (buffers),
# NUNCA para guardar/sobrescribir archivos originales.
# El renombrado es solo una operacion de sistema de archivos (rename), que no
# altera el contenido del archivo en absoluto.
# =============================================================================

def _safe_join(rel, base):
    """Safely resolve a user-supplied relative path under base.
    Returns None if the resolved path escapes the base directory."""
    base_p = Path(base).resolve()
    try:
        target = (base_p / (rel or "")).resolve()
    except Exception:
        return None
    if not str(target).startswith(str(base_p) + os.sep) and str(target) != str(base_p):
        return None
    return target

def _work_root():
    """Carpeta de trabajo actual (absoluta). Es la raiz que ve la galeria.
    Si la guardada ya no existe (montaje caido, carpeta borrada) se vuelve a
    la raiz del NAS para no dejar la app sin nada que mostrar."""
    rel = _load_settings().get("work_root", DEFAULT_WORK_ROOT)
    target = _safe_join(rel, NAS_ROOT)
    if target is None or not target.is_dir():
        return Path(NAS_ROOT).resolve()
    return target

def _work_root_rel():
    """Carpeta de trabajo relativa a la raiz del NAS ("" = la propia raiz)."""
    root = _work_root()
    base = Path(NAS_ROOT).resolve()
    return "" if root == base else str(root.relative_to(base))

def _work_root_info():
    rel = _work_root_rel()
    return {
        "path": rel,
        "name": rel.split("/")[-1] if rel else (Path(NAS_ROOT).name or "NAS"),
        "abs": str(_work_root()),
        "nas_root": NAS_ROOT,
        "nas_name": Path(NAS_ROOT).name or "NAS",
    }

def _favorites():
    """Accesos directos a carpetas, guardados como rutas relativas a la raiz del
    NAS para que sigan valiendo aunque se cambie la carpeta de trabajo."""
    favs = _load_settings().get("favorites", [])
    out = []
    for f in favs if isinstance(favs, list) else []:
        if not isinstance(f, dict):
            continue
        path = str(f.get("path", "")).strip().strip("/")
        name = str(f.get("name", "")).strip() or (path.split("/")[-1] if path else "NAS")
        fav = {"path": path, "name": name}
        if f.get("recursive"):
            fav["recursive"] = True
        out.append(fav)
    return out

def _resolve_path(rel, base=None):
    """Resuelve una ruta relativa DENTRO de la carpeta de trabajo actual
    (o de la base indicada). Devuelve None si se sale de ella."""
    return _safe_join(rel, base if base is not None else _work_root())

# Los ajustes se leen en casi todas las peticiones (cada miniatura resuelve su
# ruta), asi que se cachean y solo se releen cuando cambia el fichero.
_settings_cache = {"mtime": None, "data": None}

def _load_settings():
    defaults = {"recipient_email": "", "work_root": DEFAULT_WORK_ROOT}
    try:
        mtime = os.path.getmtime(SETTINGS_FILE)
    except OSError:
        return dict(defaults)
    if _settings_cache["mtime"] != mtime:
        try:
            with open(SETTINGS_FILE, "r") as f:
                _settings_cache["data"] = json.load(f)
            _settings_cache["mtime"] = mtime
        except Exception:
            return dict(defaults)
    data = dict(defaults)
    data.update(_settings_cache["data"] or {})
    return data

_settings_lock = threading.Lock()

def _save_settings(data):
    """Guarda mezclando con lo que ya habia: asi guardar el email no borra la
    carpeta de trabajo (y al reves).
    Se escribe a un temporal y se cambia de golpe (os.replace es atomico): si
    dos peticiones guardan a la vez o el contenedor se cae a mitad, antes podia
    quedar un JSON cortado, y al no poder leerlo la app volvia EN SILENCIO a los
    valores por defecto (sin carpeta de trabajo, sin favoritos, sin email)."""
    with _settings_lock:
        current = _load_settings()
        current.update(data if isinstance(data, dict) else {})
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(current, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, SETTINGS_FILE)
        _settings_cache["mtime"] = None

def _send_report(subject, body_html):
    settings = _load_settings()
    recipient = settings.get("recipient_email", "").strip()
    if not recipient or not SMTP_PASS:
        return
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = recipient
        msg.attach(MIMEText(body_html, "html"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_USER, recipient, msg.as_string())
    except Exception as e:
        print("Email error:", str(e))

def sanitize_path(path):
    """Quita del nombre los caracteres que dan guerra (: * ? ...). Si hay que
    renombrar, el indice y la cache de miniaturas siguen a la foto: antes la
    fila del indice se quedaba con la ruta vieja. Y si ya existe un archivo con
    el nombre limpio se usa otro libre: rename() lo habria sobrescrito."""
    p = Path(path)
    clean_name = re.sub(r'[:\*\?"<>\|]', '-', p.name)
    if clean_name != p.name:
        new_path = _unique_target(p.parent, clean_name)
        m0 = _mtime(p)
        p.rename(new_path)
        _cache_carry(p, m0, new_path)
        _index_move(p, new_path)
        return new_path
    return p

def _trigger_reindex(path):
    _listado_dirty(path)
    p = Path(path)
    tmp = p.parent / ("." + p.name + ".reindex_tmp")
    try:
        p.rename(tmp)
        tmp.rename(p)
    except Exception:
        if tmp.exists():
            try:
                tmp.rename(p)
            except Exception:
                pass

def _write_gps_exiftool(path, lat, lon, alt=None):
    """
    Escribe coordenadas GPS usando ExifTool con -overwrite_original.
    ExifTool reescribe SOLO los metadatos, copiando los datos de imagen
    byte a byte. NO recomprime ni reduce la calidad.
    """
    path = sanitize_path(path)
    lat_ref = "N" if lat >= 0 else "S"
    lon_ref = "E" if lon >= 0 else "W"
    cmd = [
        "exiftool",
        "-GPSLatitude=" + str(abs(lat)),
        "-GPSLatitudeRef=" + lat_ref,
        "-GPSLongitude=" + str(abs(lon)),
        "-GPSLongitudeRef=" + lon_ref,
        "-overwrite_original",
    ]
    if alt is not None:
        cmd.append("-GPSAltitude=" + str(abs(alt)))
        cmd.append("-GPSAltitudeRef=" + ("0" if alt >= 0 else "1"))
    cmd.append(str(path))
    m0 = _mtime(path)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise Exception(result.stderr.strip())
    _trigger_reindex(path)
    # Solo metadatos: las miniaturas siguen valiendo (ver _cache_carry)
    _cache_carry(path, m0, path)
    _index_set_gps(path, lat, lon)

def _cache_key(abs_path):
    return hashlib.md5(str(abs_path).encode()).hexdigest()

def _cache_dir_for(key):
    """Las miniaturas van repartidas en 256 subcarpetas por las dos primeras
    letras del hash: con miles de fotos, buscar en una sola carpeta obligaba a
    recorrerla entera en cada operacion."""
    return Path(THUMB_CACHE_DIR) / key[:2]

EXIFTOOL_CHUNK = 200      # fotos por llamada, para no pasarse de linea de comandos

def _chunks(items, n):
    for i in range(0, len(items), n):
        yield items[i:i + n]

def _after_write(path, old_mtime=None):
    """Lo que toca hacer tras escribir METADATOS de una foto (GPS, fecha):
    reindexar en el NAS y llevar sus miniaturas a la clave nueva (la fecha del
    archivo cambia, el aspecto no). Sin la fecha de antes, se tiran."""
    _trigger_reindex(path)
    _cache_carry(path, old_mtime, path)

def _exiftool_updated(stdout):
    """Cuantos archivos dice ExifTool haber actualizado. Ojo con el limite de
    palabra: "20 image files updated" contiene "0 image files updated"."""
    m = re.search(r"(?:^|\D)(\d+) image files? updated", stdout or "")
    return int(m.group(1)) if m else 0

def _exiftool_updated_none(stdout):
    return _exiftool_updated(stdout) == 0

# Una fecha de metadatos tiene que parecer una fecha. Algunos campos EXIF
# guardan el texto con un prefijo de codificacion ("ASCII\0\0\0..."), y un
# archivo con los metadatos danados puede devolver cualquier cosa donde deberia
# ir la fecha. Antes que ensenar un disparate -o guardarlo en el indice- es
# mejor no saberla y leer el archivo.
DATE_SHAPE = re.compile(r"^\d{4}[:-]\d{2}[:-]\d{2}[ T]\d{2}:\d{2}:\d{2}")

def _clean_date(raw):
    """Devuelve la fecha si tiene forma de fecha; si no, cadena vacia.
    Se queda SOLO con los 19 caracteres de la fecha: hay campos que anaden la
    zona horaria ("2026:09:17 19:57:00+02:00") o las decimas, y eso no cabe ni
    en el indice ni en un nombre de archivo. La 'T' que usan XMP e IPTC como
    separador se cambia por un espacio para que todo hable el mismo idioma."""
    if not raw:
        return ""
    m = DATE_SHAPE.match(str(raw).strip())
    if not m:
        return ""
    txt = m.group(0).replace("T", " ")
    if txt.startswith("0000"):
        return ""
    return txt

def _ui_date(raw):
    """De "2005:06:15 10:00:00" (ExifTool) a "2005-06-15 10:00:00"."""
    txt = _clean_date(raw)
    if not txt:
        return ""
    # _clean_date garantiza la forma AAAA?MM?DD..., asi que basta con cortar
    # (sin expresion regular: se llama una vez por foto en cada listado)
    return txt[:4] + "-" + txt[5:7] + "-" + txt[8:]

# =============================================================================
# DE DONDE SALE LA FECHA DE UNA FOTO
# No todas las fotos guardan la fecha en EXIF:DateTimeOriginal, ni mucho menos.
# Un JPEG exportado por un editor (Affinity Photo, Photoshop, Lightroom) suele
# llevarla SOLO en XMP; un escaneo catalogado, en IPTC; y una foto reguardada a
# veces solo conserva el DateTime de IFD0, que ExifTool llama ModifyDate.
# Mirar un unico campo hacia que la app dijera "sin fecha EXIF" de fotos que SI
# tienen fecha -la misma que ensena Fotos de Apple- y ademas las dejaba fuera
# del orden por fecha, de los filtros y del renombrado.
# El orden de la lista es el orden de preferencia: primero la fecha de TOMA,
# luego las de creacion, y la de ultima modificacion al final, que es la menos
# fiable (la cambia cualquier programa al reguardar).
# =============================================================================
PHOTO_DATE_TAGS = (
    ("EXIF:DateTimeOriginal",     "EXIF DateTimeOriginal"),
    ("EXIF:CreateDate",           "EXIF CreateDate"),
    ("XMP:DateTimeOriginal",      "XMP DateTimeOriginal"),
    ("XMP:DateCreated",           "XMP DateCreated"),
    ("XMP:CreateDate",            "XMP CreateDate"),
    ("Composite:DateTimeCreated", "IPTC DateCreated"),
    ("QuickTime:CreateDate",      "QuickTime CreateDate"),
    ("PNG:CreationTime",          "PNG CreationTime"),
    ("EXIF:ModifyDate",           "EXIF ModifyDate"),
    ("XMP:ModifyDate",            "XMP ModifyDate"),
)
# Hay que pedir los campos CON su grupo y sacar la respuesta con -G0: sin eso,
# "DateCreated" a secas puede venir de XMP o de IPTC y ExifTool se queda solo
# con uno de los dos sin decir cual.
PHOTO_DATE_ARGS = ["-G0"] + ["-" + tag for tag, _ in PHOTO_DATE_TAGS]

# Campos de fecha de fuera de EXIF que hay que mantener al dia cuando se cambia
# la fecha de una foto que YA los trae; si no, cada programa ensenaria una fecha
# distinta de la misma foto. Nunca se crean: solo se actualizan si ya estaban.
XMP_DATE_TAGS = ("XMP:DateTimeOriginal", "XMP:DateCreated", "XMP:CreateDate",
                 "XMP:ModifyDate")
# IPTC parte la fecha en dos campos (uno con el dia y otro con la hora), asi que
# un desplazamiento que cruce la medianoche descuadraria uno de los dos: al
# DESPLAZAR se dejan en paz y solo se tocan al poner una fecha concreta.
IPTC_DATE_TAGS = ("IPTC:DateCreated", "IPTC:TimeCreated")
SIDE_DATE_TAGS = XMP_DATE_TAGS + IPTC_DATE_TAGS

def _tag_value(row, name):
    """El valor de un campo en una respuesta pedida con -G0, mire donde mire el
    grupo: ExifTool devuelve "EXIF:ThumbnailImage", no "ThumbnailImage"."""
    if name in row:
        return row[name]
    sufijo = ":" + name
    for key, val in row.items():
        if key.endswith(sufijo):
            return val
    return None

def _gps_value(row, name):
    """La coordenada de una respuesta con -G0. Composite primero: es la unica
    que trae el signo (sur y oeste son negativos); EXIF la guarda sin signo y el
    hemisferio aparte, en GPSLatitudeRef."""
    for grupo in ("Composite:", "XMP:", "EXIF:"):
        val = row.get(grupo + name)
        if val is not None:
            return val
    return _tag_value(row, name)

# =============================================================================
# LAS ESTRELLAS (clasificacion de 1 a 5)
# Se guardan en XMP:Rating, que es el campo ESTANDAR (0-5) que leen y escriben
# Lightroom, Bridge, digiKam o el Explorador de Windows. Asi la clasificacion
# viaja DENTRO de la foto: sigue ahi si el archivo se copia a otro disco, se
# renombra o se borra el indice de esta aplicacion.
# =============================================================================

RATING_MAX = 5
RATING_ARGS = ["-XMP:Rating", "-EXIF:Rating"]

def _clamp_rating(value):
    """Un numero de 0 a 5, o None si no hay nada que entender. El -1 de XMP
    ("rechazada") se queda en 0: aqui solo hay estrellas o ninguna."""
    if value is None or value == "":
        return None
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(0, min(RATING_MAX, n))

def _rating_value(row):
    """Las estrellas de una respuesta pedida con -G0. XMP manda: es donde las
    escribe esta aplicacion y donde las buscan los demas programas."""
    for grupo in ("XMP:", "EXIF:"):
        n = _clamp_rating(row.get(grupo + "Rating"))
        if n is not None:
            return n
    return _clamp_rating(_tag_value(row, "Rating"))

# =============================================================================
# LA MARCA "PARA REEDITAR"
# Fotos que al repasarlas piden pasar otra vez por el revelado completo desde el
# RAW. Se marca en un toque y luego se filtran. Se guarda en XMP:Label, la
# etiqueta ESTANDAR de Lightroom, Bridge y digiKam (la de los colores): asi la
# marca viaja DENTRO de la foto, igual que las estrellas, y Lightroom la ensena
# como etiqueta "Reeditar" al importar.
# =============================================================================

REDO_LABEL = "Reeditar"
REDO_ARGS = ["-XMP:Label"]

def _redo_value(row):
    """1 si la foto lleva la etiqueta "Reeditar", 0 si no (otra etiqueta de
    color de Lightroom no cuenta como marca)."""
    label = row.get("XMP:Label")
    if label is None:
        label = _tag_value(row, "Label")
    return 1 if str(label or "").strip().lower() == REDO_LABEL.lower() else 0

# =============================================================================
# EL OBJETIVO CON QUE SE HIZO LA FOTO
# Para filtrar por objetivo. La camara lo deja en EXIF:LensModel (Canon, Nikon
# Z, Sony, Fuji, moviles y casi todo lo de los ultimos diez anos, RAW incluido);
# Lightroom y otros lo copian a XMP. Las MakerNotes, donde algunas camaras
# antiguas guardan solo un numero de objetivo, no se miran: el repaso del indice
# usa -fast2, que se las salta, y leerlas haria mucho mas lento cada RAW.
# =============================================================================

LENS_TAGS = ("EXIF:LensModel", "XMP:LensModel", "XMP:Lens")
LENS_ARGS = ["-" + tag for tag in LENS_TAGS]
LENS_MAX = 120
# Lo que dejan algunas camaras cuando no saben que objetivo llevan (manual,
# adaptado o sin contactos): no es un objetivo, es "sin datos"
_LENS_JUNK = re.compile(r"^(?:[-\s.0]*|0(?:\.0)?\s*mm\s*f/?0(?:\.0)?|unknown.*|none|n/a)$",
                        re.IGNORECASE)

def _lens_value(row):
    """El nombre del objetivo de una respuesta pedida con -G0, o "" si la foto
    no lo dice."""
    for tag in LENS_TAGS:
        val = row.get(tag)
        if val is None:
            continue
        s = " ".join(str(val).split())
        if s and not _LENS_JUNK.match(s):
            return s[:LENS_MAX]
    return ""

def _resolve_photo_date(row):
    """De lo que devuelve ExifTool, la primera fecha valida por orden de
    preferencia. Devuelve (fecha, de que campo salio)."""
    for tag, label in PHOTO_DATE_TAGS:
        fecha = _clean_date(row.get(tag))
        if fecha:
            return fecha, label
    return "", ""

def _read_photo_dates_batch(paths, ui=False):
    """Fechas de un lote con UNA sola llamada. Por foto: la fecha que vale
    (mirando TODOS los campos, no solo DateTimeOriginal), de que campo salio y
    lo que hay en cada uno. Con ui=True vienen en el formato de la interfaz."""
    out = {}
    paths = list(paths)
    for trozo in _chunks(paths, EXIFTOOL_CHUNK):
        cmd = ["exiftool", "-fast2", "-json", "-q", "-q", "-SourceFile"]
        if ui:
            cmd += ["-d", UI_DATE_FMT]
        cmd += PHOTO_DATE_ARGS + [str(p) for p in trozo]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=max(120, 5 * len(trozo)))
            for row in json.loads(result.stdout or "[]"):
                origen = row.get("SourceFile")
                if not origen:
                    continue
                fecha, fuente = _resolve_photo_date(row)
                out[os.path.realpath(origen)] = {
                    "fecha": fecha,
                    "fuente": fuente,
                    "tags": {tag: _clean_date(row.get(tag)) for tag, _ in PHOTO_DATE_TAGS},
                }
        except Exception:
            pass
    return out

# Escribir metadatos en un PNG grande no es cuestion de disco: ExifTool recorre
# el archivo entero en Perl (unos 10 MB/s), asi que un PNG de 18 MB cuesta 1,8 s
# frente a 0,3 s de un JPEG de 30 MB. Es tiempo de CPU, y eso si se reparte:
# los mismos 8 PNG pasan de 13,1 s a 3,5 s en 4 procesos.
EXIFTOOL_WORKERS = min(4, os.cpu_count() or 1)
# Repartir solo cuando compensa: con fotos normales una sola llamada ya va en
# decimas y no vale la pena arrancar mas procesos.
EXIFTOOL_PARALLEL_BYTES = 24 * 1024 * 1024

class _Lote:
    """Resultado de escribir un lote, venga de uno o de varios procesos."""
    def __init__(self, returncode=0, updated=0, stderr=""):
        self.returncode, self.updated, self.stderr = returncode, updated, stderr

def _exiftool_write(args, paths):
    cmd = ["exiftool"] + args + ["-overwrite_original"] + [str(p) for p in paths]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       timeout=max(120, 20 * len(paths)))
    return _Lote(r.returncode, _exiftool_updated(r.stdout), (r.stderr or "").strip())

def _total_bytes(paths):
    total = 0
    for p in paths:
        try:
            total += os.path.getsize(str(p))
        except OSError:
            pass
    return total

def _run_exiftool_batch(args, paths):
    """Aplica los MISMOS cambios a varias fotos. Lanzar un proceso por foto era
    lo que hacia lentos los lotes; con archivos grandes, al reves, un solo
    proceso deja los demas nucleos parados."""
    paths = list(paths)
    trozos = [paths]
    if len(paths) > 1 and EXIFTOOL_WORKERS > 1 and \
       _total_bytes(paths) >= EXIFTOOL_PARALLEL_BYTES:
        n = min(EXIFTOOL_WORKERS, len(paths))
        trozos = [t for t in (paths[i::n] for i in range(n)) if t]
    if len(trozos) == 1:
        return _exiftool_write(args, paths)
    with ThreadPoolExecutor(max_workers=len(trozos)) as ex:
        partes = list(ex.map(lambda t: _exiftool_write(args, t), trozos))
    return _Lote(max(p.returncode for p in partes),
                 sum(p.updated for p in partes),
                 "\n".join(p.stderr for p in partes if p.stderr))

# Todo lo que se guarda en la cache por foto (miniatura, vista previa, fuente y
# copia de trabajo del editor), en sus dos formatos
CACHE_FMTS = ("WEBP", "JPEG", "PREVIEW-WEBP", "PREVIEW-JPEG", "EDITSRC-JPEG", "EDITPROXY-JPEG")

def _mtime(path):
    try:
        return os.path.getmtime(str(path))
    except OSError:
        return None

def _mtimes(paths):
    return {str(p): _mtime(p) for p in paths}

def _cache_carry(old_path, old_mtime, new_path, copy=False):
    """La foto ha cambiado de nombre, de carpeta o de metadatos (GPS, fecha),
    pero NO de aspecto: sus miniaturas siguen valiendo y se mueven a la clave
    nueva en vez de tirarlas. Antes se tiraban, y geolocalizar o mover 500
    fotos obligaba a decodificar otra vez las 500 (la galeria las volvia a
    "generar" aunque ya se hubiera hecho el barrido)."""
    if old_mtime is None:
        _evict_thumb_cache(old_path)
        return
    new_mtime = _mtime(new_path)
    if new_mtime is None:
        return
    for fmt in CACHE_FMTS:
        a = _thumb_cache_name(str(old_path), old_mtime, fmt)
        b = _thumb_cache_name(str(new_path), new_mtime, fmt)
        if a == b or not os.path.exists(a):
            continue
        try:
            os.makedirs(os.path.dirname(b), exist_ok=True)
            if copy:
                shutil.copyfile(a, b)
            else:
                os.replace(a, b)
        except OSError:
            pass

# Sube cada vez que se borra alguna miniatura de la cache: el listado lo usa
# para saber si puede fiarse de que "no falta ninguna" (ver _thumbs_missing)
_thumb_cache_gen = 0

def _evict_thumb_cache(abs_path):
    """Borra las miniaturas y vistas previas guardadas de una foto.
    Antes comparaba md5(ruta) contra nombres que son md5(ruta+fecha+formato):
    no coincidian nunca, asi que no borraba nada y encima recorria toda la
    carpeta de cache en cada llamada."""
    global _thumb_cache_gen
    _thumb_cache_gen += 1
    try:
        key = _cache_key(abs_path)
        for f in _cache_dir_for(key).glob(key[:16] + "_*"):
            f.unlink(missing_ok=True)
    except Exception:
        pass

# =============================================================================
# LECTURA DE IMAGENES: MEMORIA Y CONCURRENCIA
# Descomprimir una foto grande es con diferencia lo mas caro que hace la app:
# un JPEG de 48 Mpx (unos 25-40 MB en disco) ocupa 144 MB por copia en memoria
# y tarda casi un segundo solo en abrirse. Nada de lo que la app ENSENA -la
# miniatura, la vista previa de 2048 px, el histograma de 512 px- necesita esa
# resolucion, asi que aqui estan las cuatro medidas que mantienen el consumo a
# raya. Todas juntas son la diferencia entre 384 MB por foto abierta y 99 MB:
#   1. draft(): el decodificador JPEG entrega la imagen YA reducida (escalas
#      1/2, 1/4 u 1/8 del DCT, que salen casi gratis). Hay que pedirselo antes
#      de tocar los pixeles: en cuanto algo los lee, ya se descomprimieron
#      todos. Por eso ORIENTAR VA AL FINAL y no al principio.
#   2. reduce() en vez de copy() cuando solo hace falta una version pequena.
#   3. un tope de decodificaciones a la vez: Flask atiende cada peticion en su
#      propio hilo y la galeria pide muchas fotos de golpe; sin tope, N fotos
#      grandes a la vez multiplican por N la memoria del contenedor.
#   4. malloc_trim(): sin el, lo que Pillow libera se queda en el proceso (el
#      asignador de C no lo devuelve al sistema) y el contenedor se queda
#      ocupando cientos de MB que ya no usa hasta que se reinicia.
# =============================================================================

# Cuantas fotos se pueden estar descomprimiendo a la vez: el techo de memoria
# de la app pasa a ser algo conocido, y no el numero de pestanas abiertas.
# Una por nucleo, medido en el NAS de 4 (12 miniaturas de 40 MB / 8 vistas
# previas a la vez / pico de memoria):
#     2 turnos -> 2,27 s / 3,17 s / 214 MB
#     3 turnos -> 1,67 s / 2,52 s / 290 MB
#     4 turnos -> 1,18 s / 1,67 s / 383 MB   <-- uno por nucleo
#     6 turnos -> 1,32 s / 2,08 s / 360 MB   (repartir de mas sale peor)
# Dejar un nucleo libre "para que la interfaz responda" parecia buena idea y
# resulto ser solo mas lento: a quien hay que apartar del camino no es a las
# peticiones del usuario, sino al trabajo de fondo, y de eso se encarga
# _usuario_quieto(). El tope de 4 es el que mantiene la memoria acotada.
DECODE_SLOTS = max(2, min(4, os.cpu_count() or 2))
_decode_sem = threading.BoundedSemaphore(DECODE_SLOTS)

try:
    _libc = ctypes.CDLL("libc.so.6")
except Exception:
    _libc = None

def _release_memory():
    """Devuelve al sistema la memoria que Pillow ya solto."""
    if _libc is None:
        return
    try:
        _libc.malloc_trim(0)
    except Exception:
        pass

@contextmanager
def _decode_slot():
    """Turno para descomprimir una foto. Al salir devuelve la memoria."""
    with _decode_sem:
        try:
            yield
        finally:
            _release_memory()

# Peticiones del usuario que estan esperando turno o descomprimiendo. El
# pre-generado de fondo mira este numero para apartarse: el que esta mirando la
# pantalla va primero, siempre.
_user_decodes = 0
_user_last = 0.0
_user_guard = threading.Lock()

@contextmanager
def _user_decode():
    """Turno de decodificacion para una peticion del usuario."""
    global _user_decodes, _user_last
    with _user_guard:
        _user_decodes += 1
    try:
        with _decode_slot():
            yield
    finally:
        with _user_guard:
            _user_decodes -= 1
            _user_last = time.time()

@contextmanager
def _user_busy():
    """El usuario espera por algo pesado que NO es descomprimir con Pillow (el
    revelado de una edicion): mientras dura, el trabajo de fondo se aparta
    igual, pero sin gastar uno de los turnos de decodificacion."""
    global _user_decodes, _user_last
    with _user_guard:
        _user_decodes += 1
    try:
        yield
    finally:
        with _user_guard:
            _user_decodes -= 1
            _user_last = time.time()

def _usuario_quieto(margen):
    """Cierto si el usuario no tiene nada en marcha y lleva `margen` segundos
    sin pedir nada. No basta con mirar si hay algo AHORA MISMO: entre dos
    miniaturas de la misma pantalla hay milisegundos de hueco, y colarse ahi
    significa quedarse con un turno durante los 0,35 s que tarda la siguiente
    foto, que es justo lo que el usuario esta esperando."""
    return _user_decodes == 0 and (time.time() - _user_last) > margen

# Una sola generacion por archivo de cache: si dos peticiones piden a la vez la
# misma vista previa (el visor y la miniatura, o dos pestanas), la segunda
# espera a la primera y se lleva la cache ya hecha en lugar de descomprimir la
# foto por segunda vez.
_render_locks = {}
_render_guard = threading.Lock()

@contextmanager
def _render_once(key):
    with _render_guard:
        entry = _render_locks.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _render_locks[key] = entry
        entry[1] += 1
    entry[0].acquire()
    try:
        yield
    finally:
        entry[0].release()
        with _render_guard:
            entry[1] -= 1
            if entry[1] <= 0:
                _render_locks.pop(key, None)

def _open_scaled(abs_path, box):
    """Abre una foto pidiendo al decodificador que no se moleste en entregar
    mas resolucion de la que cabe en `box`. Es LECTURA: no toca el original."""
    img = Image.open(str(abs_path))
    _draft(img, box)
    return img

def _draft(img, box):
    """Pide la escala reducida al decodificador. En los formatos que no la
    soportan (PNG, WebP) no hace nada, y no pasa nada."""
    try:
        img.draft(None, box)
    except Exception:
        pass

def _fit(img, box):
    """Ajusta al recuadro y ORIENTA DESPUES. Girar una foto de 48 Mpx cuesta
    otra copia entera (144 MB) y ademas obliga a descomprimirla del todo;
    girar la ya reducida no cuesta nada y da exactamente el mismo resultado,
    porque el recuadro es cuadrado."""
    img.thumbnail(box)
    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    return img

def _downscaled(img, box):
    """Copia reducida de una imagen YA abierta. reduce() promedia por bloques y
    devuelve directamente algo pequeno; copy()+thumbnail(), que es lo que habia
    antes, reservaba los 48 Mpx enteros para tirarlos acto seguido."""
    n = max(1, min(img.width // max(1, box[0]), img.height // max(1, box[1])))
    small = img.reduce(n) if n > 1 else img.copy()
    small.thumbnail(box)
    return small

# Orientaciones EXIF en las que la foto se ve girada un cuarto de vuelta, o sea
# con el ancho y el alto intercambiados respecto a lo que dice el archivo.
SWAP_ORIENTATIONS = {5, 6, 7, 8}

def _oriented_size(img):
    """Tamano tal como se VE, leyendo solo la cabecera (sin descomprimir)."""
    w, h = img.size
    try:
        orient = img.getexif().get(0x0112, 1)
    except Exception:
        orient = 1
    return (h, w) if orient in SWAP_ORIENTATIONS else (w, h)

def _cache_store(cache_file, data):
    """Guarda un archivo de cache de una sola vez. Escribir directamente sobre
    el destino deja una ventana en la que otra peticion puede encontrarselo a
    medio escribir y servir una imagen rota."""
    tmp = cache_file.with_name(cache_file.name + "." + str(threading.get_ident()) + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(str(tmp), str(cache_file))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise

# =============================================================================
# MINIATURAS POR ADELANTADO
# Abrir una carpeta POR PRIMERA VEZ es lo unico que seguia costando: cada
# miniatura obliga a descomprimir la foto, y en un JPEG de 40 MB son 0,35 s que
# no hay forma de bajar. No es cuestion de resolucion -pedir 1/8 no es mas
# rapido que pedir 1/4, porque el grueso es descomprimir los 40 MB de datos-,
# asi que sesenta fotos de esas son ocho segundos mirando huecos grises.
#
# Lo que si se puede es que no espere nadie: al listar una carpeta, un hilo de
# fondo va generando las miniaturas que falten EN EL MISMO ORDEN en que se ven.
# Cuando el usuario baja, ya estan hechas (de 134 ms a 1,8 ms por foto).
# Reglas para no estorbar en un NAS que comparte sitio con otros contenedores:
#   - un solo hilo, y solo de la carpeta que se esta mirando;
#   - se aparta mientras haya peticiones del usuario en marcha;
#   - se para en seco en cuanto se abre otra carpeta;
#   - se rinde tras un tope de fotos: lo que el usuario ve al bajar un rato.
# =============================================================================

PREFETCH_MAX = 600          # fotos por carpeta
PREFETCH_PAUSA = 0.1        # cada cuanto se vuelve a mirar si el usuario paro
# Margen de silencio antes de ponerse a trabajar. Tiene que ser mayor que lo
# que tarda una foto (0,35 s), o el fondo se cuela entre dos miniaturas de la
# pantalla que el usuario esta mirando y se la retrasa.
PREFETCH_MARGEN = 0.5
# Al abrir una carpeta, el navegador tarda un momento en pedir las miniaturas
# que se ven. Sin esta espera, el fondo llega antes y le quita el sitio.
PREFETCH_ARRANQUE = 0.6
# Siempre UN turno menos de los que hay: asi, por mucho que el fondo trabaje,
# al usuario nunca le toca esperar a que se libere una plaza.
PREFETCH_WORKERS = max(1, DECODE_SLOTS - 1)

_prefetch_gen = 0
_prefetch_guard = threading.Lock()

def _prefetch_request(folder, names):
    """Arranca el pre-generado de una carpeta y cancela el de la anterior."""
    global _prefetch_gen
    if not names:
        return
    with _prefetch_guard:
        _prefetch_gen += 1
        gen = _prefetch_gen
    names = names[:PREFETCH_MAX]
    # Repartidas de forma intercalada: entre todos los hilos, la lista avanza
    # en orden, que es como se van a ir viendo al bajar.
    for i in range(min(PREFETCH_WORKERS, len(names))):
        threading.Thread(target=_prefetch_worker,
                         args=(Path(folder), names[i::PREFETCH_WORKERS], gen),
                         daemon=True).start()

def _prefetch_vigente(gen):
    return _prefetch_gen == gen

def _prefetch_worker(folder, names, gen):
    hechas = 0
    time.sleep(PREFETCH_ARRANQUE)
    for name in names:
        if not _prefetch_vigente(gen):
            return
        # El usuario primero: no se toca nada hasta que lleve un rato quieto
        while not _usuario_quieto(PREFETCH_MARGEN):
            if not _prefetch_vigente(gen):
                return
            time.sleep(PREFETCH_PAUSA)
        path = folder / name
        # WEBP es lo que pide cualquier navegador desde 2020, y es la unica
        # version que vale la pena adelantar: adelantar las dos seria el doble
        # de trabajo para que sobre la mitad.
        cache_file = _thumb_cache_path(path, "WEBP")
        if cache_file.exists():
            continue
        try:
            with _render_once(str(cache_file)):
                if not cache_file.exists():
                    with _decode_slot():
                        _make_thumb(path, cache_file, "WEBP")
                    hechas += 1
        except Exception:
            pass            # una foto rota no puede parar el resto
    _blur_flush()
    if hechas and _prefetch_vigente(gen):
        _cache_sweep()

# =============================================================================
# PREPARAR UNA CARPETA (con barra de progreso)
# Una carpeta grande que nunca se abrio tiene miles de miniaturas por hacer, y
# el pre-generado de arriba es deliberadamente timido (se aparta mientras el
# usuario hace algo y se queda en 600). Bajar rapido por ella era ir a
# tirones. Cuando faltan muchas, la galeria lo dice y lanza este trabajo:
#   - todas las que falten, en el orden de la galeria, sin tope;
#   - mientras la ventana de progreso esta a la vista (el usuario ESTA
#     esperando) usa todos los turnos de decodificacion sin apartarse;
#   - si se manda a segundo plano, se aparta como el pre-generado, pero sigue
#     hasta terminar aunque se cambie de carpeta;
#   - solo hay uno: preparar otra carpeta cancela el anterior.
# Las miniaturas quedan en la cache y solo se rehacen si la foto cambia.
# =============================================================================
PREP_FG_TTL = 3.0           # sin noticias de la ventana en 3 s -> segundo plano
_prep = {"id": 0, "path": "", "total": 0, "done": 0, "errors": 0,
         "running": False, "started": 0.0, "finished": 0.0, "fg_at": 0.0}
_prep_lock = threading.Lock()

def _list_photos(abs_path, recursive):
    """Fotos de una carpeta (y sus subcarpetas) como (ruta absoluta, mtime),
    mas recientes primero: el orden en que las ensena la galeria."""
    base = str(abs_path).rstrip("/") + "/"
    out, pend = [], [""]
    while pend and len(out) < RECURSIVE_MAX:
        sub = pend.pop()
        try:
            hijos, fotos = _scan_dir(base + sub)
        except OSError:
            continue
        out.extend((base + sub + n, m) for n, _, _, m in fotos)
        if recursive:
            pend.extend(sub + h + "/" for h in sorted(hijos, reverse=True))
    out.sort(key=lambda t: int(t[1]), reverse=True)
    return out[:RECURSIVE_MAX]

def _prep_worker(job_id, items, cursor):
    while True:
        with _prep_lock:
            if _prep["id"] != job_id or cursor[0] >= len(items):
                return
            path, mtime = items[cursor[0]]
            cursor[0] += 1
        # En segundo plano, el usuario primero (como el pre-generado)
        while time.time() - _prep["fg_at"] > PREP_FG_TTL and not _usuario_quieto(PREFETCH_MARGEN):
            if _prep["id"] != job_id:
                return
            time.sleep(PREFETCH_PAUSA)
        ok = True
        cache_file = Path(_thumb_cache_name(path, mtime, "WEBP"))
        try:
            if not cache_file.exists():
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                with _render_once(str(cache_file)):
                    if not cache_file.exists():
                        with _decode_slot():
                            _make_thumb(Path(path), cache_file, "WEBP")
        except Exception:
            ok = False      # una foto rota no para el resto
        with _prep_lock:
            if _prep["id"] == job_id:
                _prep["done"] += 1
                _prep["errors"] += 0 if ok else 1

def _prep_run(job_id, items):
    cursor = [0]
    hilos = [threading.Thread(target=_prep_worker, args=(job_id, items, cursor), daemon=True)
             for _ in range(DECODE_SLOTS)]
    for t in hilos:
        t.start()
    for t in hilos:
        t.join()
    _blur_flush()
    with _prep_lock:
        if _prep["id"] == job_id:
            _prep["running"] = False
            _prep["finished"] = time.time()
    _cache_sweep()

def _prep_status():
    p = dict(_prep)
    el = (p["finished"] or time.time()) - p["started"] if p["started"] else 0
    p["rate"] = round(p["done"] / el, 2) if el > 0 else 0
    p.pop("fg_at", None)
    return p

@app.route("/api/thumbs/prepare", methods=["POST"])
def thumbs_prepare():
    """Prepara las miniaturas que falten de una carpeta (ver arriba)."""
    global _prefetch_gen
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.is_dir():
        return jsonify({"error": "Ruta no existe"}), 404
    recursive = bool(data.get("recursive"))
    with _prep_lock:
        if _prep["running"] and _prep["path"] == rel and _prep.get("recursive") == recursive:
            _prep["fg_at"] = time.time()
            return jsonify(_prep_status())          # ya esta en marcha
    items = [(p, m) for p, m in _list_photos(abs_path, recursive)
             if not os.path.exists(_thumb_cache_name(p, m, "WEBP"))]
    with _prep_lock:
        _prep.update({"id": _prep["id"] + 1, "path": rel, "recursive": recursive,
                      "total": len(items), "done": 0, "errors": 0, "running": bool(items),
                      "started": time.time(), "finished": 0.0 if items else time.time(),
                      "fg_at": time.time()})
        job_id = _prep["id"]
    with _prefetch_guard:
        _prefetch_gen += 1          # el pre-generado timido sobra: lo hace este
    if items:
        threading.Thread(target=_prep_run, args=(job_id, items), daemon=True).start()
    return jsonify(_prep_status())

# Miniaturas EN LOTE. Una peticion por miniatura era el cuello de botella al
# bajar por una carpeta ya preparada: el navegador solo abre 6 conexiones a la
# vez, y en la CPU del NAS cada peticion cuesta mas en Flask que leer la propia
# miniatura de la cache. Ahora la galeria pide de una vez todas las que tiene
# en pantalla. Solo se sirven las que YA estan hechas (leer un fichero); las que
# falten vuelven vacias y la galeria las pide una a una por /api/thumb, que las
# genera. Formato: por cada ruta, 1 byte de tipo (0 falta, 1 WebP, 2 JPEG),
# 4 bytes de longitud (big endian) y los datos.
THUMB_BATCH_MAX = 64

@app.route("/api/thumbs/batch", methods=["POST"])
def thumbs_batch():
    import struct
    data = request.get_json(silent=True) or {}
    rels = data.get("paths") or []
    if not isinstance(rels, list):
        return jsonify({"error": "paths"}), 400
    root = str(_work_root())
    pre = root.rstrip("/") + "/"
    out = []
    for rel in rels[:THUMB_BATCH_MAX]:
        blob, kind = b"", 0
        try:
            # La misma ruta (resuelta) que usa /api/thumb para su cache
            p = os.path.realpath(os.path.join(root, str(rel)))
            if p.startswith(pre):
                mtime = os.path.getmtime(p)
                for k, fmt in ((1, "WEBP"), (2, "JPEG")):
                    try:
                        with open(_thumb_cache_name(p, mtime, fmt), "rb") as f:
                            blob, kind = f.read(), k
                        break
                    except OSError:
                        continue
        except (OSError, ValueError, TypeError):
            pass
        out.append(struct.pack(">BI", kind, len(blob)))
        out.append(blob)
    resp = app.response_class(b"".join(out), mimetype="application/octet-stream")
    resp.headers["Cache-Control"] = "no-store"
    return resp

@app.route("/api/thumbs/progress")
def thumbs_progress():
    # fg=1: la ventana de progreso esta a la vista, el usuario esta esperando
    if request.args.get("fg") == "1":
        _prep["fg_at"] = time.time()
    return jsonify(_prep_status())

@app.route("/api/thumbs/background", methods=["POST"])
def thumbs_background():
    _prep["fg_at"] = 0.0
    return jsonify(_prep_status())

# =============================================================================
# TOPE DE LA CACHE EN DISCO
# Las miniaturas son pequenas (unos 8 KB) pero las vistas previas no (de 50 KB
# a casi 1 MB cada una), y hasta ahora nada las borraba nunca: solo se tiraban
# las de una foto cuando esa foto cambiaba. Una biblioteca grande vista foto a
# foto puede dejar varios GB en el volumen del NAS creciendo para siempre.
# Al pasarse del tope se tiran las MENOS USADAS hasta bajar al 85%; son
# ficheros regenerables, no se pierde nada.
# =============================================================================

def _env_mb(name, default):
    try:
        mb = int(os.environ.get(name, str(default)))
    except ValueError:
        mb = default
    return max(0, mb) * 1024 * 1024      # 0 = sin tope

def _cache_limite_bytes():
    """Tope de lo GRANDE: vistas previas y copias del editor."""
    return _env_mb("THUMB_CACHE_MAX_MB", 1024)

def _thumbs_limite_bytes():
    """Tope aparte para las miniaturas de la galeria. Antes compartian el de
    arriba: una biblioteca de 60.000 fotos son ~1 GB de miniaturas, asi que al
    terminar el barrido inicial el repaso tiraba las mas antiguas -las de las
    fotos mas recientes, las primeras que se preparan- y la galeria las volvia
    a generar. 8 GB dan para unas 500.000 fotos."""
    return _env_mb("THUMBS_MAX_MB", 8192)

THUMB_SMALL = 48 * 1024     # por debajo, es una miniatura de la galeria
CACHE_SWEEP_GAP = 1800      # segundos entre repasos, como poco
_cache_sweep_at = 0
# Recorrer la cache entera son miles de stat(): que no lo hagan dos hilos a la
# vez (el pre-generado lanza varios y el indice tambien lo pide al terminar).
_cache_sweep_lock = threading.Lock()

def _cache_sweep():
    """Recorta la cache si se paso del tope. Solo mira tamanos y fechas."""
    global _cache_sweep_at, _thumb_cache_gen
    limite = _cache_limite_bytes()
    limite_mini = _thumbs_limite_bytes()
    if limite <= 0 and limite_mini <= 0:
        return
    if time.time() - _cache_sweep_at < CACHE_SWEEP_GAP:
        return
    if not _cache_sweep_lock.acquire(blocking=False):
        return
    try:
        _cache_sweep_at = time.time()
        # Dos montones con su propio tope: lo grande (vistas previas, editor)
        # y las miniaturas. Asi ver muchas fotos en grande nunca se lleva por
        # delante las miniaturas, que son las que hacen rapida la galeria.
        grandes, minis, total, total_mini = [], [], 0, 0
        for dirpath, _, names in os.walk(THUMB_CACHE_DIR):
            for n in names:
                f = os.path.join(dirpath, n)
                try:
                    st = os.stat(f)
                except OSError:
                    continue
                # atime donde el sistema lo actualiza, mtime donde no: para una
                # cache las dos fechas sirven para saber que sobra antes.
                item = (max(st.st_atime, st.st_mtime), st.st_size, f)
                if st.st_size <= THUMB_SMALL:
                    minis.append(item)
                    total_mini += st.st_size
                else:
                    grandes.append(item)
                    total += st.st_size

        def recortar(lista, total, tope, que):
            if tope <= 0 or total <= tope:
                return
            objetivo = tope * 0.85
            lista.sort()                 # las menos usadas primero
            for _, size, f in lista:
                if total <= objetivo:
                    break
                try:
                    os.unlink(f)
                    total -= size
                except OSError:
                    pass
            print("Cache de %s recortada a %.0f MB" % (que, total / 1024 / 1024))

        recortar(grandes, total, limite, "vistas previas")
        if limite_mini > 0 and total_mini > limite_mini:
            _thumb_cache_gen += 1        # el listado deja de fiarse (ver _thumbs_missing)
            recortar(minis, total_mini, limite_mini, "miniaturas")
    except Exception as e:
        print("Cache sweep error:", str(e))
    finally:
        _cache_sweep_lock.release()

def _has_gps_fast(path):
    """Lee (sin modificar) si el archivo ya tiene coordenadas GPS."""
    try:
        result = subprocess.run(
            ["exiftool", "-n", "-GPSLatitude", "-GPSLongitude", "-s", "-s", "-s", str(path)],
            capture_output=True, text=True, timeout=10
        )
        out = result.stdout.strip()
        return bool(out) and len(out.split("\n")) >= 2
    except Exception:
        return False

def _get_coords(path):
    try:
        result = subprocess.run(
            ["exiftool", "-n", "-GPSLatitude", "-GPSLongitude", "-s", "-s", "-s", str(path)],
            capture_output=True, text=True, timeout=10
        )
        out = result.stdout.strip()
        if out and "\n" in out:
            parts = out.split("\n")
            return float(parts[0].strip()), float(parts[1].strip())
    except Exception:
        pass
    return None

# =============================================================================
# FECHAS DE METADATOS
# Igual que con el GPS, la escritura de fechas se hace SOLO con ExifTool, que
# reescribe los segmentos de metadatos y copia los pixeles byte a byte.
# -AllDates cubre DateTimeOriginal, CreateDate y ModifyDate de una vez.
# =============================================================================

EXIF_DATE_FMT = "%Y:%m:%d %H:%M:%S"
# Formato con el que se devuelven las fechas a la interfaz
UI_DATE_FMT = "%Y-%m-%d %H:%M:%S"

def _parse_user_datetime(value):
    """Convierte la fecha que manda la interfaz (input datetime-local,
    'AAAA-MM-DDTHH:MM[:SS]') al formato de ExifTool 'AAAA:MM:DD HH:MM:SS'.
    Devuelve None si la fecha no es valida."""
    v = (value or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y:%m:%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(v, fmt).strftime(EXIF_DATE_FMT)
        except ValueError:
            continue
    return None

def _build_shift(shift):
    """Construye el desplazamiento de ExifTool a partir de
    {sign, days, hours, minutes}. Devuelve (operador, valor) o None.
    El valor tiene el formato de shift de ExifTool: 'A:M:D h:m:s'."""
    if not isinstance(shift, dict):
        return None
    try:
        days = abs(int(shift.get("days") or 0))
        hours = abs(int(shift.get("hours") or 0))
        minutes = abs(int(shift.get("minutes") or 0))
    except (TypeError, ValueError):
        return None
    if days == 0 and hours == 0 and minutes == 0:
        return None
    op = "-=" if str(shift.get("sign", "+")) == "-" else "+="
    return op, "0:0:" + str(days) + " " + str(hours) + ":" + str(minutes) + ":0"

def _read_dates(path):
    """Lee (sin modificar) las fechas de un archivo: la de la FOTO -la primera
    que valga de todos los campos posibles, no solo DateTimeOriginal- y la del
    propio fichero. Devuelve un dict con las que existan."""
    out = {}
    datos = _read_photo_dates_batch([path], ui=True).get(os.path.realpath(str(path)))
    if datos:
        if datos["fecha"]:
            out["date"] = datos["fecha"]
            out["date_source"] = datos["fuente"]
        # Se siguen dando por separado para quien las quiera ver tal cual
        tags = datos["tags"]
        if tags.get("EXIF:CreateDate"):
            out["create_date"] = tags["EXIF:CreateDate"]
        if tags.get("EXIF:ModifyDate"):
            out["modify_date"] = tags["EXIF:ModifyDate"]
    # La fecha del ARCHIVO la sabe el sistema: no hace falta otra llamada.
    try:
        out["file_date"] = datetime.fromtimestamp(
            os.stat(str(path)).st_mtime).strftime(UI_DATE_FMT)
    except OSError:
        pass
    return out

def _date_write_args(exif_date=None, shift=None, sync_file=True):
    """Argumentos de ExifTool para cambiar la fecha.
    -AllDates cubre los tres campos EXIF de una vez. Al DESPLAZAR se anaden
    ademas los de XMP: desplazar NO crea nada (ExifTool solo mueve lo que ya
    existe), asi que ponerlos siempre sale gratis y hace que tambien se
    desplacen las fotos cuya fecha vive solo en XMP -que antes daban
    "no tiene fecha previa que desplazar" teniendola."""
    args = []
    if shift:
        op, val = shift
        args.append("-AllDates" + op + val)
        args += ["-" + tag + op + val for tag in XMP_DATE_TAGS]
        if sync_file:
            args.append("-FileModifyDate" + op + val)
    else:
        args.append("-AllDates=" + exif_date)
        if sync_file:
            args.append("-FileModifyDate=" + exif_date)
    return args

# Campos de PHOTO_DATE_TAGS que no son EXIF: si una foto trae alguno, al ponerle
# una fecha concreta hay que actualizarlo tambien.
PHOTO_DATE_TAGS_APARTE = tuple(tag for tag, _ in PHOTO_DATE_TAGS
                               if not tag.startswith("EXIF:"))

def _tiene_fechas_aparte(datos):
    """Si la foto guarda la fecha tambien fuera de EXIF (XMP o IPTC)."""
    tags = (datos or {}).get("tags") or {}
    return any(tags.get(tag) for tag in PHOTO_DATE_TAGS_APARTE)

def _sync_fechas_aparte(paths, exif_date):
    """Pone la misma fecha en los campos de XMP e IPTC de las fotos que YA los
    tienen. -wm w (write mode: solo escribir) es la clave: actualiza los campos
    que existen y no crea ninguno, asi que una foto sin XMP no se llena de
    metadatos que no pidio nadie.
    Va ANTES de la escritura principal a proposito: esta pasada tambien toca la
    fecha del archivo, y la que vale es la que deje la escritura de despues.
    Es un extra: si falla, la fecha EXIF se escribe igual."""
    args = ["-" + tag + "=" + exif_date for tag in SIDE_DATE_TAGS]
    for trozo in _chunks(list(paths), EXIFTOOL_CHUNK):
        try:
            subprocess.run(["exiftool", "-wm", "w"] + args +
                           ["-overwrite_original"] + [str(p) for p in trozo],
                           capture_output=True, text=True,
                           timeout=max(120, 20 * len(trozo)))
        except Exception:
            pass

def _write_date_exiftool(path, exif_date=None, shift=None, sync_file=True):
    """
    Escribe la fecha de los metadatos con ExifTool y -overwrite_original.
    - exif_date: fecha absoluta ya en formato 'AAAA:MM:DD HH:MM:SS'.
    - shift: tupla (operador, valor) para desplazar las fechas existentes.
    - sync_file: ademas de los metadatos, ajusta la fecha del archivo para que
      la galeria (que ordena por fecha de archivo) muestre lo mismo.
    NO recomprime ni re-codifica la imagen.
    """
    path = sanitize_path(path)
    m0 = _mtime(path)
    if not shift:
        datos = _read_photo_dates_batch([path]).get(os.path.realpath(str(path)))
        if _tiene_fechas_aparte(datos):
            _sync_fechas_aparte([path], exif_date)
    cmd = ["exiftool"] + _date_write_args(exif_date, shift, sync_file)
    cmd += ["-overwrite_original", str(path)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise Exception(result.stderr.strip() or "error de ExifTool")
    # ExifTool devuelve 0 aunque no escriba nada (p.ej. shift sin fecha previa)
    if _exiftool_updated_none(result.stdout):
        if shift:
            raise Exception("la foto no tiene fecha previa que desplazar")
        raise Exception(result.stderr.strip().splitlines()[0] if result.stderr.strip()
                        else "no se pudo escribir la fecha")
    _trigger_reindex(path)
    _cache_carry(path, m0, path)        # solo metadatos: siguen valiendo
    _index_stale(path)
    return path

# =============================================================================
# EDICION DE IMAGEN
# Girar/voltear es SIN PERDIDA: solo se reescribe el tag EXIF Orientation, los
# pixeles no se tocan (funciona hasta en RAW).
# Recortar y ajustar luz/color obligan a recodificar los pixeles; la interfaz
# avisa antes de guardar. Los metadatos (GPS, fechas) se copian del original
# con ExifTool para no perderlos.
# =============================================================================

# Composicion de operaciones sobre el tag Orientation (1-8). Tablas verificadas
# contra las transposiciones de Pillow, no de memoria.
ORIENT_OPS = {
    "cw":    {1: 6, 2: 7, 3: 8, 4: 5, 5: 2, 6: 3, 7: 4, 8: 1},
    "ccw":   {1: 8, 2: 5, 3: 6, 4: 7, 5: 4, 6: 1, 7: 2, 8: 3},
    "180":   {1: 3, 2: 4, 3: 1, 4: 2, 5: 7, 6: 8, 7: 5, 8: 6},
    "fliph": {1: 2, 2: 1, 3: 4, 4: 3, 5: 6, 6: 5, 7: 8, 8: 7},
    "flipv": {1: 4, 2: 3, 3: 2, 4: 1, 5: 8, 6: 7, 7: 6, 8: 5},
}

# Formatos cuyos pixeles se pueden reescribir. Un RAW no: al editarlo se
# guarda un JPEG derivado junto al original.
EDITABLE_EXTS = JPG_EXTS | PNG_EXTS | WEBP_EXTS | HEIC_EXTS

def _rotate_lossless(path, op):
    """Gira/voltea cambiando SOLO el tag EXIF Orientation. No toca los pixeles."""
    path = sanitize_path(path)
    table = ORIENT_OPS.get(op)
    if table is None:
        raise Exception("operacion no valida")
    current = _read_orientation(path)
    if current not in table:
        current = 1
    new = table[current]
    _orig_backup(path, "girar", {"op": op})
    result = subprocess.run(
        ["exiftool", "-Orientation=" + str(new), "-n", "-overwrite_original", str(path)],
        capture_output=True, text=True, timeout=30
    )
    if result.returncode != 0 or _exiftool_updated_none(result.stdout):
        raise Exception(result.stderr.strip().splitlines()[0] if result.stderr.strip()
                        else "no se pudo girar")
    _trigger_reindex(path)
    _evict_thumb_cache(path)
    _index_stale(path)
    return new

# ── Ajustes de luz y color ───────────────────────────────────────────────────
# El editor del navegador previsualiza con filtros CSS y un multiply en canvas.
# Aqui se replica la MISMA formula, en el mismo orden, para que lo que se
# guarda sea exactamente lo que se veia:
#   1. temperatura: atenua el azul (calido) o el rojo (frio)
#   2. brillo:      v * b
#   3. contraste:   (v - 0.5) * c + 0.5
#   4. saturacion:  matriz de CSS saturate() con luma Rec.709
LUMA_R, LUMA_G, LUMA_B = 0.213, 0.715, 0.072

# Orden de la cadena (identico en el editor del navegador):
#   1. niveles (punto negro / punto blanco)
#   2. temperatura y tinte (ganancia por canal)
#   3. sombras y luces (curvas gamma)
#   4. brillo
#   5. contraste
#   6. saturacion (matriz, fuera del LUT porque mezcla canales)
def _channel_gains(temp, tint):
    t = max(-100.0, min(100.0, float(temp or 0))) / 400.0
    n = max(-100.0, min(100.0, float(tint or 0))) / 400.0
    return 1.0 + t, 1.0 - n, 1.0 - t

def _wb_ranges(adj):
    """Rangos por canal del equilibrio de color: [[loR,hiR],[loG,hiG],[loB,hiB]]
    o None. Estirar cada canal por separado es lo que quita la dominante
    amarillenta o magenta de una foto vieja, algo que un estirado comun no
    puede hacer (aplasta el canal que vive en la franja mas baja)."""
    wb = adj.get("wb")
    if not wb:
        return None
    try:
        out = []
        for key in ("r", "g", "b"):
            lo, hi = wb[key]
            lo = max(0.0, min(254.0, float(lo)))
            hi = max(lo + 1.0, min(255.0, float(hi)))
            out.append((lo, hi))
        return out
    except (KeyError, TypeError, ValueError, IndexError):
        return None

def _tone_lut(adj):
    """Tabla de 768 valores (256 por canal) con toda la cadena tonal."""
    wb = _wb_ranges(adj)
    black = max(0.0, min(240.0, _adj_value(adj, "black", 0.0)))
    white = max(black + 1.0, min(255.0, _adj_value(adj, "white", 255.0)))
    shadows = max(-100.0, min(100.0, _adj_value(adj, "shadows", 0.0)))
    highlights = max(-100.0, min(100.0, _adj_value(adj, "highlights", 0.0)))
    brightness = _adj_value(adj, "brightness", 1.0)
    contrast = _adj_value(adj, "contrast", 1.0)
    gains = _channel_gains(_adj_value(adj, "temp", 0.0), _adj_value(adj, "tint", 0.0))
    p_sh = 1.0 / (1.0 + 0.9 * shadows / 100.0)
    p_hi = 1.0 + 0.9 * highlights / 100.0

    lut = []
    for ch, gain in enumerate(gains):
        for v in range(256):
            x = float(v)
            if wb:
                lo, hi = wb[ch]
                x = 255.0 * (x - lo) / (hi - lo)
                x = max(0.0, min(255.0, x))
            x = (x - black) / (white - black)
            x = max(0.0, min(1.0, x)) * gain
            x = max(0.0, min(1.0, x))
            if shadows:
                x = x ** p_sh
            if highlights:
                x = 1.0 - (1.0 - x) ** p_hi
            x = x * brightness
            x = (x - 0.5) * contrast + 0.5
            lut.append(max(0, min(255, int(round(x * 255.0)))))
    return lut

def _saturation_matrix(s):
    s = float(s)
    return (
        LUMA_R + (1 - LUMA_R) * s, LUMA_G - LUMA_G * s,       LUMA_B - LUMA_B * s,       0,
        LUMA_R - LUMA_R * s,       LUMA_G + (1 - LUMA_G) * s, LUMA_B - LUMA_B * s,       0,
        LUMA_R - LUMA_R * s,       LUMA_G - LUMA_G * s,       LUMA_B + (1 - LUMA_B) * s, 0,
    )

def _adj_value(adj, key, default):
    try:
        return float(adj.get(key, default))
    except (TypeError, ValueError):
        return default

# Valores neutros: si el ajuste esta en su valor por defecto no se toca nada
ADJ_NEUTRAL = {"black": 0.0, "white": 255.0, "shadows": 0.0, "highlights": 0.0,
               "temp": 0.0, "tint": 0.0, "brightness": 1.0, "contrast": 1.0,
               "saturation": 1.0}

def _adj_is_neutral(adj):
    if _wb_ranges(adj):
        return False
    return all(_adj_value(adj, k, v) == v for k, v in ADJ_NEUTRAL.items())

def _apply_adjustments(img, adj):
    if _adj_is_neutral(adj):
        return img
    saturation = _adj_value(adj, "saturation", 1.0)
    tonal = any(_adj_value(adj, k, v) != v
                for k, v in ADJ_NEUTRAL.items() if k != "saturation")
    alpha = None
    if img.mode == "RGBA":
        alpha = img.getchannel("A")
    if img.mode != "RGB":
        img = img.convert("RGB")
    if tonal or _wb_ranges(adj):
        img = img.point(_tone_lut(adj))
    if saturation != 1:
        img = img.convert("RGB", _saturation_matrix(saturation))
    if alpha is not None:
        img.putalpha(alpha)
    return img

def _auto_levels(img):
    """Sugiere ajustes a partir del histograma. El cliente los coloca en los
    sliders, asi la vista previa y el resultado guardado coinciden siempre."""
    small = _downscaled(img, (256, 256))
    if small.mode != "RGB":
        small = small.convert("RGB")

    def percentiles(hist, cut=0.005):
        """Extremos reales de un histograma, ignorando el 0,5% de cada punta
        (motas de polvo y brillos aislados no deben marcar el rango)."""
        total = sum(hist) or 1
        lo, hi, acc = 0, 255, 0
        for v, n in enumerate(hist):
            acc += n
            if acc >= total * cut:
                lo = v
                break
        acc = 0
        for v in range(255, -1, -1):
            acc += hist[v]
            if acc >= total * cut:
                hi = v
                break
        return lo, max(lo + 8, hi)

    # Equilibrio de color: cada canal se estira con SU propio rango. Esto
    # devuelve el contraste y quita la dominante de color a la vez.
    channels = small.split()[:3]
    wb = {}
    for key, ch in zip(("r", "g", "b"), channels):
        lo, hi = percentiles(ch.histogram())
        wb[key] = [lo, hi]

    # Con el estirado ya aplicado, ¿sigue oscura? Entonces levantar sombras
    gray_hist = small.convert("L").histogram()
    total = sum(gray_hist) or 1
    mean = sum(v * n for v, n in enumerate(gray_hist)) / total
    lo_l, hi_l = percentiles(gray_hist)
    mean_norm = (mean - lo_l) / max(1.0, hi_l - lo_l)
    shadows = 0.0
    if mean_norm < 0.45:
        shadows = min(65.0, (0.45 - mean_norm) * 220.0)

    return {
        "wb": wb,
        "black": 0.0,
        "white": 255.0,
        "shadows": round(shadows, 1),
        "highlights": 0.0,
        "temp": 0.0,
        "tint": 0.0,
        "brightness": 1.0,
        "contrast": 1.0,
        "saturation": 1.0,
    }

# ── Enderezado ───────────────────────────────────────────────────────────────
# Al enderezar quedarian esquinas vacias, asi que se recorta al mayor
# rectangulo centrado con la MISMA proporcion que quepa dentro de la imagen
# girada. El factor solo depende de la proporcion y del angulo, asi que el
# editor del navegador calcula exactamente el mismo encuadre.
def _straighten_scale(w, h, angle):
    rad = math.radians(abs(float(angle)))
    c, sn = math.cos(rad), math.sin(rad)
    return min(w / (w * c + h * sn), h / (w * sn + h * c))

def _straighten(img, angle):
    angle = float(angle)
    if not angle:
        return img
    w, h = img.size
    k = _straighten_scale(w, h, angle)
    # Angulo positivo = sentido horario (Pillow gira antihorario)
    rot = img.rotate(-angle, resample=Image.BICUBIC, expand=False)
    nw = max(1, int(round(w * k)))
    nh = max(1, int(round(h * k)))
    x0 = (w - nw) // 2
    y0 = (h - nh) // 2
    return rot.crop((x0, y0, x0 + nw, y0 + nh))

# ── Nitidez y suavizado ──────────────────────────────────────────────────────
# Una sola mascara de enfoque sirve para las dos direcciones:
#   amount > 0  ->  enfocar    (realza la diferencia con el desenfoque)
#   amount < 0  ->  suavizar   (acerca la imagen al desenfoque: quita grano)
# El radio va con la resolucion, de modo que la vista previa (mas pequena)
# muestra el mismo efecto relativo que el archivo final.
SHARPEN_RADIUS_DIV = 700
# Una sola pasada de caja: dos pasadas quedaban algo mas suaves pero doblaban
# el coste en el navegador, y con estos radios la diferencia no se aprecia
SHARPEN_PASSES = 1

def _blur_radius(w, h):
    return max(1, int(round(max(w, h) / SHARPEN_RADIUS_DIV)))

def _apply_sharpen(img, amount):
    a = max(-100.0, min(150.0, float(amount or 0))) / 100.0
    if a == 0:
        return img
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    r = _blur_radius(*img.size)
    blurred = img
    for _ in range(SHARPEN_PASSES):
        blurred = blurred.filter(ImageFilter.BoxBlur(r))
    mag = abs(a)
    scale = lambda v: min(255, int(mag * v + 0.5))
    hi = ImageChops.subtract(img, blurred).point(scale)   # donde la imagen supera al desenfoque
    lo = ImageChops.subtract(blurred, img).point(scale)   # donde queda por debajo
    # Cada una de estas imagenes es una COPIA ENTERA de la foto: 144 MB en una
    # de 48 Mpx. Encadenandolas todas en una sola linea seguian vivas a la vez
    # y enfocar se iba por encima del giga; soltandolas en cuanto sobran, el
    # resultado es identico al pixel y caben cuatro donde antes seis.
    del blurred
    if a > 0:
        salida = ImageChops.add(img, hi)
        del hi
        return ImageChops.subtract(salida, lo)
    salida = ImageChops.subtract(img, hi)
    del hi
    return ImageChops.add(salida, lo)

def _open_for_edit(abs_path, box=None):
    """Abre la imagen ya orientada (como se ve en el visor). Para un RAW usa la
    vista previa incrustada, que es lo unico editable de ese formato.

    Con `box` se abre solo a la resolucion que hace falta. Guardar una edicion
    necesita la foto entera, pero MIRARLA no: descomprimir 48 Mpx (144 MB) para
    sacar un histograma de 512 px es tirar la memoria del NAS a la basura."""
    ext = abs_path.suffix.lower()
    if ext in RAW_EXTS:
        data = _extract_raw_preview(abs_path)
        if not data:
            raise Exception("no se pudo leer la vista previa del RAW")
        img = Image.open(io.BytesIO(data))
        if box:
            _draft(img, box)
            img.thumbnail(box)
        op = ORIENTATION_OPS.get(_read_orientation(abs_path))
        if op is not None:
            img = img.transpose(op)
        return img
    if box:
        return _fit(_open_scaled(abs_path, box), box)
    img = Image.open(str(abs_path))
    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    return img

def _save_pixels(img, dest, ext, exif=None):
    """
    Guarda la imagen en el formato que corresponde a la extension.
    Si se pasa el bloque EXIF del original, va incrustado DE UNA VEZ: escribir
    los metadatos despues, con ExifTool, obliga a reescribir el archivo entero
    (casi 3 s en un PNG de 23 MB).
    En PNG no se usa optimize: prueba varias estrategias de compresion para
    ahorrar un 2% de tamano, y con archivos grandes eso se nota y no compensa.
    """
    extra = {"exif": exif} if exif else {}
    if ext in (".jpg", ".jpeg"):
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(str(dest), format="JPEG", quality=95, subsampling=0, optimize=True, **extra)
    elif ext == ".png":
        img.save(str(dest), format="PNG", compress_level=6, **extra)
    elif ext == ".webp":
        img.save(str(dest), format="WEBP", quality=95, method=4, **extra)
    elif ext in (".tif", ".tiff"):
        # LZW es sin perdida y evita TIFF enormes sin comprimir
        img.save(str(dest), format="TIFF", compression="tiff_lzw")
    elif ext in HEIC_EXTS:
        img.save(str(dest), format="HEIF", quality=95)
    else:
        raise Exception("formato no editable")

def _source_exif(abs_path):
    """Bloque EXIF del original listo para incrustar en el archivo editado.
    Se conserva tal cual (GPS y fechas incluidos) y solo se fuerza
    Orientation=1, porque el giro ya va aplicado a los pixeles."""
    try:
        with Image.open(str(abs_path)) as im:      # no decodifica los pixeles
            exif = im.getexif()
            if not exif:
                return None
            exif[0x0112] = 1
            data = exif.tobytes()
        return data or None
    except Exception:
        return None

def _needs_metadata_copy(abs_path, exif_embedded):
    """
    Decide si hace falta pasar por ExifTool, que es lo caro (reescribe el
    archivo entero: casi 3 s en un PNG de 23 MB). Leer es barato.
    - Si ya se incrusto el EXIF al guardar, solo importan XMP e IPTC.
    - Si no se pudo leer el EXIF (un RAW, por ejemplo), tambien hace falta el.
    Un PNG sin metadatos -un recorte cualquiera- no necesita nada.
    """
    groups = ["-XMP:all", "-IPTC:all"]
    if not exif_embedded:
        groups.append("-EXIF:all")
    try:
        result = subprocess.run(
            ["exiftool", "-fast2", "-s3"] + groups + [str(abs_path)],
            capture_output=True, text=True, timeout=30)
        return bool(result.stdout.strip())
    except Exception:
        return True     # ante la duda, la via segura

def _copy_metadata(src, dest):
    """Copia los metadatos del original al archivo editado (GPS, fechas, camara)
    dejando fuera lo que ya no cuadra: orientacion, tamano y miniaturas viejas."""
    subprocess.run(
        ["exiftool", "-tagsFromFile", str(src), "-all:all",
         "--Orientation", "--ThumbnailImage", "--PreviewImage",
         "--ExifImageWidth", "--ExifImageHeight",
         "-overwrite_original", str(dest)],
        capture_output=True, text=True, timeout=60
    )
    # La orientacion ya esta aplicada a los pixeles
    subprocess.run(["exiftool", "-Orientation=1", "-n", "-overwrite_original", str(dest)],
                   capture_output=True, text=True, timeout=30)

def _edit_destination(path):
    """Donde se guarda la edicion: sobre el original salvo que el formato no
    admita reescritura (RAW), en cuyo caso se crea un JPEG derivado."""
    ext = path.suffix.lower()
    if ext in EDITABLE_EXTS or ext in (".tif", ".tiff"):
        return path, False
    candidate = path.with_name(path.stem + "_edit.jpg")
    n = 2
    while candidate.exists():
        candidate = path.with_name(path.stem + "_edit_" + str(n) + ".jpg")
        n += 1
    return candidate, True

def _prewarm_cache(img, dest):
    """Deja hechas la miniatura y la vista previa del archivo recien guardado.
    El navegador las pide justo despues de editar y, si no estan, hay que
    decodificar otra vez la foto entera."""
    try:
        preview = _downscaled(img, (PREVIEW_MAX, PREVIEW_MAX))
        if preview.mode not in ("RGB", "RGBA", "L"):
            preview = preview.convert("RGB")
        buf = io.BytesIO()
        preview.save(buf, format="WEBP", quality=88, method=PREVIEW_WEBP_METHOD)
        _cache_store(_thumb_cache_path(dest, "PREVIEW-WEBP"), buf.getvalue())
        thumb = _downscaled(preview, (300, 300))
        buf = io.BytesIO()
        thumb.save(buf, format="WEBP", quality=82, method=4)
        _cache_store(_thumb_cache_path(dest, "WEBP"), buf.getvalue())
    except Exception:
        pass

def _save_edit(img, abs_path, kind="editar", params=None):
    """Guarda una imagen editada: escribe primero un temporal, le pone los
    metadatos del original y solo entonces reemplaza el archivo. Asi un fallo a
    medias nunca deja el original corrupto. Devuelve (destino, es_derivado).

    Los metadatos van incrustados al guardar (rapido). Solo se pasa por ExifTool
    cuando hace falta de verdad: si el original lleva XMP o IPTC, o si no se
    pudo leer su EXIF (por ejemplo en un RAW, que se guarda como JPEG derivado).
    """
    dest, derived = _edit_destination(abs_path)
    tmp = dest.with_name("." + dest.name + ".edit_tmp" + dest.suffix)
    exif = _source_exif(abs_path)
    try:
        _save_pixels(img, tmp, dest.suffix.lower(), exif=exif)
        if _needs_metadata_copy(abs_path, exif is not None):
            _copy_metadata(abs_path, tmp)
        if not derived:
            _orig_backup(abs_path, kind, params)
        os.replace(str(tmp), str(dest))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise
    _trigger_reindex(dest)
    _evict_thumb_cache(dest)
    _evict_thumb_cache(abs_path)
    _prewarm_cache(img, dest)
    _index_stale(dest)
    return dest, derived

# =============================================================================
# ORIGINALES (deshacer una edicion)
# Editar sobrescribe la foto, por diseno: la galeria, Fotos de Apple o el
# visor del NAS ven ya la version buena. Para poder volver atras, ANTES de la
# primera edicion el archivo original (los bytes exactos) se guarda una sola
# vez en un almacen oculto, junto con el historial de ajustes aplicados.
# Guardar solo los ajustes no bastaria: al guardar, los pixeles se recortan y
# se recomprimen, y el original no se puede reconstruir a partir de ellos.
#
# - Una copia por foto, por muchas veces que se edite: la primera.
# - El almacen es una carpeta oculta (empieza por punto: ni la galeria ni el
#   indice la ven) en la misma unidad que las fotos, para que entre en las
#   copias de seguridad del NAS. Su ruta se fija la primera vez y se guarda en
#   los ajustes: cambiar de carpeta de trabajo no la mueve. ORIGINALS_DIR la
#   fuerza.
# - La copia sigue a la foto si se renombra o se mueve desde la app, y se
#   tira al borrarla o al restaurarla.
# - Si no se puede guardar la copia, la edicion NO se hace.
# =============================================================================

ORIGINALS_DIRNAME = ".geotagger_originales"
ORIGINALS_PARAMS_MAX = 64 * 1024      # historial: tope por entrada (las mascaras pesan)
_orig_lock = threading.Lock()
_orig_conn = {"dir": None, "conn": None}

def _orig_dir():
    """Carpeta del almacen (absoluta). Se decide una vez y queda en ajustes."""
    env = os.environ.get("ORIGINALS_DIR", "").strip()
    if env:
        return Path(env)
    saved = _load_settings().get("originals_dir")
    if saved:
        return Path(saved)
    d = _work_root() / ORIGINALS_DIRNAME
    _save_settings({"originals_dir": str(d)})
    return d

def _orig_db():
    """Conexion al catalogo del almacen (un SQLite dentro del propio almacen:
    copias y catalogo viajan juntos). Llamar con _orig_lock tomado."""
    d = _orig_dir()
    if _orig_conn["conn"] is not None and _orig_conn["dir"] == str(d):
        return _orig_conn["conn"], d
    d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(d / "originales.db"), check_same_thread=False, timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS originals ("
                 "path TEXT PRIMARY KEY, blob TEXT NOT NULL, size INTEGER, "
                 "saved_at REAL, history TEXT)")
    conn.commit()
    _orig_conn.update(dir=str(d), conn=conn)
    return conn, d

def _orig_entry(kind, params):
    entry = {"at": time.time(), "kind": kind}
    if params is not None:
        txt = json.dumps(params, separators=(",", ":"), default=str)
        entry["params"] = params if len(txt) <= ORIGINALS_PARAMS_MAX else "(demasiado grande)"
    return entry

def _orig_backup(path, kind, params=None):
    """Llamar JUSTO ANTES de sobrescribir `path` con una edicion. La primera
    vez copia el original al almacen; las siguientes solo apuntan el ajuste.
    Lanza excepcion si no se pudo guardar la copia (y entonces no se edita)."""
    key = str(path)
    with _orig_lock:
        conn, d = _orig_db()
        row = conn.execute("SELECT history FROM originals WHERE path = ?", (key,)).fetchone()
        if row:
            hist = json.loads(row[0] or "[]")
            hist.append(_orig_entry(kind, params))
            conn.execute("UPDATE originals SET history = ? WHERE path = ?", (json.dumps(hist), key))
            conn.commit()
            return
        blob_id = hashlib.sha1((key + str(time.time())).encode()).hexdigest() + Path(key).suffix.lower()
        blob = d / blob_id[:2] / blob_id
        tmp = blob.with_name("." + blob.name + ".tmp")
        try:
            blob.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(key, str(tmp))
            if os.path.getsize(str(tmp)) != os.path.getsize(key):
                raise OSError("copia incompleta")
            os.replace(str(tmp), str(blob))
        except Exception as e:
            _discard(tmp)
            raise Exception("no se pudo guardar una copia del original (" + str(e) + "); la foto no se ha tocado")
        conn.execute("INSERT INTO originals (path, blob, size, saved_at, history) VALUES (?, ?, ?, ?, ?)",
                     (key, blob_id, os.path.getsize(str(blob)), time.time(),
                      json.dumps([_orig_entry(kind, params)])))
        conn.commit()

def _orig_get(path):
    try:
        with _orig_lock:
            conn, d = _orig_db()
            row = conn.execute("SELECT blob, size, saved_at, history FROM originals WHERE path = ?",
                               (str(path),)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    return {"blob": d / row[0][:2] / row[0], "size": row[1], "saved_at": row[2],
            "history": json.loads(row[3] or "[]")}

def _orig_paths():
    """Rutas con original guardado (para marcar el listado)."""
    try:
        with _orig_lock:
            conn, _ = _orig_db()
            return {r[0] for r in conn.execute("SELECT path FROM originals")}
    except Exception:
        return set()

def _orig_move(old, new):
    try:
        with _orig_lock:
            conn, _ = _orig_db()
            conn.execute("UPDATE originals SET path = ? WHERE path = ?", (str(new), str(old)))
            conn.commit()
    except Exception:
        pass

def _orig_drop(path):
    """Olvida la copia de `path` y tira su archivo."""
    try:
        with _orig_lock:
            conn, d = _orig_db()
            row = conn.execute("SELECT blob FROM originals WHERE path = ?", (str(path),)).fetchone()
            if not row:
                return
            conn.execute("DELETE FROM originals WHERE path = ?", (str(path),))
            conn.commit()
        _discard(d / row[0][:2] / row[0])
    except Exception:
        pass

def _orig_restore(path):
    """Devuelve la foto a su original. Lo que se le haya hecho DESPUES de
    editarla y no es de la edicion (GPS, fecha, estrellas, marca de reeditar)
    se conserva."""
    info = _orig_get(path)
    if not info:
        raise Exception("esta foto no tiene original guardado")
    if not info["blob"].is_file():
        raise Exception("falta el archivo del original en el almacen")
    tmp = path.with_name("." + path.name + ".restore_tmp" + path.suffix)
    try:
        shutil.copy2(str(info["blob"]), str(tmp))
        subprocess.run(
            ["exiftool", "-P", "-overwrite_original", "-TagsFromFile", str(path),
             "-gps:all", "-xmp:gps*", "-DateTimeOriginal", "-CreateDate", "-ModifyDate",
             "-OffsetTime*", "-XMP:Rating", "-XMP:Label", "-XMP:DateCreated", str(tmp)],
            capture_output=True, text=True, timeout=60)
        os.replace(str(tmp), str(path))
    except Exception:
        _discard(tmp)
        raise
    _orig_drop(path)
    _trigger_reindex(path)
    _evict_thumb_cache(path)
    _index_stale(path)

@app.route("/api/original")
def original_info():
    path = _resolve_path(request.args.get("path", ""))
    if path is None or not path.is_file():
        return jsonify({"error": "la foto no existe"}), 404
    info = _orig_get(path)
    if not info:
        return jsonify({"has": False})
    return jsonify({"has": True, "size": info["size"], "saved_at": info["saved_at"],
                    "edits": len(info["history"]), "history": info["history"]})

@app.route("/api/original/restore", methods=["POST"])
def original_restore():
    data = request.json or {}
    path = _resolve_path(data.get("path", ""))
    if path is None or not path.is_file():
        return jsonify({"error": "la foto no existe"}), 404
    try:
        _orig_restore(path)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


def _unique_target(dest_dir, name):
    """Nombre libre dentro de dest_dir, anadiendo un sufijo si hace falta."""
    candidate = dest_dir / name
    stem, ext = os.path.splitext(name)
    n = 2
    while candidate.exists():
        candidate = dest_dir / (stem + "_" + str(n) + ext)
        n += 1
    return candidate

# =============================================================================
# INDICE DE METADATOS
# Leer el GPS de cada foto con ExifTool es proporcional al numero de archivos
# (y un RAW tarda bastante en abrirse), asi que el mapa y el filtro "sin GPS"
# se sirven de un indice en SQLite que se mantiene en segundo plano: cada foto
# se lee UNA vez, y solo se vuelve a leer si cambia su fecha o su tamano.
# El indice es una cache: si se borra, se reconstruye solo.
# =============================================================================

INDEX_FILE = SETTINGS_DIR + "/index.db"
INDEX_BATCH = 150          # fotos por llamada a ExifTool
INDEX_INTERVAL = 900       # repaso periodico del arbol (segundos)

_index_conn = None
_index_lock = threading.Lock()
# SQLite admite muchos lectores pero un solo escritor: las escrituras se
# serializan aqui para no chocar con el repaso de fondo ("database is locked")
_index_write = threading.Lock()
_index_state = {"scanning": False, "done": 0, "total": 0, "root": "", "at": 0}

def _index_db():
    """Una sola conexion compartida. Flask crea un HILO POR PETICION, asi que
    una conexion por hilo significaba abrir la base en cada peticion."""
    global _index_conn
    conn = _index_conn
    if conn is None:
        conn = sqlite3.connect(INDEX_FILE, timeout=60, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=60000")
            conn.execute("PRAGMA journal_mode=WAL")   # lecturas mientras se escribe
            conn.execute("PRAGMA synchronous=NORMAL")
            # Las consultas por carpeta leen rangos enteros del indice: con la
            # base mapeada en memoria y una cache de 16 MB no van al disco
            conn.execute("PRAGMA mmap_size=268435456")
            conn.execute("PRAGMA cache_size=-16000")
            conn.execute("PRAGMA temp_store=MEMORY")
        except sqlite3.Error:
            pass                                     # WAL es una mejora, no un requisito
        with _index_write:
            conn.execute("""CREATE TABLE IF NOT EXISTS photos (
                path TEXT PRIMARY KEY,
                mtime INTEGER, size INTEGER,
                lat REAL, lon REAL, date TEXT,
                blur TEXT, rating INTEGER, redo INTEGER, lens TEXT, colors TEXT)""")
            try:
                # Bases de datos de versiones anteriores: se les anade la
                # columna y el proximo repaso la va rellenando.
                conn.execute("ALTER TABLE photos ADD COLUMN blur TEXT")
            except sqlite3.OperationalError:
                pass                                 # ya la tiene
            try:
                conn.execute("ALTER TABLE photos ADD COLUMN rating INTEGER")
            except sqlite3.OperationalError:
                pass                                 # ya la tiene
            try:
                # La marca "para reeditar" nace con esta version: ninguna foto
                # la tiene todavia, asi que no hace falta releer el indice
                conn.execute("ALTER TABLE photos ADD COLUMN redo INTEGER")
            except sqlite3.OperationalError:
                pass                                 # ya la tiene
            try:
                # El objetivo llega despues: las fotos ya indexadas lo tienen a
                # NULL ("sin leer") y el repaso las relee solas (ver
                # _index_scan); "" es "leida, y no dice que objetivo lleva"
                conn.execute("ALTER TABLE photos ADD COLUMN lens TEXT")
            except sqlite3.OperationalError:
                pass                                 # ya la tiene
            try:
                # Los colores, igual que el objetivo: NULL es "sin leer"
                conn.execute("ALTER TABLE photos ADD COLUMN colors TEXT")
            except sqlite3.OperationalError:
                pass                                 # ya la tiene
            # Nombres de lugar ya consultados: Nominatim obliga a esperar un
            # segundo entre peticiones, asi que conviene no repetirlas nunca
            conn.execute("""CREATE TABLE IF NOT EXISTS places (
                key TEXT PRIMARY KEY, name TEXT, at INTEGER)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY, value TEXT)""")
            conn.commit()
        _index_migrate_dates(conn)
        _index_migrate_ratings(conn)
        _index_conn = conn
    return conn

# Cuando cambia la lista de campos de fecha que se leen, las fotos que se
# indexaron con la lista anterior y se quedaron SIN fecha hay que volver a
# leerlas: su archivo no ha cambiado, asi que el repaso normal ni las miraria.
# Se marcan como sucias (mtime = -1) y el siguiente repaso las relee.
DATE_TAGS_VERSION = "2"

def _index_migrate_dates(conn):
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'date_tags'").fetchone()
        if row and row[0] == DATE_TAGS_VERSION:
            return
        with _index_write:
            conn.execute("UPDATE photos SET mtime = -1 WHERE date IS NULL OR date = ''")
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('date_tags', ?)",
                         (DATE_TAGS_VERSION,))
            conn.commit()
    except sqlite3.Error:
        pass

# Las estrellas llegaron despues que el indice: las fotos ya indexadas tienen
# la columna vacia y su archivo no ha cambiado, asi que el repaso normal ni las
# miraria. Se marcan sucias UNA sola vez y el siguiente repaso las relee (con
# ellas se recupera tambien lo que ya estuviera puntuado en Lightroom o Windows).
RATING_TAGS_VERSION = "1"

def _index_migrate_ratings(conn):
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'rating_tags'").fetchone()
        if row and row[0] == RATING_TAGS_VERSION:
            return
        with _index_write:
            conn.execute("UPDATE photos SET mtime = -1")
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rating_tags', ?)",
                         (RATING_TAGS_VERSION,))
            conn.commit()
    except sqlite3.Error:
        pass

def _index_range(base):
    """Limites para consultar por prefijo de ruta sin usar LIKE (una ruta puede
    llevar % o _, que en LIKE son comodines)."""
    prefix = str(base).rstrip("/") + "/"
    return prefix, prefix + "\uffff"

def _index_walk(base):
    """Fotos del arbol con su fecha y tamano, saltando ocultas y del sistema."""
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and not d.startswith("@")]
        for fn in filenames:
            if fn.startswith(".") or fn.startswith("@"):
                continue
            if os.path.splitext(fn)[1].lower() not in SUPPORTED_EXTS:
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            yield full, int(st.st_mtime), st.st_size

# =============================================================================
# LA MINIATURA DIMINUTA (el truco de Google Photos)
# Una rejilla llena de huecos grises PARECE lenta aunque no lo sea. Lo que hace
# que Google Photos parezca instantaneo no es que sus miniaturas vuelen: es que
# nunca ensena un hueco. Manda, dentro del propio listado, una version de 16 px
# de cada foto -142 bytes- que el navegador pinta borrosa al instante, y encima
# de ella va apareciendo la miniatura de verdad.
#
# Aqui sale practicamente gratis porque casi todas las fotos de camara o movil
# llevan YA una miniatura de 160x120 incrustada en su EXIF, y el repaso del
# indice recorre todos los archivos con ExifTool de todas formas: pedirsela en
# la misma llamada cuesta un 5% mas (0,208 s -> 0,218 s por cada 80 fotos) y
# encogerla a 16 px, 0,3 ms. Las fotos que no la traen (escaneos, PNG, algunas
# ya editadas) la consiguen igual la primera vez que se genera su miniatura.
# =============================================================================

LQIP_PX = 16                # lado mayor de la version diminuta
LQIP_QUALITY = 55
LQIP_LISTADO_MAX = 1500     # cuantas viajan en un listado

def _lqip(img):
    """Version de 16 px en WebP, lista para incrustar en el listado."""
    try:
        tiny = _downscaled(img, (LQIP_PX, LQIP_PX))
        if tiny.mode not in ("RGB", "L"):
            tiny = tiny.convert("RGB")
        buf = io.BytesIO()
        tiny.save(buf, format="WEBP", quality=LQIP_QUALITY, method=6)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None

def _lqip_from_bytes(data):
    """Lo mismo, a partir de la miniatura incrustada que devuelve ExifTool."""
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            return _lqip(img)
    except Exception:
        return None

# =============================================================================
# LOS COLORES DOMINANTES
# Para filtrar por color. Salen de la misma miniatura incrustada que la version
# diminuta (o de la miniatura de la cache si la foto no trae ninguna): cada
# pixel de una copia de 40 px se lleva a uno de doce colores con nombre, y se
# guardan los que ocupan al menos un 5% como "b42w20s12" (letra y porcentaje,
# de mas a menos). Cuesta ~1 ms por foto.
# =============================================================================

COLOR_PX = 40
COLOR_MIN_PCT = 5
# r rojo, o naranja, y amarillo, g verde, c turquesa, b azul, p morado,
# k rosa, n marron/beige, w blanco, s gris, x negro (las mismas en index.html)
COLOR_CODES = "roygcbpknwsx"

def _color_code(h, s, v):
    """Uno de los doce colores para un pixel en HSV de Pillow (0-255 todo)."""
    h, s, v = h * 360 / 255, s / 255, v / 255
    if v < 0.2:
        return "x"
    if s < 0.16 or (s < 0.3 and v < 0.35):
        return "w" if v > 0.8 else ("s" if v > 0.2 else "x")
    if 15 <= h < 45 and (v < 0.55 or s < 0.45):
        return "n"                     # tierra, madera, arena, piel
    if h < 15 or h >= 340:
        return "k" if s < 0.45 and v > 0.7 else "r"
    if h < 45:
        return "o"
    if h < 70:
        return "y"
    if h < 160:
        return "g"
    if h < 195:
        return "c"
    if h < 255:
        return "b"
    if h < 290:
        return "p"
    return "k"

def _colors(img):
    """Colores dominantes de una imagen ya abierta, o "" si no se puede."""
    try:
        small = _downscaled(img, (COLOR_PX, COLOR_PX)).convert("RGB")
        # Las miniaturas EXIF son 4:3 y la foto suele ser 3:2: vienen con
        # franjas negras arriba y abajo que no son de la foto
        bbox = small.convert("L").point(lambda p: 255 if p > 10 else 0).getbbox()
        if bbox and bbox != (0, 0) + small.size:
            small = small.crop(bbox)
        counts = {}
        for hsv in small.convert("HSV").getdata():
            c = _color_code(*hsv)
            counts[c] = counts.get(c, 0) + 1
        total = sum(counts.values())
        if not total:
            return ""
        pct = sorted(((round(n * 100 / total), c) for c, n in counts.items()), reverse=True)
        return "".join("%s%d" % (c, p) for p, c in pct if p >= COLOR_MIN_PCT)
    except Exception:
        return ""

def _colors_from_bytes(data):
    if not data:
        return ""
    try:
        with Image.open(io.BytesIO(data)) as img:
            return _colors(img)
    except Exception:
        return ""

def _colors_from_cache(path):
    """Para las fotos sin miniatura incrustada: la que ya este en la cache."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return ""
    for fmt in ("WEBP", "JPEG"):
        name = _thumb_cache_name(path, mtime, fmt)
        if os.path.exists(name):
            try:
                with Image.open(name) as img:
                    return _colors(img)
            except Exception:
                pass
    return ""

def _index_read_batch(paths):
    """Lee un lote con UNA sola llamada a ExifTool."""
    # -fast2 corta la lectura en cuanto tiene los metadatos: en un RAW o un PNG
    # grande evita leerse el archivo entero. -b devuelve la miniatura
    # incrustada en base64 dentro del mismo JSON.
    # Las fechas se piden CON grupo (ver PHOTO_DATE_TAGS): una foto de un editor
    # puede no tener DateTimeOriginal y aun asi tener fecha. Lo demas se lee en
    # la misma llamada, que no cuesta mas.
    cmd = ["exiftool", "-fast2", "-json", "-n", "-q", "-q", "-b",
           "-ThumbnailImage",
           "-GPSLatitude", "-GPSLongitude", "-SourceFile"] \
          + RATING_ARGS + REDO_ARGS + LENS_ARGS + PHOTO_DATE_ARGS + paths
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        items = json.loads(result.stdout) if result.stdout.strip() else []
    except Exception:
        items = []
    read = {}
    for item in items:
        src = item.get("SourceFile")
        if not src:
            continue
        # Con -G0 las coordenadas llegan por duplicado: EXIF:GPSLatitude viene
        # SIN signo (el hemisferio va aparte, en GPSLatitudeRef) y la de
        # Composite ya viene con el signo puesto. Hay que quedarse con esa.
        lat, lon = _gps_value(item, "GPSLatitude"), _gps_value(item, "GPSLongitude")
        try:
            lat = float(lat) if lat is not None else None
            lon = float(lon) if lon is not None else None
        except (TypeError, ValueError):
            lat = lon = None
        crudo = _tag_value(item, "ThumbnailImage") or ""
        if crudo.startswith("base64:"):
            try:
                crudo = base64.b64decode(crudo[7:])
            except Exception:
                crudo = b""
        else:
            crudo = b""
        full = os.path.abspath(src)
        read[full] = (lat, lon, _resolve_photo_date(item)[0],
                      _lqip_from_bytes(crudo), _rating_value(item),
                      _redo_value(item), _lens_value(item),
                      _colors_from_bytes(crudo) or _colors_from_cache(full))
    return read

def _index_scan(base):
    """Pone al dia el indice de un arbol: solo lee lo nuevo o lo que cambio."""
    conn = _index_db()
    lo, hi = _index_range(base)

    current = {}
    for full, mtime, size in _index_walk(base):
        current[full] = (mtime, size)

    known, sin_objetivo = {}, set()
    for path, mtime, size, lens, colors in conn.execute(
            "SELECT path, mtime, size, lens, colors FROM photos WHERE path >= ? AND path < ?", (lo, hi)):
        known[path] = (mtime, size)
        # Sin objetivo o sin colores leidos: indexadas antes de que se leyeran
        if lens is None or colors is None:
            sin_objetivo.add(path)

    # Ojo: no basta con "no estaba en el recorrido". Una foto copiada mientras
    # se recorria el arbol no aparece en esa foto fija, y borrarla la sacaria
    # del indice hasta el siguiente repaso. Se comprueba en disco.
    gone = [p for p in known if p not in current and not os.path.exists(p)]
    if gone:
        with _index_write:
            conn.executemany("DELETE FROM photos WHERE path = ?", [(p,) for p in gone])
            conn.commit()

    # Tambien las que se indexaron antes de que se leyera el objetivo: su
    # archivo no ha cambiado, pero hay que leerlo una vez. Asi no hace falta
    # marcarlas sucias, que dejaria la rejilla sin fechas hasta el repaso.
    todo = [p for p, v in sorted(current.items())
            if known.get(p) != v or p in sin_objetivo]
    _index_state.update(total=len(todo), done=0, root=str(base))
    for i in range(0, len(todo), INDEX_BATCH):
        batch = todo[i:i + INDEX_BATCH]
        read = _index_read_batch(batch)
        rows = []
        for path in batch:
            lat, lon, date, blur, rating, redo, lens, colors = read.get(
                path, (None, None, "", None, None, 0, "", ""))
            mtime, size = current[path]
            rows.append((path, mtime, size, lat, lon, date, blur, rating, redo, lens, colors))
        with _index_write:
            conn.executemany(
                "INSERT OR REPLACE INTO photos "
                "(path, mtime, size, lat, lon, date, blur, rating, redo, lens, colors) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
        _index_state["done"] += len(batch)
        # Un respiro entre lotes: el repaso es de fondo y no debe comerse el
        # disco mientras se esta trabajando con las fotos
        time.sleep(0.15)
    _index_state["at"] = int(time.time())

def _index_worker(base):
    try:
        _index_scan(Path(base))
        _blur_flush()
        _cache_sweep()
    except Exception as e:
        print("Index error:", str(e))
    finally:
        _index_state["scanning"] = False

INDEX_MIN_GAP = 60         # segundos entre repasos del mismo arbol

def _index_request(base, force=False):
    """Lanza un repaso en segundo plano si no hay otro en marcha. Recorrer el
    arbol cuesta E/S en el NAS, asi que no se repite si acaba de hacerse."""
    with _index_lock:
        if _index_state["scanning"]:
            return False
        if (not force and _index_state["at"]
                and time.time() - _index_state["at"] < INDEX_MIN_GAP
                and _index_state["root"] == str(base)):
            return False
        _index_state["scanning"] = True
    threading.Thread(target=_index_worker, args=(str(base),), daemon=True).start()
    return True

# Al cambiar de carpeta de trabajo (un favorito) el repaso esperaba a la vez
# que el listado que el usuario esta mirando: los dos recorriendo el mismo
# arbol en el NAS. Se deja para unos segundos despues y, si mientras tanto se
# cambia otra vez, solo se repasa la ultima.
INDEX_AL_CAMBIAR = 4.0
_index_diferido = [0]
_index_pendiente = [True]       # hay un repaso apuntado que aun no ha empezado
                                # (al arrancar, el de _index_background)

def _index_ocupado():
    return _index_state["scanning"] or _index_pendiente[0]

def _index_request_later(espera=INDEX_AL_CAMBIAR):
    _index_diferido[0] += 1
    _index_pendiente[0] = True
    gen = _index_diferido[0]
    def lanzar():
        if gen == _index_diferido[0]:
            _index_request(_work_root())
            _index_pendiente[0] = False
    t = threading.Timer(espera, lanzar)
    t.daemon = True
    t.start()

def _index_photos(base):
    """Fotos CON coordenadas bajo base, tal como las conoce el indice."""
    lo, hi = _index_range(base)
    return _index_db().execute(
        "SELECT path, lat, lon, date, mtime, rating, redo, lens, colors FROM photos "
        "WHERE path >= ? AND path < ? AND lat IS NOT NULL AND lon IS NOT NULL",
        (lo, hi)).fetchall()

def _index_dates(folder, children=False):
    """Lo que el indice sabe de las fotos de una carpeta: la fecha de los
    metadatos y la miniatura diminuta, con la fecha y el tamano del archivo
    para poder comprobar que sigue al dia. Si una fila guarda algo que no es
    una fecha se descarta y se marca para releer: asi una fila envenenada no se
    queda para siempre."""
    out, sucias = {}, []
    try:
        lo, hi = _index_range(folder)
        # children: solo las fotos de la carpeta, no las de todo el subarbol
        # (en la raiz de la biblioteca serian todas las filas del indice)
        sql = ("SELECT path, mtime, size, date, blur, rating, redo, lens, colors FROM photos "
               "WHERE path >= ? AND path < ?")
        args = (lo, hi)
        if children:
            sql += " AND instr(substr(path, ?), '/') = 0"
            args = (lo, hi, len(lo) + 1)
        for path, mtime, size, date, blur, rating, redo, lens, colors in _index_db().execute(sql, args).fetchall():
            if date and not _clean_date(date):
                sucias.append(path)
                continue
            out[path] = (mtime, size, date or "", blur, _clamp_rating(rating) or 0,
                         1 if redo else 0, lens or "", colors or "")
    except Exception:
        pass
    for path in sucias:
        _index_stale(path)
    return out

# Un commit por foto sale mas caro que generar la propia miniatura diminuta,
# sobre todo con el pre-generado y el repaso del indice escribiendo a la vez
# (comparten el mismo cerrojo de escritura). Se acumulan y se guardan en lotes;
# si se pierde alguno al reiniciar no pasa nada, se vuelve a calcular.
BLUR_BATCH = 32
_blur_pend = []
_blur_pend_lock = threading.Lock()

def _index_set_blur(path, blur, colors=""):
    """Apunta la miniatura diminuta de una foto que no la traia incrustada, y
    sus colores si el indice aun no los tenia."""
    if not blur:
        return
    with _blur_pend_lock:
        _blur_pend.append((blur, colors or "", str(path)))
        lleno = len(_blur_pend) >= BLUR_BATCH
    if lleno:
        _blur_flush()

def _blur_flush():
    with _blur_pend_lock:
        if not _blur_pend:
            return
        lote = list(_blur_pend)
        del _blur_pend[:]
    try:
        conn = _index_db()
        with _index_write:
            conn.executemany(
                "UPDATE photos SET blur = ?, colors = CASE WHEN colors IS NULL "
                "OR colors = '' THEN ? ELSE colors END WHERE path = ?", lote)
            conn.commit()
    except Exception:
        pass

def _index_without_gps(base):
    """Fotos que el indice sabe que NO tienen coordenadas."""
    lo, hi = _index_range(base)
    return _index_db().execute(
        "SELECT path, mtime, date, rating, redo, lens, colors FROM photos "
        "WHERE path >= ? AND path < ? AND lat IS NULL", (lo, hi)).fetchall()

# ~1,1 km: el nombre que devuelve Nominatim a este nivel de zoom es el del
# pueblo o barrio, asi que afinar mas solo multiplica las consultas
PLACE_PRECISION = 2

def _place_key(lat, lon):
    return "%.*f,%.*f" % (PLACE_PRECISION, lat, PLACE_PRECISION, lon)

def _place_cached(key):
    try:
        row = _index_db().execute("SELECT name FROM places WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    except Exception:
        return None

def _place_store(key, name):
    try:
        conn = _index_db()
        with _index_write:
            conn.execute("INSERT OR REPLACE INTO places (key, name, at) VALUES (?,?,?)",
                         (key, name, int(time.time())))
            conn.commit()
    except Exception:
        pass

def _index_get(path):
    """Lo que el indice sabe de una foto, SOLO si sigue al dia (misma fecha y
    tamano). Evita lanzar ExifTool para algo que ya se leyo una vez."""
    try:
        st = os.stat(str(path))
        row = _index_db().execute(
            "SELECT mtime, size, lat, lon, date FROM photos WHERE path = ?",
            (str(path),)).fetchone()
        if not row or row[0] != int(st.st_mtime) or row[1] != st.st_size:
            return None
        return {"lat": row[2], "lon": row[3], "date": row[4] or "",
                "file_mtime": int(st.st_mtime)}
    except Exception:
        return None

def _index_count(base):
    lo, hi = _index_range(base)
    return _index_db().execute(
        "SELECT COUNT(*) FROM photos WHERE path >= ? AND path < ?", (lo, hi)).fetchone()[0]

# ── Mantener el indice al dia cuando la app toca los archivos ───────────────
def _index_set_gps(path, lat, lon):
    """Tras escribir GPS ya sabemos las coordenadas: no hace falta releerlas."""
    try:
        st = os.stat(str(path))
        conn = _index_db()
        with _index_write:
            conn.execute(
                "INSERT INTO photos (path, mtime, size, lat, lon, date) VALUES (?,?,?,?,?,"
                "COALESCE((SELECT date FROM photos WHERE path = ?), '')) "
                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, "
                "lat=excluded.lat, lon=excluded.lon",
                (str(path), int(st.st_mtime), st.st_size, lat, lon, str(path)))
            conn.commit()
    except Exception:
        pass

def _index_set_date(path, exif_date):
    """Tras fijar una fecha concreta ya la conocemos: se anota en el indice en
    vez de marcar la foto para releerla."""
    try:
        st = os.stat(str(path))
        conn = _index_db()
        with _index_write:
            conn.execute(
                "UPDATE photos SET mtime = ?, size = ?, date = ? WHERE path = ?",
                (int(st.st_mtime), st.st_size, exif_date, str(path)))
            conn.commit()
    except Exception:
        pass

def _index_set_rating(path, rating):
    """Tras escribir las estrellas ya las sabemos: se anotan en el indice en vez
    de marcar la foto para releerla. Si la foto todavia no estaba indexada se
    deja marcada para releer (mtime = -1): apuntarla como al dia con el resto de
    campos vacios haria que el repaso no llegase nunca a leerle la fecha."""
    try:
        st = os.stat(str(path))
        conn = _index_db()
        with _index_write:
            cur = conn.execute(
                "UPDATE photos SET mtime = ?, size = ?, rating = ? WHERE path = ?",
                (int(st.st_mtime), st.st_size, int(rating), str(path)))
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT OR REPLACE INTO photos (path, mtime, size, rating) "
                    "VALUES (?, -1, ?, ?)", (str(path), st.st_size, int(rating)))
            conn.commit()
    except Exception:
        pass

def _index_set_redo(path, redo):
    """Como _index_set_rating, pero para la marca "para reeditar"."""
    try:
        st = os.stat(str(path))
        conn = _index_db()
        with _index_write:
            cur = conn.execute(
                "UPDATE photos SET mtime = ?, size = ?, redo = ? WHERE path = ?",
                (int(st.st_mtime), st.st_size, 1 if redo else 0, str(path)))
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT OR REPLACE INTO photos (path, mtime, size, redo) "
                    "VALUES (?, -1, ?, ?)", (str(path), st.st_size, 1 if redo else 0))
            conn.commit()
    except Exception:
        pass

def _index_is_redo(path):
    try:
        row = _index_db().execute("SELECT redo FROM photos WHERE path = ?",
                                  (str(path),)).fetchone()
        return bool(row and row[0])
    except Exception:
        return False

def _index_stale(path):
    """Marca una foto para que el proximo repaso la relea (sin perder lo que ya
    sabemos de ella, que sigue siendo valido para el mapa)."""
    try:
        conn = _index_db()
        with _index_write:
            conn.execute("UPDATE photos SET mtime = -1 WHERE path = ?", (str(path),))
            conn.commit()
    except Exception:
        pass

def _index_forget(path):
    try:
        conn = _index_db()
        with _index_write:
            conn.execute("DELETE FROM photos WHERE path = ?", (str(path),))
            conn.commit()
    except Exception:
        pass
    _faces_forget(path)
    _orig_drop(path)

def _index_move(old, new):
    """Mover o renombrar no cambia los metadatos: basta con mover la fila."""
    try:
        st = os.stat(str(new))
        conn = _index_db()
        with _index_write:
            conn.execute("DELETE FROM photos WHERE path = ?", (str(new),))
            conn.execute("UPDATE photos SET path = ?, mtime = ? WHERE path = ?",
                         (str(new), int(st.st_mtime), str(old)))
            conn.commit()
    except Exception:
        pass
    _faces_move(old, new)
    _orig_move(old, new)

def _index_copy(old, new):
    try:
        st = os.stat(str(new))
        conn = _index_db()
        with _index_write:
            conn.execute(
                "INSERT OR REPLACE INTO photos "
                "(path, mtime, size, lat, lon, date, blur, rating, redo, lens, colors) "
                "SELECT ?, ?, ?, lat, lon, date, blur, rating, redo, lens, colors FROM photos WHERE path = ?",
                (str(new), int(st.st_mtime), st.st_size, str(old)))
            conn.commit()
    except Exception:
        pass
    _faces_copy(old, new)

# =============================================================================
# ROSTROS (preparacion)
# El reconocimiento facial NO corre en el NAS: es caro (un modelo de IA por
# cada foto) y el NAS bastante tiene con servir la galeria. Lo hace un equipo
# Linux que ve las mismas fotos por la red, y Geotagger solo IMPORTA lo que
# ese equipo ha calculado. El intercambio es un unico fichero JSON (puede ir
# comprimido en gzip), formato "geotagger-faces" version 1 (ver FACES.md):
#
#   - El usuario pulsa "Actualizar información de rostros", elige en su equipo
#     el fichero que genero la IA y se sube aqui (/api/faces/import).
#   - Geotagger lo guarda en el indice (tablas faces_photos, faces, persons) y
#     deja una copia "oficial" ya fusionada en <carpeta de trabajo>/.geotagger/
#     faces.json.gz. Esa copia es la que el equipo Linux lee en la siguiente
#     pasada para analizar SOLO lo nuevo o cambiado (compara tamano y fecha de
#     cada foto) y conservar los ids de persona y los nombres puestos aqui.
#
# Las rutas del fichero son relativas a la carpeta de trabajo y con "/", asi
# valen igual en el NAS (/share/...) que en el Linux (/mnt/nas/...).
# Mover, renombrar, copiar o borrar fotos desde Geotagger arrastra sus rostros
# (ver _faces_move & co., llamados desde _index_move & co.).
# =============================================================================

FACES_FORMAT = "geotagger-faces"
FACES_VERSION = 1
FACES_SHARED_DIR = ".geotagger"           # oculta: la galeria y el indice la saltan
FACES_SHARED_FILE = "faces.json.gz"
FACES_UPLOAD_MAX = 1024 * 1024 * 1024     # 1 GB: con embeddings, 100.000 caras ~ 300 MB
FACES_DTYPES = {"float32": 4, "float16": 2}

_faces_ready = False
_faces_lock = threading.Lock()            # una importacion a la vez

def _faces_db():
    """Las tablas de rostros viven en el mismo index.db que el resto."""
    global _faces_ready
    conn = _index_db()
    if not _faces_ready:
        with _index_write:
            conn.execute("""CREATE TABLE IF NOT EXISTS faces_photos (
                path TEXT PRIMARY KEY,
                size INTEGER, mtime INTEGER,
                width INTEGER, height INTEGER,
                analyzed_at TEXT)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS faces (
                id TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                x REAL, y REAL, w REAL, h REAL,
                score REAL,
                person TEXT,
                embedding BLOB)""")
            conn.execute("CREATE INDEX IF NOT EXISTS faces_path ON faces(path)")
            conn.execute("CREATE INDEX IF NOT EXISTS faces_person ON faces(person)")
            # name_local = 1: nombre puesto en Geotagger; una importacion no lo pisa
            conn.execute("""CREATE TABLE IF NOT EXISTS persons (
                id TEXT PRIMARY KEY,
                name TEXT,
                cover TEXT,
                name_local INTEGER DEFAULT 0)""")
            conn.commit()
        _faces_ready = True
    return conn

def _faces_meta_get(key, default=None):
    row = _faces_db().execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return default

def _faces_meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                 (key, json.dumps(value)))

def _faces_shared_path(root=None):
    return (root or _work_root()) / FACES_SHARED_DIR / FACES_SHARED_FILE

def _faces_rel(abs_path, root):
    """Ruta relativa a la carpeta de trabajo, con "/", o None si cae fuera."""
    try:
        return Path(abs_path).relative_to(root).as_posix()
    except ValueError:
        return None

def _faces_box(raw):
    """[x, y, w, h] normalizados 0..1 sobre la foto tal y como se VE (ya
    aplicada la orientacion EXIF). Devuelve None si no es valido."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x, y, w, h = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
        return None
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    return (x, y, min(w, 1.0 - x), min(h, 1.0 - y))

def _faces_embedding(raw, nbytes):
    if not raw or not isinstance(raw, str):
        return None
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception:
        return None
    if nbytes and len(blob) != nbytes:
        return None
    return blob

def _faces_read_upload(stream):
    """Vuelca la subida a un temporal (sin cargarla en memoria dos veces) y
    devuelve el JSON. Acepta el fichero tal cual o comprimido con gzip."""
    import gzip
    Path(TMP_DIR).mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="faces_", suffix=".upload", dir=TMP_DIR)
    try:
        total = 0
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > FACES_UPLOAD_MAX:
                    raise ValueError("el fichero pasa de %d MB" % (FACES_UPLOAD_MAX // 2**20))
                out.write(chunk)
        with open(tmp, "rb") as f:
            gz = f.read(2) == b"\x1f\x8b"
        opener = gzip.open if gz else open
        with opener(tmp, "rt", encoding="utf-8") as f:
            return json.load(f)
    finally:
        _discard(tmp)

def _faces_import(data, root):
    """Fusiona un fichero geotagger-faces en el indice. Devuelve un resumen."""
    if not isinstance(data, dict) or data.get("format") != FACES_FORMAT:
        raise ValueError("no es un fichero de rostros de Geotagger (format != %s)" % FACES_FORMAT)
    try:
        version = int(data.get("version", 0))
    except (TypeError, ValueError):
        version = 0
    if version < 1 or version > FACES_VERSION:
        raise ValueError("version %r no soportada (esta app lee hasta la %d)"
                         % (data.get("version"), FACES_VERSION))
    full = data.get("mode") == "full"
    emb = data.get("embedding") or {}
    dim = int(emb.get("dim") or 0) if isinstance(emb, dict) else 0
    dtype = emb.get("dtype", "float32") if isinstance(emb, dict) else "float32"
    nbytes = dim * FACES_DTYPES.get(dtype, 0) if dim else 0

    photos = data.get("photos") or []
    persons = data.get("persons") or []
    if not isinstance(photos, list) or not isinstance(persons, list):
        raise ValueError("'photos' y 'persons' tienen que ser listas")

    summary = {"photos": 0, "faces": 0, "persons": 0, "missing": 0,
               "invalid": 0, "removed": 0, "missing_examples": []}
    seen = set()
    conn = _faces_db()
    with _index_write:
        try:
            # Antes que las caras: los ids de persona a los que apuntan
            for p in persons:
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                pid = str(p["id"])
                name = (str(p.get("name")).strip() or None) if p.get("name") else None
                cover = str(p["cover"]) if p.get("cover") else None
                conn.execute("INSERT OR IGNORE INTO persons (id) VALUES (?)", (pid,))
                # El nombre puesto aqui manda; el del fichero solo rellena
                conn.execute("UPDATE persons SET name = COALESCE(?, name) "
                             "WHERE id = ? AND COALESCE(name_local, 0) = 0", (name, pid))
                if cover:
                    conn.execute("UPDATE persons SET cover = ? WHERE id = ?", (cover, pid))
                summary["persons"] += 1

            for ph in photos:
                rel = ph.get("path") if isinstance(ph, dict) else None
                if not rel or not isinstance(rel, str):
                    summary["invalid"] += 1
                    continue
                rel = rel.replace("\\", "/").strip("/")
                abs_p = _resolve_path(rel, root)
                if abs_p is None or abs_p.name.startswith((".", "@")):
                    summary["invalid"] += 1
                    continue
                if not abs_p.is_file():
                    # La foto ya no esta (o el Linux miraba otra carpeta): no
                    # se guarda, y se avisa con unos ejemplos
                    summary["missing"] += 1
                    if len(summary["missing_examples"]) < 5:
                        summary["missing_examples"].append(rel)
                    continue
                key = str(abs_p)
                seen.add(key)
                conn.execute("DELETE FROM faces WHERE path = ?", (key,))
                conn.execute(
                    "INSERT OR REPLACE INTO faces_photos "
                    "(path, size, mtime, width, height, analyzed_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (key, ph.get("size"), ph.get("mtime"), ph.get("width"), ph.get("height"),
                     ph.get("analyzed_at") or data.get("generated_at")))
                summary["photos"] += 1
                for i, fc in enumerate(ph.get("faces") or []):
                    if not isinstance(fc, dict):
                        continue
                    box = _faces_box(fc.get("box"))
                    if box is None:
                        summary["invalid"] += 1
                        continue
                    fid = str(fc.get("id") or hashlib.sha1(
                        ("%s#%d" % (rel, i)).encode()).hexdigest()[:16])
                    person = str(fc["person"]) if fc.get("person") else None
                    if person:
                        conn.execute("INSERT OR IGNORE INTO persons (id) VALUES (?)", (person,))
                    try:
                        score = float(fc.get("score")) if fc.get("score") is not None else None
                    except (TypeError, ValueError):
                        score = None
                    conn.execute(
                        "INSERT OR REPLACE INTO faces "
                        "(id, path, x, y, w, h, score, person, embedding) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (fid, key) + box + (score, person,
                                            _faces_embedding(fc.get("embedding"), nbytes)))
                    summary["faces"] += 1

            if full:
                # Pasada completa: lo que no viene en el fichero ya no existe
                like = _faces_like(root)
                old = [r[0] for r in conn.execute(
                    "SELECT path FROM faces_photos WHERE path LIKE ? ESCAPE '\\'", (like,))]
                for pth in old:
                    if pth not in seen:
                        conn.execute("DELETE FROM faces WHERE path = ?", (pth,))
                        conn.execute("DELETE FROM faces_photos WHERE path = ?", (pth,))
                        summary["removed"] += 1
                # Personas sin ninguna cara y sin nombre puesto aqui
                conn.execute("DELETE FROM persons WHERE COALESCE(name_local, 0) = 0 "
                             "AND id NOT IN (SELECT DISTINCT person FROM faces "
                             "WHERE person IS NOT NULL)")

            if dim:
                _faces_meta_set(conn, "faces_embedding", {"dim": dim, "dtype": dtype,
                                "metric": emb.get("metric", "cosine"),
                                "model": (data.get("generator") or {}).get("model")})
            _faces_meta_set(conn, "faces_last_import", {
                "at": int(time.time()),
                "generated_at": data.get("generated_at"),
                "generator": data.get("generator"),
                "mode": "full" if full else "incremental",
                "summary": {k: v for k, v in summary.items() if k != "missing_examples"},
            })
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return summary

def _faces_export(dest, root):
    """Escribe el estado fusionado (formato geotagger-faces, mode=full) en
    'dest', comprimido. Va foto a foto para no montar todo en memoria."""
    import gzip
    conn = _faces_db()
    emb = _faces_meta_get("faces_embedding") or {}
    last = _faces_meta_get("faces_last_import") or {}
    like = _faces_like(root)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name("." + dest.name + ".tmp")
    with gzip.open(str(tmp), "wt", encoding="utf-8", compresslevel=6) as out:
        head = {
            "format": FACES_FORMAT,
            "version": FACES_VERSION,
            "mode": "full",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "generator": {"name": "geotagger", "role": "merged-state",
                          "source": last.get("generator")},
            "root": _work_root_rel(),
            "embedding": emb,
        }
        out.write(json.dumps(head, ensure_ascii=False)[:-1])
        out.write(', "persons": ')
        people = [{"id": r[0], "name": r[1], "cover": r[2], "name_local": bool(r[3])}
                  for r in conn.execute("SELECT id, name, cover, name_local FROM persons ORDER BY id")]
        out.write(json.dumps(people, ensure_ascii=False))
        out.write(', "photos": [')
        first = True
        for path, size, mtime, width, height, at in conn.execute(
                "SELECT path, size, mtime, width, height, analyzed_at FROM faces_photos "
                "WHERE path LIKE ? ESCAPE '\\' ORDER BY path", (like,)).fetchall():
            rel = _faces_rel(path, root)
            if rel is None:
                continue
            faces = []
            for fid, x, y, w, h, score, person, blob in conn.execute(
                    "SELECT id, x, y, w, h, score, person, embedding FROM faces "
                    "WHERE path = ? ORDER BY id", (path,)):
                fc = {"id": fid, "box": [round(x, 6), round(y, 6), round(w, 6), round(h, 6)],
                      "score": score, "person": person}
                if blob:
                    fc["embedding"] = base64.b64encode(blob).decode("ascii")
                faces.append(fc)
            out.write(("" if first else ",") + json.dumps(
                {"path": rel, "size": size, "mtime": mtime, "width": width, "height": height,
                 "analyzed_at": at, "faces": faces}, ensure_ascii=False))
            first = False
        out.write("]}")
    os.replace(str(tmp), str(dest))
    return dest

# Mantener los rostros pegados a su foto cuando Geotagger la mueve o borra
def _faces_move(old, new):
    try:
        conn = _faces_db()
        with _index_write:
            conn.execute("DELETE FROM faces WHERE path = ?", (str(new),))
            conn.execute("DELETE FROM faces_photos WHERE path = ?", (str(new),))
            conn.execute("UPDATE faces_photos SET path = ? WHERE path = ?", (str(new), str(old)))
            conn.execute("UPDATE faces SET path = ? WHERE path = ?", (str(new), str(old)))
            conn.commit()
    except Exception:
        pass

def _faces_copy(old, new):
    try:
        conn = _faces_db()
        with _index_write:
            conn.execute(
                "INSERT OR REPLACE INTO faces_photos (path, size, mtime, width, height, analyzed_at) "
                "SELECT ?, size, mtime, width, height, analyzed_at FROM faces_photos WHERE path = ?",
                (str(new), str(old)))
            rows = conn.execute("SELECT id, x, y, w, h, score, person, embedding FROM faces "
                                "WHERE path = ?", (str(old),)).fetchall()
            for r in rows:
                # Copia nueva = caras nuevas: id distinto, misma persona
                fid = hashlib.sha1((str(new) + "#" + r[0]).encode()).hexdigest()[:16]
                conn.execute("INSERT OR REPLACE INTO faces "
                             "(id, path, x, y, w, h, score, person, embedding) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (fid, str(new)) + tuple(r[1:]))
            conn.commit()
    except Exception:
        pass

def _faces_forget(path):
    try:
        conn = _faces_db()
        with _index_write:
            conn.execute("DELETE FROM faces WHERE path = ?", (str(path),))
            conn.execute("DELETE FROM faces_photos WHERE path = ?", (str(path),))
            conn.commit()
    except Exception:
        pass

def _index_background():
    """Repaso periodico de la carpeta de trabajo, mas uno al arrancar."""
    time.sleep(3)
    while True:
        try:
            root = _work_root()
            if root.is_dir():
                _index_request(root)
        except Exception:
            pass
        _index_pendiente[0] = False
        time.sleep(INDEX_INTERVAL)

threading.Thread(target=_index_background, daemon=True).start()

# Reparacion UNICA de las miniaturas hechas con un "gain map" HDR (gris) en vez
# de la vista previa del MPF (ver _mpf_preview). Se recorren los JPEG del indice
# con miniatura en cache; si llevan un MPF cuya segunda imagen NO es una
# miniatura, se borran sus miniaturas y su version diminuta para que se rehagan
# bien. Solo lee cabeceras, va de fondo y se aparta cuando el usuario pide algo.
MPF_FIX_VERSION = "1"

def _mpf_fix_background():
    time.sleep(20)
    try:
        conn = _index_db()
        row = conn.execute("SELECT value FROM meta WHERE key = 'mpf_thumbs'").fetchone()
        if row and row[0] == MPF_FIX_VERSION:
            return
        paths = [p for (p,) in conn.execute(
            "SELECT path FROM photos WHERE lower(path) LIKE '%.jpg' OR lower(path) LIKE '%.jpeg'").fetchall()]
    except Exception:
        return
    malas = 0
    for p in paths:
        while not _usuario_quieto(PREFETCH_MARGEN):
            time.sleep(PREFETCH_PAUSA)
        try:
            mtime = os.path.getmtime(p)
            hechas = [f for f in (_thumb_cache_name(p, mtime, "WEBP"), _thumb_cache_name(p, mtime, "JPEG"))
                      if os.path.exists(f)]
            if not hechas:
                continue
            with Image.open(p) as im:
                mala = getattr(im, "n_frames", 1) >= 2 and not _mpf_has_preview(im)
            if not mala:
                continue
            for f in hechas:
                os.unlink(f)
            with _index_write:
                conn.execute("UPDATE photos SET blur = NULL WHERE path = ?", (p,))
            malas += 1
        except Exception:
            continue
    try:
        with _index_write:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('mpf_thumbs', ?)", (MPF_FIX_VERSION,))
            conn.commit()
    except sqlite3.Error:
        pass
    if malas:
        print("Miniaturas rehechas (gain map HDR en vez de vista previa): %d" % malas)

threading.Thread(target=_mpf_fix_background, daemon=True).start()

def _reverse_geocode(lat, lon):
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 14, "addressdetails": 1},
            headers={
                "User-Agent": "GeoTagger-QNAP/1.0 (personal photo tagger)",
                "Accept": "application/json",
                "Accept-Language": "es,en"
            },
            timeout=10
        )
        if r.status_code != 200 or not r.text.strip():
            return None
        data = r.json()
        addr = data.get("address", {})
        for key in ["village", "town", "city", "hamlet", "suburb", "municipality", "county", "state"]:
            if addr.get(key):
                return addr[key]
        dn = data.get("display_name", "")
        if dn:
            return dn.split(",")[0]
    except Exception as e:
        print("Reverse geocode error:", str(e))
    return None

def _thumb_cache_name(abs_path, mtime, fmt):
    """Ruta de cache (cadena) sin tocar el disco: mtime en segundos (float).
    Sirve para mirar miles de fotos de golpe sin un stat por cada una."""
    key = _cache_key(abs_path)
    stamp = hashlib.md5((str(int(mtime * 1000)) + fmt).encode()).hexdigest()[:12]
    ext = ".webp" if "WEBP" in fmt else ".jpg"
    return os.path.join(THUMB_CACHE_DIR, key[:2], key[:16] + "_" + stamp + ext)

def _thumb_cache_path(abs_path, fmt="JPEG"):
    """Nombre estable a partir de ruta + fecha + formato. El prefijo depende
    SOLO de la ruta, para poder borrar todas las versiones de una foto."""
    try:
        mtime = os.path.getmtime(abs_path)
    except Exception:
        mtime = 0
    p = Path(_thumb_cache_name(abs_path, mtime, fmt))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p

def _clean_flat_cache():
    """Limpieza unica de la cache antigua (todo en una carpeta). Son ficheros
    regenerables y ocupaban espacio sin poder borrarse nunca."""
    try:
        root = Path(THUMB_CACHE_DIR)
        for f in root.iterdir():
            if f.is_file() and f.suffix in (".jpg", ".webp"):
                f.unlink(missing_ok=True)
    except Exception:
        pass

# Limpieza unica de la cache antigua, ya con la funcion definida
_clean_flat_cache()

@app.before_request
def _same_origin_only():
    """Las peticiones que CAMBIAN algo solo se aceptan desde la propia app.
    Un formulario multipart (subir fotos) lo puede mandar cualquier web que se
    abra en el mismo navegador sin que el usuario se entere; el navegador
    siempre adjunta Origin en esos envios, asi que basta con compararlo con el
    host al que va la peticion. Sin Origin (curl, scripts) se deja pasar."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if not origin:
        return None
    host = origin.split("://", 1)[-1].rstrip("/")
    # Detras de un proxy inverso el Host puede llegar cambiado: vale tambien
    # el que el proxy dice haber recibido, y los que se anadan a mano
    validos = {request.host, request.headers.get("X-Forwarded-Host", "")}
    validos |= ALLOWED_ORIGINS
    if host not in validos:
        return jsonify({"error": "origen no permitido"}), 403
    return None

# La pagina es un unico HTML de ~360 KB que no cambia entre peticiones. Antes,
# en cada visita, se volvia a montar, se le calculaba la huella y se comprimia
# (en la CPU del NAS, decenas de ms antes de mandar el primer byte). Ahora se
# hace una vez -y mejor comprimida- y se sirve hecha; con la huella, el
# navegador que ya la tiene recibe un 304 sin cuerpo.
_pagina = {"clave": None}
_pagina_lock = threading.Lock()

@app.route("/")
def index():
    try:
        st = os.stat(os.path.join(app.root_path, app.template_folder, "index.html"))
        clave = (st.st_mtime_ns, st.st_size)
    except OSError:
        clave = 0
    with _pagina_lock:
        if _pagina["clave"] != clave:
            body = render_template("index.html").encode("utf-8")
            _pagina.update(clave=clave, body=body, gz=_gzip(body, 6),
                           etag='"' + hashlib.sha1(body).hexdigest()[:24] + '"')
        body, gz, etag = _pagina["body"], _pagina["gz"], _pagina["etag"]
    if request.headers.get("If-None-Match") == etag:
        resp = app.response_class(status=304)
    elif "gzip" in request.headers.get("Accept-Encoding", ""):
        resp = app.response_class(gz, mimetype="text/html")
        resp.headers["Content-Encoding"] = "gzip"
    else:
        resp = app.response_class(body, mimetype="text/html")
    resp.headers["ETag"] = etag
    resp.headers["Vary"] = "Accept-Encoding"
    # Que el navegador la guarde pero pregunte siempre (un 304 son bytes)
    resp.headers["Cache-Control"] = "no-cache"
    return resp

# ── Logotipo e instalacion como app ──────────────────────────────────────────
# Los navegadores piden /favicon.ico y iOS /apple-touch-icon.png en la raiz
# aunque la pagina diga otra cosa; el manifiesto hace que "Anadir a pantalla
# de inicio" la abra a pantalla completa, con su nombre y su icono.
ICONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "icons")

@app.route("/favicon.ico")
def favicon_ico():
    return send_file(os.path.join(ICONS_DIR, "favicon.ico"), mimetype="image/x-icon", max_age=86400)

@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    return send_file(os.path.join(ICONS_DIR, "apple-touch-icon.png"), mimetype="image/png", max_age=86400)

@app.route("/manifest.webmanifest")
def manifest():
    data = {
        "name": "GeoTagger",
        "short_name": "GeoTagger",
        "description": "Fotos del NAS: ubicacion, fechas, estrellas y edicion",
        "lang": "es",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0a1118",
        "theme_color": "#0a1118",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "maskable"},
            {"src": "/static/icons/favicon.svg", "sizes": "any", "type": "image/svg+xml"},
        ],
    }
    resp = app.response_class(json.dumps(data, ensure_ascii=False), mimetype="application/manifest+json")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    if request.method == "GET":
        return jsonify(_load_settings())
    data = request.get_json(silent=True) or {}
    _save_settings(data)
    return jsonify({"ok": True})

# Se mira solo una parte de la carpeta: en un NAS con miles de fotos no hace
# falta contarlas todas para decidir si esa carpeta interesa.
PHOTO_COUNT_CAP = 99
PHOTO_SCAN_CAP = 2000

def _count_photos(directory):
    """Cuenta (a ojo) cuantas fotos hay sueltas en una carpeta."""
    n = 0
    try:
        with os.scandir(directory) as it:
            for i, entry in enumerate(it):
                if i >= PHOTO_SCAN_CAP or n >= PHOTO_COUNT_CAP:
                    break
                if entry.name.startswith(".") or entry.name.startswith("@"):
                    continue
                if entry.is_file() and os.path.splitext(entry.name)[1].lower() in SUPPORTED_EXTS:
                    n += 1
    except Exception:
        return 0
    return n

@app.route("/api/nas_browse")
def nas_browse():
    """Lista SOLO carpetas colgando de la raiz del NAS. Sirve para elegir la
    carpeta de trabajo, asi que no depende de la que este activa."""
    rel = (request.args.get("path", "") or "").strip().strip("/")
    abs_path = _safe_join(rel, NAS_ROOT)
    if abs_path is None or not abs_path.is_dir():
        return jsonify({"error": "la carpeta no existe"}), 404
    try:
        items = sorted(abs_path.iterdir())
    except PermissionError:
        return jsonify({"error": "sin permisos para leer esta carpeta"}), 403
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    dirs = []
    for item in items:
        if item.name.startswith("@") or item.name.startswith("."):
            continue
        try:
            if not item.is_dir():
                continue
        except OSError:
            continue
        dirs.append({
            "name": item.name,
            "path": (rel + "/" + item.name) if rel else item.name,
            "photos": _count_photos(item),
        })

    parent = "/".join(rel.split("/")[:-1]) if rel else None
    info = _work_root_info()
    return jsonify({
        "current": rel,
        "parent": parent,
        "dirs": dirs,
        "photos": _count_photos(abs_path),
        "nas_root": NAS_ROOT,
        "nas_name": info["nas_name"],
        "work_root": info["path"],
    })

@app.route("/api/work_root", methods=["GET", "POST"])
def work_root():
    """Consulta o cambia la carpeta de trabajo (la raiz de la galeria)."""
    if request.method == "GET":
        return jsonify(_work_root_info())
    data = request.json or {}
    rel = (data.get("path", "") or "").strip().strip("/")
    target = _safe_join(rel, NAS_ROOT)
    if target is None or not target.is_dir():
        return jsonify({"error": "la carpeta no existe"}), 400
    _save_settings({"work_root": rel})
    _index_request_later()
    return jsonify(_work_root_info())

@app.route("/api/favorites", methods=["GET", "POST"])
def favorites():
    """Lista, anade o quita accesos directos a carpetas."""
    if request.method == "GET":
        return jsonify({"favorites": _favorites()})

    data = request.json or {}
    action = data.get("action", "add")
    favs = _favorites()

    if action == "remove":
        path = str(data.get("path", "")).strip().strip("/")
        rec = data.get("recursive")
        favs = [f for f in favs if not (f["path"] == path and (rec is None or bool(f.get("recursive")) == bool(rec)))]
        _save_settings({"favorites": favs})
        return jsonify({"favorites": favs})

    # Anadir: llega la ruta relativa a la carpeta de trabajo y se guarda
    # completa (relativa al NAS), que es lo que hace falta para volver a ella
    rel = str(data.get("path", "")).strip().strip("/")
    target = _resolve_path(rel)
    if target is None or not target.is_dir():
        return jsonify({"error": "la carpeta no existe"}), 404
    base = Path(NAS_ROOT).resolve()
    try:
        full = "" if target == base else str(target.relative_to(base))
    except ValueError:
        return jsonify({"error": "fuera del NAS"}), 400
    recursive = bool(data.get("recursive"))
    if any(f["path"] == full and bool(f.get("recursive")) == recursive for f in favs):
        return jsonify({"favorites": favs, "already": True})
    name = str(data.get("name", "")).strip() or (full.split("/")[-1] if full else (base.name or "NAS"))
    if len(favs) >= 40:
        return jsonify({"error": "demasiados favoritos"}), 400
    fav = {"path": full, "name": name}
    if recursive:
        fav["recursive"] = True       # se abre con "Incluir subcarpetas"
    favs.append(fav)
    _save_settings({"favorites": favs})
    return jsonify({"favorites": favs})

# Con "Incluir subcarpetas": tope de fotos por listado. Da para una biblioteca
# de backup entera sin que se resienta la carga: la rejilla es virtual (solo
# existen las tarjetas que se ven) y cada foto viaja en el listado con lo justo
# (ver _browse_item). 60.000 fotos son ~0,5 MB en gzip. Se puede cambiar con
# la variable de entorno RECURSIVE_MAX.
try:
    RECURSIVE_MAX = max(1000, int(os.environ.get("RECURSIVE_MAX", "60000")))
except ValueError:
    RECURSIVE_MAX = 60000

def _browse_item(name, mtime, size, fila):
    """Una foto del listado, con lo que el indice sabe de ella si sigue al dia.
    Solo van los campos con valor: en una biblioteca de 60.000 fotos, la ruta
    completa (que repite la carpeta), la extension y los campos vacios eran dos
    tercios del listado, y el movil tenia que leerlo entero antes de pintar
    nada. La galeria rehace "path" y "ext" al recibirlo (ver browseFiles)."""
    f = {"name": name, "mtime": mtime}
    if fila is None or fila[0] != mtime or fila[1] != size:
        return f                  # el indice no la conoce o no esta al dia
    date, blur, rating, redo, lens, colors = fila[2:8]
    if date:
        f["date"] = _ui_date(date)
    # 142 bytes que evitan un hueco gris (ver LA MINIATURA DIMINUTA)
    if blur:
        f["blur"] = blur
    # Las estrellas van en el listado para que el filtro sea instantaneo:
    # preguntarlas foto a foto seria una peticion por tarjeta
    if rating:
        f["rating"] = rating
    if redo:
        f["redo"] = redo
    # El objetivo, para filtrar por el sin preguntar foto a foto
    if lens:
        f["lens"] = lens
    # Los colores dominantes ("b42w20..."), para el filtro por color
    if colors:
        f["colors"] = colors
    return f

# =============================================================================
# LISTADOS EN MEMORIA
# Leer una carpeta de fotos es un stat() por archivo: con "Subcarpetas" en una
# biblioteca de 60.000 fotos, 60.000 stat en los discos del NAS cada vez que se
# abria. Ahora cada carpeta se lee UNA vez y se guarda con la fecha de
# modificacion de la propia carpeta, que cambia cuando se crea, borra o
# renombra algo dentro (y toda escritura de la app pasa por un renombrado:
# ExifTool escribe aparte y sustituye, _trigger_reindex renombra). Volver a
# abrirla cuesta un stat por CARPETA, no por foto. Por si algun programa
# reescribe una foto en el sitio sin tocar la carpeta, una entrada con mas de
# LISTADO_TTL segundos se sirve igual pero se relee de fondo.
# =============================================================================
LISTADO_TTL = 600
LISTADO_MAX_CARPETAS = 20000
_listados = {}                 # carpeta -> (mtime_ns de la carpeta, leida a las, carpetas, fotos)
_listados_lock = threading.Lock()
_listados_pend = set()          # carpetas a releer de fondo
_listados_hilo = [None]

def _listado_dirty(path):
    """Olvida el listado guardado de la carpeta de `path` (y el suyo propio)."""
    p = str(path)
    with _listados_lock:
        _listados.pop(p, None)
        _listados.pop(os.path.dirname(p), None)

def _listados_refresco():
    while True:
        with _listados_lock:
            if not _listados_pend:
                _listados_hilo[0] = None
                return
            carpeta = _listados_pend.pop()
        try:
            st = os.stat(carpeta)
            dirs, files = _scan_dir_disco(carpeta)
            with _listados_lock:
                _listados[carpeta] = (st.st_mtime_ns, time.time(), tuple(dirs), tuple(files))
        except OSError:
            with _listados_lock:
                _listados.pop(carpeta, None)

def _scan_dir(path):
    """Como _scan_dir_disco, pero desde memoria mientras la carpeta no cambie."""
    _, dirs, files = _scan_dir_m(path)
    return dirs, files

def _scan_dir_m(path):
    """(mtime_ns de la carpeta, carpetas, fotos): la fecha sirve de huella."""
    path = str(path)
    st = os.stat(path)               # FileNotFoundError, etc. como antes
    ahora = time.time()
    with _listados_lock:
        e = _listados.get(path)
        if e and e[0] == st.st_mtime_ns:
            if ahora - e[1] > LISTADO_TTL and path not in _listados_pend:
                _listados_pend.add(path)
                if _listados_hilo[0] is None:
                    _listados_hilo[0] = threading.Thread(target=_listados_refresco, daemon=True)
                    _listados_hilo[0].start()
            return st.st_mtime_ns, list(e[2]), e[3]
    dirs, files = _scan_dir_disco(path)
    # Una carpeta que acaba de cambiar puede seguir cambiando en el mismo
    # instante (sistemas de archivos con fechas gruesas): esa no se guarda
    if ahora - st.st_mtime_ns / 1e9 > 2:
        with _listados_lock:
            if len(_listados) >= LISTADO_MAX_CARPETAS:
                _listados.clear()
            _listados[path] = (st.st_mtime_ns, ahora, tuple(dirs), tuple(files))
    return st.st_mtime_ns, dirs, files

def _scan_dir_disco(path):
    """(carpetas, fotos) de una carpeta con os.scandir: el tipo de cada entrada
    viene del propio listado, sin un stat por nombre ni objetos Path (en el
    NAS, con miles de fotos por carpeta, era lo que mas tiempo se llevaba).
    Fotos: (nombre, mtime, tamano, mtime exacto)."""
    dirs, files = [], []
    with os.scandir(path) as it:
        for e in it:
            n = e.name
            if n[:1] in (".", "@"):
                continue
            try:
                if e.is_dir():
                    dirs.append(n)
                    continue
                if os.path.splitext(n)[1].lower() not in SUPPORTED_EXTS:
                    continue
                st = e.stat()
                files.append((n, int(st.st_mtime), st.st_size, st.st_mtime))
            except OSError:
                continue
    return dirs, files

# Lo que la galeria necesita saber de las miniaturas que faltan: con 60 o mas
# ofrece prepararlas (THUMB_PREP_MIN en index.html). Pasado este numero, da
# igual cuantas sean.
THUMBS_MISSING_TOPE = 200

# Carpetas en las que la ultima vez no faltaba ninguna miniatura, con la
# "huella" de su listado. En una biblioteca ya preparada, mirarlas una a una
# era lo mas lento de abrirla (60.000 nombres de cache y 60.000 stat); si el
# listado es el mismo y no se ha borrado nada de la cache, siguen sin faltar.
_thumbs_ok = {}
_THUMBS_OK_MAX = 64

def _thumbs_missing(key, firma, exact_fn):
    huella = (firma, _thumb_cache_gen)
    if _thumbs_ok.get(key) == huella:
        return 0
    falta = 0
    for p, m in exact_fn():
        if not os.path.exists(_thumb_cache_name(p, m, "WEBP")):
            falta += 1
            if falta >= THUMBS_MISSING_TOPE:
                break
    if falta:
        _thumbs_ok.pop(key, None)
    else:
        # Solo se apunta el "no falta ninguna": que se hagan miniaturas no lo
        # estropea, y si se borra alguna sube la generacion
        if len(_thumbs_ok) >= _THUMBS_OK_MAX:
            _thumbs_ok.clear()
        _thumbs_ok[key] = huella
    return falta

# =============================================================================
# LISTADO YA HECHO
# Con las carpetas en memoria (ver LISTADOS EN MEMORIA), lo que quedaba al abrir
# una biblioteca grande era montar la respuesta: cruzar 60.000 fotos con el
# indice, ordenarlas, pasarlas a JSON y comprimirlas. Si nada ha cambiado desde
# la ultima vez, la respuesta es la misma: se guarda ya comprimida con una
# huella hecha de la fecha de cada carpeta y de los contadores de cambios de
# las dos bases (indice y originales; SQLite los da gratis). Con la huella
# como ETag, el navegador pregunta "sigue igual?" y la respuesta es un 304 de
# unos pocos bytes.
# =============================================================================
_respuestas = {}
_RESPUESTAS_MAX = 24
_respuestas_lock = threading.Lock()

def _cambios_bases():
    try:
        a = _index_db().total_changes
    except Exception:
        a = -1
    try:
        with _orig_lock:
            b = _orig_db()[0].total_changes
    except Exception:
        b = -1
    return a, b

def _browse_error(e):
    if isinstance(e, FileNotFoundError):
        return jsonify({"error": "Ruta no existe"}), 404
    if isinstance(e, NotADirectoryError):
        return jsonify({"error": "no es una carpeta"}), 400
    if isinstance(e, PermissionError):
        return jsonify({"error": "sin permisos para leer esta carpeta"}), 403
    return jsonify({"error": str(e)}), 500

@app.route("/api/browse")
def browse():
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None:
        return jsonify({"error": "Ruta no existe"}), 404
    base = str(abs_path)
    recursive = request.args.get("recursive") == "1"
    try:
        m0, sub_dirs, own = _scan_dir_m(base)
    except OSError as e:
        return _browse_error(e)
    sub_dirs.sort()
    absp = base.rstrip("/") + "/"
    # 1) Recorrer las carpetas (desde memoria) juntando sus fotos tal cual y la
    #    huella. Sin crear nada por foto todavia.
    trozos = [("", own)]                   # (subcarpeta con "/", fotos)
    huella = [m0]
    n_fotos = len(own)
    truncated = False
    if recursive:
        # Todas las fotos de las subcarpetas (la carpeta de cada una va en
        # "folder", relativa a la que se esta viendo, para la tarjeta)
        pend = [n + "/" for n in reversed(sub_dirs)]     # en orden alfabetico
        while pend and not truncated:
            sub = pend.pop()
            try:
                m, hijos, fotos = _scan_dir_m(absp + sub)
            except OSError:
                continue
            huella.append(m)
            if n_fotos + len(fotos) > RECURSIVE_MAX:
                fotos = fotos[:RECURSIVE_MAX - n_fotos]
                truncated = True           # quedan fotos que no caben
            n_fotos += len(fotos)
            trozos.append((sub, fotos))
            hijos.sort(reverse=True)
            pend.extend(sub + h + "/" for h in hijos)
    _blur_flush()          # que lo recien generado viaje ya en este listado
    firma = hashlib.sha1(repr((base, rel, recursive, RECURSIVE_MAX, LQIP_LISTADO_MAX,
                               _cambios_bases(), huella)).encode()).hexdigest()[:24]
    clave = (base, rel, recursive)

    def exactas():
        return [(absp + sub + n, m) for sub, fotos in trozos for n, _, _, m in fotos]

    with _respuestas_lock:
        hecha = _respuestas.get(clave)
    if not hecha or hecha["firma"] != firma:
        hecha = _browse_build(rel, absp, sub_dirs, trozos, recursive, truncated)
        hecha["firma"] = firma
        with _respuestas_lock:
            if len(_respuestas) >= _RESPUESTAS_MAX:
                _respuestas.clear()
            _respuestas[clave] = hecha

    extra = {}
    # La galeria avisa de que va a ENSENAR estas fotos, asi que sus miniaturas
    # se van haciendo de fondo en este mismo orden. El selector de carpeta de
    # destino usa la misma ruta y no lo pide: alli solo se ven carpetas.
    if request.args.get("prefetch") == "1":
        _prefetch_request(abs_path, hecha["primeras"])
        # Cuantas miniaturas faltan: si son muchas, la galeria ofrece
        # prepararlas de una vez (con barra de progreso). Va en una cabecera
        # y no en el JSON para que el JSON se pueda guardar hecho.
        extra["X-Thumbs-Missing"] = str(_thumbs_missing(clave, firma, exactas))
        # El indice sigue leyendo: puede faltar el dato de fecha, objetivo o
        # color de algunas fotos. La galeria vuelve a pedirlas cuando acabe
        if _index_ocupado():
            extra["X-Indexing"] = "1"

    # El ETag sale del CONTENIDO: si el indice ha cambiado en cosas que no se
    # ven aqui (otra carpeta, un repaso que deja todo igual), sigue siendo 304
    # y la galeria no se repinta para nada
    etag = hecha["etag"]
    if request.headers.get("If-None-Match") == etag:
        resp = app.response_class(status=304)
    elif "gzip" in request.headers.get("Accept-Encoding", ""):
        resp = app.response_class(hecha["gz"], mimetype="application/json")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    else:
        import zlib
        resp = app.response_class(zlib.decompress(hecha["gz"], 31), mimetype="application/json")
    resp.headers["ETag"] = etag
    # Que el navegador lo guarde pero pregunte siempre (un 304 son bytes)
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers.update(extra)
    return resp

def _browse_build(rel, absp, sub_dirs, trozos, recursive, truncated):
    """Monta el JSON del listado (ver LISTADO YA HECHO)."""
    # La fecha que importa al filtrar y ordenar es la de la FOTO, no la del
    # archivo: una foto de 2005 copiada al NAS tiene fecha de archivo de hoy.
    # El indice ya la sabe, asi que no cuesta nada acompanarla.
    fechas = _index_dates(absp.rstrip("/") or "/", children=not recursive)
    canon = "" if rel in ("", ".", "/") else str(Path(rel))   # forma canonica
    pre = canon + "/" if canon else ""
    dirs = [{"name": n, "path": pre + n} for n in sub_dirs]
    editadas = _orig_paths()           # las que tienen original guardado
    files = []
    for sub, fotos in trozos:
        folder = sub[:-1]
        for n, mt, sz, _ in fotos:
            ruta = absp + sub + n
            f = _browse_item(n, mt, sz, fechas.get(ruta))
            if folder:
                f["folder"] = folder
            if ruta in editadas:
                f["orig"] = True
            files.append(f)
    # Las fotos mas recientes primero (por fecha de modificacion del archivo).
    files.sort(key=lambda f: f["mtime"], reverse=True)
    # Las diminutas solo de lo que se va a llegar a ver de una sentada: en una
    # carpeta de 3.000 fotos serian 0,6 MB de listado, y para cuando se baja
    # tanto las miniaturas de verdad ya estan hechas.
    for f in files[LQIP_LISTADO_MAX:]:
        f.pop("blur", None)
    # base: lo que va delante de la ruta de cada foto (la galeria la rehace)
    out = {"dirs": dirs, "files": files, "current": rel, "base": pre}
    if recursive:
        out["recursive"] = True
        out["truncated"] = truncated
    body = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode()
    # (con subcarpetas, el nombre va con su ruta relativa a esta carpeta)
    # (solo las que se van a pre-generar: no hace falta la lista entera)
    primeras = [(f["folder"] + "/" if f.get("folder") else "") + f["name"]
                for f in files[:PREFETCH_MAX]]
    return {"gz": _gzip(body, 1), "primeras": primeras,
            "etag": '"' + hashlib.sha1(body).hexdigest()[:24] + '"'}

@app.route("/api/thumb")
def thumb():
    """
    Genera una miniatura EN MEMORIA para mostrar en la interfaz.
    Usa caché en disco para evitar regenerar en cada petición.
    Sirve WebP cuando el navegador lo soporta (25-35% más pequeño).
    NUNCA escribe sobre el archivo original.
    """
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists():
        return "", 404

    accept = request.headers.get("Accept", "")
    fmt = "WEBP" if "image/webp" in accept else "JPEG"
    mime = "image/webp" if fmt == "WEBP" else "image/jpeg"

    cache_file = _thumb_cache_path(abs_path, fmt)

    if cache_file.exists():
        if request.headers.get("If-None-Match") == cache_file.stem:
            return "", 304
        return _cached_image_response(cache_file, mime)

    try:
        # Una sola generacion por miniatura aunque la pidan varias peticiones
        with _render_once(str(cache_file)):
            if cache_file.exists():     # la genero otro hilo mientras esperabamos
                return _cached_image_response(cache_file, mime)
            with _user_decode():
                _make_thumb(abs_path, cache_file, fmt)
        return _cached_image_response(cache_file, mime)
    except Exception as e:
        return str(e), 404

MPF_PREVIEW_TYPES = ("Large Thumbnail (VGA Equivalent)", "Large Thumbnail (Full HD Equivalent)")

def _mpf_type(im, n):
    """Tipo de la imagen n del MPF segun su indice ('' si no se sabe)."""
    try:
        return im.mpinfo[0xB002][n]["Attribute"]["MPType"]
    except Exception:
        return ""

def _mpf_has_preview(im):
    return getattr(im, "n_frames", 1) >= 2 and _mpf_type(im, 1) in MPF_PREVIEW_TYPES

def _mpf_preview(abs_path, box):
    """La vista previa grande que las camaras (Canon, Nikon, Sony, Fuji...)
    meten dentro del JPEG (MPF, ~1600 px y unos cientos de KB). Para una
    miniatura da lo mismo que la foto entera y cuesta una fraccion: el JPEG
    principal obliga a recorrer sus 20-40 MB. None si no la lleva, es pequena
    o no tiene la forma de la foto (entonces se usa la principal).
    OJO: el MPF no solo guarda vistas previas. Los moviles (iPhone, Pixel,
    Samsung) y algunas camaras meten ahi el "gain map" del HDR: una imagen
    GRIS, lavada y con la misma forma que la foto. Usarla como miniatura las
    dejaba en blanco y negro. Solo vale si el propio MPF dice que es una
    miniatura grande, y nunca si es de un solo canal."""
    try:
        with Image.open(str(abs_path)) as im:
            if not _mpf_has_preview(im):
                return None
            w, h = im.size
            orient = im.getexif().get(0x0112, 1)
            im.seek(1)
            pw, ph = im.size
            if im.mode not in ("RGB", "YCbCr", "CMYK") or min(pw, ph) < min(box) \
                    or abs(pw / ph - w / h) > 0.02:
                return None
            _draft(im, box)
            im.load()
            img = im.copy()
        img.thumbnail(box)
        op = ORIENTATION_OPS.get(orient)
        return img.transpose(op) if op else img
    except Exception:
        return None

def _make_thumb(abs_path, cache_file, fmt):
    """Genera la miniatura y la deja en la cache. NUNCA toca el original."""
    ext = abs_path.suffix.lower()
    box = (300, 300)
    if ext in RAW_EXTS:
        result = subprocess.run(
            ["exiftool", "-b", "-ThumbnailImage", str(abs_path)],
            capture_output=True, timeout=15
        )
        if result.returncode == 0 and result.stdout:
            # La miniatura incrustada no lleva EXIF propio: hay que girarla
            # segun el RAW (igual que hace la vista previa) o las verticales
            # salian tumbadas en la galeria
            img = Image.open(io.BytesIO(result.stdout))
            op = ORIENTATION_OPS.get(_read_orientation(abs_path))
            if op is None and fmt != "WEBP":
                _cache_store(cache_file, result.stdout)
                return
            if op is not None:
                img = img.transpose(op)
            buf = io.BytesIO()
            if fmt == "WEBP":
                img.save(buf, format="WEBP", quality=82, method=4)
            else:
                img.save(buf, format="JPEG", quality=85)
            _cache_store(cache_file, buf.getvalue())
            return

    img = _mpf_preview(abs_path, box) if ext in (".jpg", ".jpeg") else None
    if img is None:
        img = _fit(_open_scaled(abs_path, box), box)
    # Ya esta descomprimida y pequena: sacar aqui la version diminuta es casi
    # gratis, y asi tambien la tienen las fotos sin miniatura EXIF incrustada
    # (escaneos, PNG, las que salen de editar).
    _index_set_blur(abs_path, _lqip(img), _colors(img))
    buf = io.BytesIO()
    if fmt == "WEBP":
        img.save(buf, format="WEBP", quality=82, method=4)
    else:
        # JPEG no admite canal alfa (PNG/WebP RGBA) ni paleta
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(buf, format="JPEG", quality=82, optimize=True)
    _cache_store(cache_file, buf.getvalue())

# Mapa de valores EXIF Orientation -> operacion de transposicion de Pillow.
# Se usa para orientar los previews extraidos de RAW, que no llevan EXIF propio.
ORIENTATION_OPS = {
    2: Image.FLIP_LEFT_RIGHT,
    3: Image.ROTATE_180,
    4: Image.FLIP_TOP_BOTTOM,
    5: Image.TRANSPOSE,
    6: Image.ROTATE_270,
    7: Image.TRANSVERSE,
    8: Image.ROTATE_90,
}

PREVIEW_MAX = 2048
PREVIEW_WEBP_METHOD = 2

def _extract_raw_preview(abs_path):
    """Extrae la vista previa JPEG embebida en un RAW (solo LECTURA).
    Prueba del preview mas grande al mas pequeno."""
    for tag in ("-JpgFromRaw", "-PreviewImage", "-ThumbnailImage"):
        try:
            result = subprocess.run(
                ["exiftool", "-b", tag, str(abs_path)],
                capture_output=True, timeout=20
            )
            if result.returncode == 0 and result.stdout:
                return result.stdout
        except Exception:
            pass
    return None

def _read_orientation(abs_path):
    """Lee el tag EXIF Orientation del archivo original (sin modificarlo).
    JPEG, TIFF, PNG y WebP con PIL, que solo lee la cabecera (~1 ms); lanzar
    ExifTool cuesta un proceso nuevo, que en la CPU del NAS son cientos de ms
    cada vez que se abre el editor o se gira una foto. RAW y el resto, ExifTool."""
    if Path(abs_path).suffix.lower() in LC_NATIVE_EXTS:
        try:
            with Image.open(abs_path) as im:
                o = im.getexif().get(0x0112)
            o = int(o) if o is not None else 1
            return o if 1 <= o <= 8 else 1
        except Exception:
            pass                       # cabecera rara: que lo diga ExifTool
    try:
        result = subprocess.run(
            ["exiftool", "-n", "-Orientation", "-s", "-s", "-s", str(abs_path)],
            capture_output=True, text=True, timeout=10
        )
        return int(result.stdout.strip())
    except Exception:
        return 1

# =============================================================================
# COMPRESION Y REVALIDACION DE RESPUESTAS
# El NAS va sobrado de red local pero no el movil por wifi o desde fuera: el
# listado de una carpeta grande son ~400 KB de JSON y la pagina 260 KB de HTML,
# que en gzip se quedan en una sexta parte. El JSON y el HTML se comprimen al
# vuelo con nivel 1 (en una CPU de NAS, unos ms por cada MB); los estaticos
# grandes (el motor del editor y la IA: 3 + 11 MB de WebAssembly) se comprimen
# UNA vez a disco y se sirven ya comprimidos.
# =============================================================================
GZ_DIR = SETTINGS_DIR + "/gz_cache"
GZ_MIN = 1400                    # por debajo de un paquete no compensa
GZ_TYPES = ("application/json", "text/html", "text/css", "text/javascript",
            "application/javascript", "application/wasm", "image/svg+xml", "text/plain")
_gz_lock = threading.Lock()

def _gzip(data, level):
    import zlib
    z = zlib.compressobj(level, zlib.DEFLATED, 31)     # 31: cabecera gzip
    return z.compress(data) + z.flush()

def _static_gz(path):
    """El estatico comprimido, hecho una sola vez y guardado junto a su fecha."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = hashlib.sha1(("%s|%d|%d" % (path, st.st_mtime_ns, st.st_size)).encode()).hexdigest()
    gz = os.path.join(GZ_DIR, key + ".gz")
    try:
        with open(gz, "rb") as f:
            return f.read()
    except OSError:
        pass
    with _gz_lock:                 # que dos peticiones no lo compriman a la vez
        if os.path.exists(gz):
            with open(gz, "rb") as f:
                return f.read()
        with open(path, "rb") as f:
            data = _gzip(f.read(), 6)
        os.makedirs(GZ_DIR, exist_ok=True)
        tmp = gz + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, gz)
        return data

@app.after_request
def _compress(resp):
    if request.method != "GET" or resp.status_code != 200 or "Content-Encoding" in resp.headers:
        return resp
    if resp.mimetype not in GZ_TYPES:
        return resp
    gz_ok = "gzip" in request.headers.get("Accept-Encoding", "") and "Range" not in request.headers
    if resp.direct_passthrough:
        # Un archivo (send_file): solo los estaticos de la app, que no cambian
        if request.endpoint != "static" or not gz_ok:
            return resp
        if not resp.headers.get("Cache-Control"):
            # Siempre se revalida (un 304 son bytes): con la cache heuristica
            # el navegador podria juntar un editor.js nuevo con un motor viejo
            resp.headers["Cache-Control"] = "no-cache"
        if (resp.content_length or 0) < GZ_MIN:
            return resp
        data = _static_gz(os.path.join(app.static_folder, request.path[len("/static/"):]))
        if data is None:
            return resp
        resp.direct_passthrough = False
        resp.set_data(data)
    elif resp.is_streamed:
        return resp            # se va enviando por partes: no se toca
    else:
        # JSON y HTML generados: con ETag el navegador pregunta "sigue igual?"
        # y si es asi se ahorra el cuerpo entero (304)
        resp.add_etag()
        resp.make_conditional(request)
        if resp.status_code != 200 or not gz_ok or (resp.content_length or 0) < GZ_MIN:
            return resp
        resp.set_data(_gzip(resp.get_data(), 1))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Vary"] = "Accept-Encoding"
    return resp

def _cached_image_response(cache_file, mime):
    resp = send_file(str(cache_file), mimetype=mime)
    resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    resp.headers["ETag"] = cache_file.stem
    resp.headers["Vary"] = "Accept"
    return resp

@app.route("/api/preview")
def preview():
    """
    Genera EN MEMORIA una vista previa grande (max 2048px) para el visor de
    fotos. Convierte cualquier formato soportado (RAW, TIFF, HEIC, WebP...)
    a JPEG/WebP para que el navegador pueda mostrarlo.
    Usa la misma cache en disco que las miniaturas (clave por ruta + mtime).
    NUNCA escribe sobre el archivo original.
    """
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists():
        return "", 404

    accept = request.headers.get("Accept", "")
    fmt = "WEBP" if "image/webp" in accept else "JPEG"
    mime = "image/webp" if fmt == "WEBP" else "image/jpeg"

    cache_file = _thumb_cache_path(abs_path, "PREVIEW-" + fmt)
    if cache_file.exists():
        if request.headers.get("If-None-Match") == cache_file.stem:
            return "", 304
        return _cached_image_response(cache_file, mime)

    try:
        with _render_once(str(cache_file)):
            if cache_file.exists():     # la genero otro hilo mientras esperabamos
                return _cached_image_response(cache_file, mime)
            with _user_decode():
                _make_preview(abs_path, cache_file, fmt)
        return _cached_image_response(cache_file, mime)
    except Exception as e:
        return str(e), 404

def _make_preview(abs_path, cache_file, fmt):
    """Genera la vista previa y la deja en la cache. NUNCA toca el original."""
    ext = abs_path.suffix.lower()
    box = (PREVIEW_MAX, PREVIEW_MAX)
    img = None
    if ext in RAW_EXTS:
        data = _extract_raw_preview(abs_path)
        if data:
            img = Image.open(io.BytesIO(data))
            _draft(img, box)
            img.thumbnail(box)
            # Los previews embebidos no llevan EXIF: aplicar la
            # orientacion declarada en el RAW original.
            op = ORIENTATION_OPS.get(_read_orientation(abs_path))
            if op is not None:
                img = img.transpose(op)
    if img is None:
        img = _fit(_open_scaled(abs_path, box), box)
    if fmt == "JPEG" and img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    if fmt == "WEBP":
        # method=4 tarda el doble que method=2 y aqui, a 2048 px, la diferencia
        # de tamano es de decimas de porcentaje: no compensa hacer esperar al
        # visor un cuarto de segundo mas por cada foto que se abre.
        img.save(buf, format="WEBP", quality=88, method=PREVIEW_WEBP_METHOD)
    else:
        img.save(buf, format="JPEG", quality=88, optimize=True)
    _cache_store(cache_file, buf.getvalue())

@app.route("/api/geocode")
def geocode():
    q = request.args.get("q", "").strip()
    if len(q) < 3:
        return jsonify([])
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": q, "format": "jsonv2", "limit": 5, "addressdetails": 0},
            headers={
                "User-Agent": "GeoTagger-QNAP/1.0 (personal photo tagger)",
                "Accept": "application/json",
                "Accept-Language": "es,en"
            },
            timeout=10
        )
        if r.status_code != 200 or not r.text.strip():
            return jsonify([])
        try:
            data = r.json()
        except Exception:
            return jsonify([])
        results = []
        for x in data:
            try:
                results.append({
                    "name": x.get("display_name", ""),
                    "lat": float(x["lat"]),
                    "lon": float(x["lon"])
                })
            except (KeyError, ValueError, TypeError):
                continue
        return jsonify(results)
    except Exception as e:
        print("Geocode error:", str(e))
        return jsonify([])

@app.route("/api/write", methods=["POST"])
def write_gps():
    """Escribe las mismas coordenadas en las fotos elegidas. Se hace por lotes:
    ExifTool acepta muchos archivos en una sola llamada, y arrancar un proceso
    por foto era lo que hacia lento aplicar GPS a una seleccion grande."""
    data = request.json or {}
    try:
        lat = float(data["lat"])
        lon = float(data["lon"])
        # 0 m (nivel del mar) es una altitud valida: solo falta si no viene
        raw_alt = data.get("alt")
        alt = None if raw_alt is None or str(raw_alt).strip() == "" else float(raw_alt)
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "coordenadas no validas"}), 400
    # isfinite descarta NaN e infinito, que float() acepta sin quejarse
    if not all(math.isfinite(v) for v in (lat, lon) + ((alt,) if alt is not None else ())) \
            or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return jsonify({"error": "coordenadas fuera de rango"}), 400
    files = data.get("files") or []

    targets, ok, errors = [], [], []
    origen = {}             # ruta en disco -> la que mando la galeria (la que falle
                            # se senala por su ruta: el nombre puede repetirse)
    rel = ""
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists():
            errors.append({"file": rel, "path": rel, "error": "no existe o ruta invalida"})
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": "formato no soportado"})
            continue
        try:
            path = sanitize_path(path)
            origen[str(path)] = rel
            targets.append(path)
        except Exception as e:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})

    args = ["-GPSLatitude=" + str(abs(lat)), "-GPSLatitudeRef=" + ("N" if lat >= 0 else "S"),
            "-GPSLongitude=" + str(abs(lon)), "-GPSLongitudeRef=" + ("E" if lon >= 0 else "W")]
    if alt is not None:
        args += ["-GPSAltitude=" + str(abs(alt)), "-GPSAltitudeRef=" + ("0" if alt >= 0 else "1")]

    antes = _mtimes(targets)        # para llevar sus miniaturas (ver _cache_carry)
    for chunk in _chunks(targets, EXIFTOOL_CHUNK):
        try:
            result = _run_exiftool_batch(args, chunk)
        except Exception as e:
            for path in chunk:
                errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        escritas = result.updated if result.returncode == 0 else 0
        if escritas != len(chunk):
            # Alguna se quedo fuera: escribir las mismas coordenadas otra vez no
            # tiene efecto, asi que se repite una a una para saber cual fallo
            for path in chunk:
                try:
                    _write_gps_exiftool(path, lat, lon, alt)
                    ok.append(path.name)
                except Exception as e:
                    errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        for path in chunk:
            _after_write(path, antes.get(str(path)))
            _index_set_gps(path, lat, lon)
            ok.append(path.name)
    return jsonify({"ok": ok, "errors": errors})

@app.route("/api/gpsinfo")
def gpsinfo():
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists():
        return jsonify({"has_gps": False, "error": "no existe"})
    # Si el indice ya sabe de esta foto y sigue al dia, no hace falta ExifTool
    known = _index_get(abs_path)
    if known is not None:
        if known["lat"] is None:
            return jsonify({"has_gps": False})
        return jsonify({"has_gps": True, "lat": str(known["lat"]), "lon": str(known["lon"])})
    try:
        result = subprocess.run(
            ["exiftool", "-fast2", "-json", "-n", "-q", "-q",
             "-GPSLatitude", "-GPSLongitude", str(abs_path)],
            capture_output=True, text=True, timeout=10
        )
        # Por NOMBRE, no por posicion: con "-s -s -s" un tag que falta no imprime
        # linea, y la longitud acababa leyendose como latitud
        fila = (json.loads(result.stdout or "[]") or [{}])[0]
        lat, lon = fila.get("GPSLatitude"), fila.get("GPSLongitude")
        if lat is None or lon is None:
            return jsonify({"has_gps": False})
        return jsonify({"has_gps": True, "lat": str(lat), "lon": str(lon)})
    except Exception as e:
        return jsonify({"has_gps": False, "error": str(e)})

@app.route("/api/rating", methods=["POST"])
def write_rating():
    """Pone las mismas estrellas (0-5) a las fotos elegidas.

    Se escribe en XMP:Rating con -overwrite_original, igual que el GPS: es una
    anotacion de metadatos, NO se toca ni un pixel.

    La fecha de modificacion del archivo se deja EXACTAMENTE como estaba (-P la
    conserva al segundo, y luego se restaura al nanosegundo). No es un capricho:
    las miniaturas y las vistas previas se guardan con una clave que incluye esa
    fecha, y clasificar una carpeta a base de clics obligaria a regenerarlas
    todas para unas fotos que no han cambiado de aspecto. Lo que si cambia es el
    tamano del archivo, asi que una copia de seguridad que compare tamano y
    fecha -rsync, Hyper Backup- sigue viendo la foto como modificada.
    """
    data = request.json or {}
    stars = _clamp_rating(data.get("rating"))
    if stars is None:
        return jsonify({"error": "estrellas no validas"}), 400
    files = data.get("files") or []

    targets, sellos, ok, errors = [], {}, [], []
    origen = {}             # ruta en disco -> la que mando la galeria (la que falle
                            # se senala por su ruta: el nombre puede repetirse)
    rel = ""
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists():
            errors.append({"file": rel, "path": rel, "error": "no existe o ruta invalida"})
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": "formato no soportado"})
            continue
        try:
            path = sanitize_path(path)
            origen[str(path)] = rel
            st = os.stat(str(path))
            sellos[str(path)] = (st.st_atime_ns, st.st_mtime_ns)
            targets.append(path)
        except Exception as e:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})

    # Quitar las estrellas BORRA el campo en vez de dejar un 0 escrito: una foto
    # sin clasificar tiene que quedar como estaba antes de tocarla.
    args = ["-P", "-XMP:Rating=" + (str(stars) if stars else "")]

    def anotar(path):
        sello = sellos.get(str(path))
        if sello:
            try:
                os.utime(str(path), ns=sello)
            except OSError:
                pass                       # no es grave: solo cuesta rehacer la miniatura
        # A diferencia del GPS no se llama a _after_write: los pixeles no han
        # cambiado, asi que las miniaturas guardadas siguen siendo validas.
        _trigger_reindex(path)
        _index_set_rating(path, stars)
        ok.append(path.name)

    for chunk in _chunks(targets, EXIFTOOL_CHUNK):
        try:
            result = _run_exiftool_batch(args, chunk)
        except Exception as e:
            for path in chunk:
                errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        # Volver a poner las mismas estrellas no cambia nada ("unchanged"), asi
        # que aqui no sirve contar las actualizadas: lo que delata un fallo es
        # el codigo de salida, y entonces se repite una a una para saber cual.
        if result.returncode != 0:
            for path in chunk:
                try:
                    uno = _exiftool_write(args, [path])
                    if uno.returncode != 0:
                        raise RuntimeError(uno.stderr or "ExifTool no pudo escribir")
                    anotar(path)
                except Exception as e:
                    errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        for path in chunk:
            anotar(path)
    return jsonify({"ok": ok, "errors": errors, "rating": stars})

@app.route("/api/redo", methods=["POST"])
def write_redo():
    """Pone o quita la marca "para reeditar" (XMP:Label = Reeditar).

    Igual que las estrellas: es una anotacion de metadatos, no se toca ni un
    pixel y la fecha del archivo se deja exactamente como estaba (ver
    write_rating). Al QUITARLA solo se borra la etiqueta de las fotos que de
    verdad la llevan: una foto con otra etiqueta de color puesta en Lightroom
    no pierde la suya por ir en la misma seleccion.
    """
    data = request.json or {}
    redo = bool(data.get("redo"))
    files = data.get("files") or []

    targets, sellos, ok, errors = [], {}, [], []
    origen = {}             # ruta en disco -> la que mando la galeria (la que falle
                            # se senala por su ruta: el nombre puede repetirse)
    rel = ""
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists():
            errors.append({"file": rel, "path": rel, "error": "no existe o ruta invalida"})
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": "formato no soportado"})
            continue
        try:
            path = sanitize_path(path)
            origen[str(path)] = rel
            if not redo and not _index_is_redo(path):
                ok.append(path.name)       # no la llevaba: nada que quitar
                continue
            st = os.stat(str(path))
            sellos[str(path)] = (st.st_atime_ns, st.st_mtime_ns)
            targets.append(path)
        except Exception as e:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})

    args = ["-P", "-XMP:Label=" + (REDO_LABEL if redo else "")]

    def anotar(path):
        sello = sellos.get(str(path))
        if sello:
            try:
                os.utime(str(path), ns=sello)
            except OSError:
                pass
        _trigger_reindex(path)
        _index_set_redo(path, redo)
        ok.append(path.name)

    for chunk in _chunks(targets, EXIFTOOL_CHUNK):
        try:
            result = _run_exiftool_batch(args, chunk)
        except Exception as e:
            for path in chunk:
                errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        if result.returncode != 0:
            for path in chunk:
                try:
                    uno = _exiftool_write(args, [path])
                    if uno.returncode != 0:
                        raise RuntimeError(uno.stderr or "ExifTool no pudo escribir")
                    anotar(path)
                except Exception as e:
                    errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        for path in chunk:
            anotar(path)
    return jsonify({"ok": ok, "errors": errors, "redo": 1 if redo else 0})

@app.route("/api/dateinfo")
def dateinfo():
    """Fechas actuales de una foto (solo LECTURA)."""
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists():
        return jsonify({"has_date": False, "error": "no existe"}), 404
    # Igual que con el GPS: si el indice lo sabe, nos ahorramos el proceso
    known = _index_get(abs_path)
    if known is not None and _clean_date(known["date"]):
        return jsonify({
            "date": _ui_date(known["date"]),
            "file_date": datetime.fromtimestamp(known["file_mtime"]).strftime(UI_DATE_FMT),
            "has_date": True,
        })
    info = _read_dates(abs_path)
    info["has_date"] = bool(info.get("date") or info.get("create_date"))
    return jsonify(info)

@app.route("/api/write_date", methods=["POST"])
def write_date():
    """
    Cambia la fecha de los metadatos de las fotos indicadas.
    mode = "set"   -> fecha absoluta (campo "date")
    mode = "shift" -> desplaza las fechas existentes (campo "shift")
    """
    data = request.json or {}
    files = data.get("files", [])
    if not files:
        return jsonify({"error": "sin archivos"}), 400
    sync_file = bool(data.get("sync_file", True))
    mode = data.get("mode", "set")

    exif_date, shift = None, None
    if mode == "shift":
        shift = _build_shift(data.get("shift") or {})
        if not shift:
            return jsonify({"error": "desplazamiento no valido"}), 400
    else:
        exif_date = _parse_user_datetime(data.get("date"))
        if not exif_date:
            return jsonify({"error": "fecha no valida"}), 400

    targets, ok, errors = [], [], []
    origen = {}             # ruta en disco -> la que mando la galeria (la que falle
                            # se senala por su ruta: el nombre puede repetirse)
    rel = ""
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists():
            errors.append({"file": rel, "path": rel, "error": "no existe o ruta invalida"})
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": "formato no soportado"})
            continue
        try:
            path = sanitize_path(path)
            origen[str(path)] = rel
            targets.append(path)
        except Exception as e:
            errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})

    # Mismo cambio para todas: una sola llamada a ExifTool por lote
    args = _date_write_args(exif_date, shift, sync_file)

    def _done(path, fecha):
        _after_write(path, antes.get(str(path)))
        if fecha:
            _index_set_date(path, fecha)
        else:
            _index_stale(path)
        ok.append(path.name)

    # Se leen las fechas ANTES de tocar nada, por dos motivos: un desplazamiento
    # deja intactas las fotos sin fecha previa y ExifTool no dice cuales fueron,
    # y al poner una fecha concreta hay que saber cuales guardan ademas la fecha
    # en XMP o IPTC para no dejar ahi la antigua.
    antes = _mtimes(targets)        # para llevar sus miniaturas (ver _cache_carry)
    before = _read_photo_dates_batch(targets)
    if shift:
        con_fecha = []
        for path in targets:
            previa = before.get(os.path.realpath(str(path))) or {}
            if previa.get("fecha"):
                con_fecha.append(path)
            else:
                errors.append({"file": path.name, "path": origen.get(str(path), rel),
                               "error": "la foto no tiene fecha previa que desplazar"})
        targets = con_fecha
    else:
        _sync_fechas_aparte(
            [p for p in targets
             if _tiene_fechas_aparte(before.get(os.path.realpath(str(p))))],
            exif_date)

    for chunk in _chunks(targets, EXIFTOOL_CHUNK):
        try:
            result = _run_exiftool_batch(args, chunk)
        except Exception as e:
            for path in chunk:
                errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
            continue
        escritas = result.updated if result.returncode == 0 else 0
        if shift:
            # Un desplazamiento NO se puede repetir (desplazaria dos veces las
            # que si funcionaron), asi que en vez de reintentar se releen las
            # fechas del lote: dice cual cambio de verdad y ademas deja el
            # indice al dia, que es lo que evita releer foto a foto despues
            after = _read_photo_dates_batch(chunk)
            for path in chunk:
                key = os.path.realpath(str(path))
                nueva = after.get(key) or {}
                previa = before.get(key) or {}
                if nueva.get("fecha") and nueva["fecha"] != previa.get("fecha"):
                    # En el indice va la fecha que vale de verdad, que es la que
                    # usan la galeria y el renombrado
                    _done(path, nueva["fecha"])
                else:
                    errors.append({"file": path.name, "path": origen.get(str(path), rel),
                                   "error": "no se pudo desplazar la fecha"})
            continue
        if escritas == len(chunk):
            for path in chunk:
                _done(path, exif_date)
            continue
        # Poner una fecha concreta se puede repetir sin efectos: se reintenta una
        # a una para decir exactamente cual fallo
        for path in chunk:
            try:
                written = _write_date_exiftool(path, exif_date=exif_date,
                                               shift=shift, sync_file=sync_file)
                ok.append(written.name)
            except Exception as e:
                errors.append({"file": path.name, "path": origen.get(str(path), rel), "error": str(e)})
    return jsonify({"ok": ok, "errors": errors, "date": exif_date or ""})

@app.route("/api/rotate", methods=["POST"])
def rotate_files():
    """Giro/volteo SIN PERDIDA: solo cambia el tag EXIF Orientation."""
    data = request.json or {}
    files = data.get("files", [])
    op = data.get("op", "")
    if not files:
        return jsonify({"error": "sin archivos"}), 400
    if op not in ORIENT_OPS:
        return jsonify({"error": "operacion no valida"}), 400
    ok, errors = [], []
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists():
            errors.append({"file": rel, "error": "no existe o ruta invalida"})
            continue
        try:
            _rotate_lossless(path, op)
            ok.append(path.name)
        except Exception as e:
            errors.append({"file": path.name, "error": str(e)})
    return jsonify({"ok": ok, "errors": errors})

@app.route("/api/imginfo")
def imginfo():
    """Dimensiones de la foto tal como se ve (ya orientada). Solo LECTURA.

    El editor pide esto nada mas abrirse, asi que tiene que ser instantaneo: el
    ancho y el alto estan en la cabecera del archivo, no hace falta
    descomprimir un solo pixel. Antes se abria la foto entera para leer dos
    numeros, lo que en una de 48 Mpx eran 1,7 s y 380 MB de memoria cada vez
    que se pulsaba "Editar"."""
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists():
        return jsonify({"error": "no existe"}), 404
    try:
        if abs_path.suffix.lower() in RAW_EXTS:
            # En un RAW lo editable es la vista previa incrustada, asi que es
            # SU tamano el que hay que informar.
            data = _extract_raw_preview(abs_path)
            if not data:
                return jsonify({"error": "no se pudo leer la vista previa del RAW"}), 500
            with Image.open(io.BytesIO(data)) as img:
                w, h = img.size
            if _read_orientation(abs_path) in SWAP_ORIENTATIONS:
                w, h = h, w
        else:
            with Image.open(str(abs_path)) as img:
                w, h = _oriented_size(img)
        return jsonify({"width": w, "height": h})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/auto_levels")
def auto_levels():
    """Ajustes sugeridos para una foto (no modifica nada)."""
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists():
        return jsonify({"error": "no existe"}), 404
    try:
        # El histograma se mira sobre una version pequena, asi que la foto se
        # abre ya reducida en vez de descomprimirla entera para tirarla.
        with _user_decode():
            img = _open_for_edit(abs_path, (512, 512))
            return jsonify(_auto_levels(img))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/edit", methods=["POST"])
def edit_image():
    """
    Aplica giro/volteo, recorte y ajustes de luz y color.
    Si solo hay giro/volteo se usa la via SIN PERDIDA (tag Orientation).
    En cuanto hay recorte o ajustes hay que recodificar los pixeles: se
    sobrescribe el original (la interfaz avisa antes), salvo en RAW, que no
    admite reescritura y genera un JPEG derivado.
    """
    data = request.json or {}
    rel = data.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists() or not abs_path.is_file():
        return jsonify({"error": "la foto no existe"}), 404

    rotate = str(data.get("rotate", "0"))
    flip_h = bool(data.get("flip_h"))
    flip_v = bool(data.get("flip_v"))
    crop = data.get("crop") or None
    adj = data.get("adj") or {}
    try:
        angle = max(-15.0, min(15.0, float(data.get("straighten") or 0)))
    except (TypeError, ValueError):
        angle = 0.0
    try:
        sharpen = max(-100.0, min(150.0, float(data.get("sharpen") or 0)))
    except (TypeError, ValueError):
        sharpen = 0.0
    has_adj = not _adj_is_neutral(adj) or angle != 0 or sharpen != 0

    # Via sin perdida: giro y/o volteo, nada mas
    if not crop and not has_adj:
        ops = []
        if rotate == "90":
            ops.append("cw")
        elif rotate == "180":
            ops.append("180")
        elif rotate == "270":
            ops.append("ccw")
        if flip_h:
            ops.append("fliph")
        if flip_v:
            ops.append("flipv")
        if not ops:
            return jsonify({"error": "no hay cambios que guardar"}), 400
        try:
            for op in ops:
                _rotate_lossless(abs_path, op)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"ok": True, "lossless": True, "path": rel, "name": abs_path.name})

    # Via con recodificacion. Aqui SI hace falta la foto entera (es lo que se
    # va a guardar), por eso pasa por el turno: dos ediciones simultaneas de
    # fotos grandes se comen la memoria del contenedor.
    try:
        with _user_decode():
            img = _open_for_edit(abs_path)
            if rotate == "90":
                img = img.transpose(Image.ROTATE_270)
            elif rotate == "180":
                img = img.transpose(Image.ROTATE_180)
            elif rotate == "270":
                img = img.transpose(Image.ROTATE_90)
            if flip_h:
                img = img.transpose(Image.FLIP_LEFT_RIGHT)
            if flip_v:
                img = img.transpose(Image.FLIP_TOP_BOTTOM)

            img = _straighten(img, angle)

            if crop:
                w, h = img.size
                x0 = int(round(max(0.0, min(1.0, float(crop.get("x", 0)))) * w))
                y0 = int(round(max(0.0, min(1.0, float(crop.get("y", 0)))) * h))
                x1 = x0 + int(round(max(0.0, min(1.0, float(crop.get("w", 1)))) * w))
                y1 = y0 + int(round(max(0.0, min(1.0, float(crop.get("h", 1)))) * h))
                x1 = min(w, max(x0 + 1, x1))
                y1 = min(h, max(y0 + 1, y1))
                if (x0, y0, x1, y1) != (0, 0, w, h):
                    img = img.crop((x0, y0, x1, y1))

            # La nitidez va ANTES de los ajustes tonales: asi el editor puede
            # cachear su resultado y los sliders de luz y color siguen costando
            # solo el LUT (ademas de ser el orden habitual, enfocar el escaneado y
            # graduarlo despues)
            img = _apply_sharpen(img, sharpen)
            img = _apply_adjustments(img, adj)
            dest, derived = _save_edit(img, abs_path, "editar", {
                "rotate": rotate, "flip_h": flip_h, "flip_v": flip_v, "crop": crop,
                "straighten": angle, "sharpen": sharpen, "adj": adj})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    root = _work_root()
    return jsonify({
        "ok": True,
        "lossless": False,
        "derived": derived,
        "name": dest.name,
        "path": str(dest.relative_to(root)),
    })

# ── Editor LightCraft ────────────────────────────────────────────────────────
# El revelado lo hace el NAVEGADOR con el motor de LightCraft compilado a
# WebAssembly (static/lightcraft/, fuente en lightcraft-bridge/). El servidor
# solo entrega la foto original y recibe el resultado: ni decodifica ni
# procesa nada, que es lo que el NAS no se puede permitir.
#
#   GET  /api/edit_source  -> los bytes que el motor sabe decodificar, con la
#        orientacion a aplicar (X-Orientation) y el formato en que hay que
#        devolver el resultado (X-Edit-Format: jpeg | png).
#   POST /api/edit_upload  -> el archivo revelado. Un JPEG se escribe TAL CUAL
#        (ya viene a calidad 95 del navegador: recomprimirlo aqui seria perder
#        calidad y gastar CPU del NAS); un PNG (originales PNG/WebP/TIFF/HEIC)
#        se guarda en el formato del original por la via de siempre.
LC_NATIVE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
LC_UPLOAD_MAX = 400 * 1024 * 1024

@app.route("/api/edit_source")
def edit_source():
    abs_path = _resolve_path(request.args.get("path", ""))
    if abs_path is None or not abs_path.is_file():
        return jsonify({"error": "la foto no existe"}), 404
    ext = abs_path.suffix.lower()
    dest, derived = _edit_destination(abs_path)
    out_fmt = "jpeg" if dest.suffix.lower() in (".jpg", ".jpeg") else "png"
    headers = {"X-Edit-Format": out_fmt, "X-Edit-Derived": "1" if derived else "0",
               "Cache-Control": "no-store"}
    try:
        if ext in LC_NATIVE_EXTS:
            # El original tal cual: el motor lee su perfil de color e ICC
            headers["X-Orientation"] = str(_read_orientation(abs_path) or 1)
            resp = send_file(str(abs_path), mimetype="application/octet-stream")
        elif ext in RAW_EXTS:
            # La vista previa grande del RAW: se extrae una vez (ExifTool) y se
            # guarda en la cache de miniaturas (clave = ruta + fecha + tamano)
            cache_file = _thumb_cache_path(abs_path, "EDITSRC-JPEG")
            data = None
            if cache_file.exists():
                try:
                    data = cache_file.read_bytes()
                except OSError:
                    data = None
            if not data:
                data = _extract_raw_preview(abs_path)
                if not data:
                    return jsonify({"error": "no se pudo leer la vista previa del RAW"}), 500
                _cache_store(cache_file, data)
            headers["X-Orientation"] = str(_read_orientation(abs_path) or 1)
            resp = app.response_class(data, mimetype="image/jpeg")
        else:
            # HEIC y compania: el navegador no los sabe abrir. Se pasan a PNG
            # (sin perdida) ya orientados; es el unico caso que cuesta CPU aqui.
            with _user_decode():
                img = _open_for_edit(abs_path)
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="PNG", compress_level=1)
            headers["X-Orientation"] = "1"
            resp = app.response_class(buf.getvalue(), mimetype="image/png")
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    resp.headers.update(headers)
    return resp

# Copia de trabajo del editor. Abrir el editor era bajar el original entero
# (20-40 MB) y decodificarlo en el movil solo para trabajar a 2048 px: segundos
# de espera y cientos de MB. Ahora el NAS da una copia de 2048 px en JPEG de
# calidad 95 sin submuestreo de color (4:4:4) y con el perfil de color de la
# foto: ~1-3 MB. Se decodifica con la escala del propio JPEG (draft: lee 1/2,
# 1/4... sin descomprimir la foto entera), se guarda en la cache y el original
# solo hace falta al guardar. Misma orientacion que /api/edit_source (va en
# X-Orientation), asi que el motor la trata igual.
EDIT_PROXY_SIDE = 2048

def _edit_proxy_bytes(src, side):
    with Image.open(str(src)) as im:
        icc = im.info.get("icc_profile")
        w, h = im.size
        lado = max(w, h)
        if lado > side:
            im.draft("RGB", (-(-w * side // lado), -(-h * side // lado)))
        img = im if im.mode in ("RGB", "L") else im.convert("RGB")
        if max(img.size) > side:
            img = img.resize((max(1, round(w * side / lado)), max(1, round(h * side / lado))), Image.LANCZOS)
        else:
            img.load()
        buf = io.BytesIO()
        extra = {"icc_profile": icc} if icc else {}
        img.save(buf, format="JPEG", quality=95, subsampling=0, **extra)
    return buf.getvalue()

@app.route("/api/edit_proxy")
def edit_proxy():
    abs_path = _resolve_path(request.args.get("path", ""))
    if abs_path is None or not abs_path.is_file():
        return jsonify({"error": "la foto no existe"}), 404
    ext = abs_path.suffix.lower()
    if ext not in (".jpg", ".jpeg") and ext not in RAW_EXTS:
        return jsonify({"error": "sin copia de trabajo para este formato"}), 404
    cache_file = _thumb_cache_path(abs_path, "EDITPROXY-JPEG")
    if not cache_file.exists():
        try:
            with _render_once(str(cache_file)):
                if not cache_file.exists():
                    if ext in RAW_EXTS:
                        src, _, _ = _lc_input(abs_path)     # la vista previa grande del RAW
                    else:
                        src = abs_path
                    with _user_decode():
                        data = _edit_proxy_bytes(src, EDIT_PROXY_SIDE)
                    _cache_store(cache_file, data)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    if request.headers.get("If-None-Match") == cache_file.stem:
        resp = app.response_class(status=304)
    else:
        resp = send_file(str(cache_file), mimetype="image/jpeg")
    resp.headers["ETag"] = cache_file.stem
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Orientation"] = str(_read_orientation(abs_path) or 1)
    return resp

def _save_edit_jpeg_bytes(data, abs_path, dest, kind="editar", params=None):
    """Escribe un JPEG ya codificado como edicion de abs_path, con los
    metadatos del original (EXIF incrustado sin recomprimir; XMP/IPTC con
    ExifTool solo si los hay). Mismo esquema temporal + replace que _save_edit."""
    tmp = dest.with_name("." + dest.name + ".edit_tmp.jpg")
    exif = _source_exif(abs_path)
    try:
        with open(str(tmp), "wb") as f:
            f.write(data)
        if exif:
            try:
                piexif.insert(exif, str(tmp))
            except Exception:
                exif = None
        if _needs_metadata_copy(abs_path, exif is not None):
            _copy_metadata(abs_path, tmp)
        if dest == abs_path:
            _orig_backup(abs_path, kind, params)
        os.replace(str(tmp), str(dest))
    except Exception:
        _discard(tmp)
        raise
    _trigger_reindex(dest)
    _evict_thumb_cache(dest)
    _evict_thumb_cache(abs_path)
    try:
        # Miniatura y vista previa listas: leer un JPEG a 1/8 con draft es barato
        with Image.open(str(dest)) as im:
            _draft(im, (PREVIEW_MAX, PREVIEW_MAX))
            im.load()
            _prewarm_cache(im, dest)
    except Exception:
        pass
    _index_stale(dest)

@app.route("/api/edit_upload", methods=["POST"])
def edit_upload():
    rel = request.form.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.is_file():
        return jsonify({"error": "la foto no existe"}), 404
    up = request.files.get("file")
    if not up:
        return jsonify({"error": "sin archivo"}), 400
    data = up.read(LC_UPLOAD_MAX + 1)
    if len(data) > LC_UPLOAD_MAX:
        return jsonify({"error": "archivo demasiado grande"}), 400
    try:
        params = json.loads(request.form.get("params") or "null")
    except ValueError:
        params = None
    try:
        return jsonify(_store_edit_result(data, abs_path, params))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500

def _store_edit_result(data, abs_path, params):
    """Guarda el resultado del motor (JPEG o PNG) como edicion de abs_path,
    venga del navegador o del revelado en el NAS."""
    dest, derived = _edit_destination(abs_path)
    if data[:3] == b"\xff\xd8\xff" and dest.suffix.lower() in (".jpg", ".jpeg"):
        _save_edit_jpeg_bytes(data, abs_path, dest, "editar", params)
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        with _user_decode():
            img = Image.open(io.BytesIO(data))
            img.load()
            # El motor siempre devuelve RGBA: un alfa opaco no se guarda
            if img.mode == "RGBA" and img.getchannel("A").getextrema() == (255, 255):
                img = img.convert("RGB")
            dest, derived = _save_edit(img, abs_path, "editar", params)
    else:
        raise ValueError("formato de edicion inesperado")
    root = _work_root()
    return {"ok": True, "lossless": False, "derived": derived,
            "name": dest.name, "path": str(dest.relative_to(root))}

# ── Revelado en el NAS ───────────────────────────────────────────────────────
# Guardar una edicion es revelar la foto ENTERA en coma flotante: 24 Mpx piden
# ~1,5 GB. En un movil eso tumbaba el editor (Safari mata la pestana) y la
# salida era guardar mas pequena. Ahora el NAS lo hace con el MISMO motor,
# compilado para el (lc-export, ver lightcraft-bridge/src/bin/lc_export.rs;
# misma salida que el navegador: medido, 0,002 niveles de diferencia media).
# El movil solo manda los ajustes y las mascaras de la IA, cierra el editor y
# sigue: el revelado va de fondo y la galeria se actualiza al terminar.
# Si el NAS no tiene el programa o le falta memoria, contesta "fallback" y el
# navegador lo hace como antes.
LC_EXPORT_BIN = os.environ.get("LC_EXPORT_BIN") or shutil.which("lc-export")
LC_BYTES_PER_PX = 72          # medido: 24 Mpx -> 1,5 GB de pico
LC_DEV_TIMEOUT = 600
_lc_dev_lock = threading.Lock()           # de una en una: cada una pide mucha memoria
_lc_jobs = {}
_lc_jobs_lock = threading.Lock()

def _mem_libre():
    """Memoria que puede usar el contenedor (la del sistema y, si hay, su tope)."""
    libre = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    libre = int(line.split()[1]) * 1024
                    break
    except OSError:
        pass
    try:
        with open("/sys/fs/cgroup/memory.max") as f:
            tope = f.read().strip()
        if tope != "max":
            with open("/sys/fs/cgroup/memory.current") as f:
                usado = int(f.read().strip())
            resto = int(tope) - usado
            libre = resto if libre is None else min(libre, resto)
    except (OSError, ValueError):
        pass
    return libre

def _lc_input(abs_path):
    """(fichero que lee el motor, orientacion, temporal a borrar o None)."""
    ext = abs_path.suffix.lower()
    if ext in LC_NATIVE_EXTS:
        return str(abs_path), _read_orientation(abs_path) or 1, None
    if ext in RAW_EXTS:
        cache_file = _thumb_cache_path(abs_path, "EDITSRC-JPEG")
        if not cache_file.exists():
            data = _extract_raw_preview(abs_path)
            if not data:
                raise ValueError("no se pudo leer la vista previa del RAW")
            _cache_store(cache_file, data)
        return str(cache_file), _read_orientation(abs_path) or 1, None
    # HEIC y compania: a PNG ya orientado, como /api/edit_source
    with _user_decode():
        img = _open_for_edit(abs_path)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        tmp = os.path.join(TMP_DIR, "lc_%s.png" % uuid.uuid4().hex)
        img.save(tmp, format="PNG", compress_level=1)
    return tmp, 1, tmp

def _lc_develop(job, abs_path, st, mattes, params=None):
    work = os.path.join(TMP_DIR, "lc_" + job)
    os.makedirs(work, exist_ok=True)
    temporal = None
    try:
        # Guardar una edicion es lo que el usuario esta esperando: mientras se
        # revela, la preparacion de miniaturas de fondo se aparta. Si no, sus
        # cuatro hilos se quedaban con la CPU del NAS y con la memoria libre
        # que el revelado comprueba antes de empezar.
        with _lc_dev_lock, _user_busy():
            src, orient, temporal = _lc_input(abs_path)
            dest, _ = _edit_destination(abs_path)
            png = dest.suffix.lower() not in (".jpg", ".jpeg")
            with open(os.path.join(work, "st.json"), "w") as f:
                json.dump(st, f)
            cmd = [LC_EXPORT_BIN, src, os.path.join(work, "out"), str(orient), "95",
                   "1" if png else "0", os.path.join(work, "st.json")]
            for i, m in enumerate(mattes):
                raw = os.path.join(work, "m%d.raw" % i)
                with open(raw, "wb") as f:
                    f.write(base64.b64decode(m["data"]))
                cmd += [str(m["kind"]), str(int(m["w"])), str(int(m["h"])), raw]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=LC_DEV_TIMEOUT)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or "").strip() or "el revelado fallo (codigo %d)" % r.returncode)
            with open(os.path.join(work, "out"), "rb") as f:
                data = f.read()
        res = _store_edit_result(data, abs_path, params if params is not None else st)
        with _lc_jobs_lock:
            _lc_jobs[job].update(state="done", result=res, at=time.time())
    except Exception as e:
        with _lc_jobs_lock:
            _lc_jobs[job].update(state="error", error=str(e), at=time.time())
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if temporal:
            _discard(Path(temporal))

@app.route("/api/edit_develop", methods=["POST"])
def edit_develop():
    """Revela y guarda una edicion en el NAS (ver arriba). Contesta enseguida
    con un id; el resultado se pregunta en /api/edit_develop/status."""
    if not LC_EXPORT_BIN:
        return jsonify({"fallback": True, "error": "sin revelado en el NAS"}), 501
    data = request.get_json(silent=True) or {}
    abs_path = _resolve_path(data.get("path", ""))
    if abs_path is None or not abs_path.is_file():
        return jsonify({"error": "la foto no existe"}), 404
    st = data.get("st")
    mattes = data.get("mattes") or []
    if not isinstance(st, dict) or not isinstance(mattes, list):
        return jsonify({"error": "ajustes no validos"}), 400
    # Memoria: los pixeles de la foto por lo que pide cada uno
    try:
        with Image.open(str(abs_path)) as im:
            w, h = im.size
    except Exception:
        w, h = 6000, 4000              # RAW y raros: se supone una foto grande
    libre = _mem_libre()
    if libre is not None and w * h * LC_BYTES_PER_PX > libre * 0.9:
        return jsonify({"fallback": True, "error": "el NAS no tiene memoria libre para revelarla"}), 503
    job = uuid.uuid4().hex[:16]
    with _lc_jobs_lock:
        # Los terminados hace mas de una hora sobran
        for k in [k for k, v in _lc_jobs.items() if v.get("at") and time.time() - v["at"] > 3600]:
            _lc_jobs.pop(k, None)
        _lc_jobs[job] = {"state": "running", "path": data.get("path", "")}
    threading.Thread(target=_lc_develop, args=(job, abs_path, st, mattes, data.get("params")),
                     daemon=True).start()
    return jsonify({"job": job, "state": "running"}), 202

@app.route("/api/edit_develop/status")
def edit_develop_status():
    with _lc_jobs_lock:
        j = dict(_lc_jobs.get(request.args.get("job", ""), {}))
    if not j:
        return jsonify({"error": "trabajo desconocido"}), 404
    j.pop("at", None)
    return jsonify(j)

def _index_status_dict():
    return {
        "scanning": bool(_index_state["scanning"]),
        "pending": bool(_index_pendiente[0]),
        "done": _index_state["done"],
        "total": _index_state["total"],
        "updated_at": _index_state["at"],
    }

@app.route("/api/mkdir", methods=["POST"])
def make_dir():
    """Crea una carpeta dentro de la carpeta de trabajo."""
    data = request.json or {}
    rel = (data.get("path") or "").strip()
    name = _safe_upload_name(data.get("name") or "")
    if not name:
        return jsonify({"error": "nombre no valido"}), 400
    parent = _resolve_path(rel)
    if parent is None or not parent.is_dir():
        return jsonify({"error": "la carpeta de destino no existe"}), 404
    target = parent / name
    if target.exists():
        return jsonify({"error": "ya existe una carpeta con ese nombre"}), 400
    try:
        target.mkdir()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    root = _work_root()
    return jsonify({"ok": True, "name": name, "path": str(target.relative_to(root))})

@app.route("/api/transfer", methods=["POST"])
def transfer_files():
    """
    Mueve o copia fotos a otra carpeta.
    Mover es una operacion de sistema de archivos; copiar duplica el archivo
    byte a byte (copy2 conserva ademas las fechas). En ningun caso se abre ni
    se recodifica la imagen.
    """
    data = request.json or {}
    files = data.get("files", [])
    mode = "copy" if data.get("mode") == "copy" else "move"
    dest = _resolve_path((data.get("dest") or "").strip())
    if dest is None or not dest.is_dir():
        return jsonify({"error": "la carpeta de destino no existe"}), 404
    if not files:
        return jsonify({"error": "sin archivos"}), 400

    ok, errors = [], []
    for rel in files:
        src = _resolve_path(rel)
        if src is None or not src.exists() or not src.is_file():
            errors.append({"file": rel, "error": "no existe o ruta invalida"})
            continue
        if src.parent == dest:
            errors.append({"file": src.name, "error": "ya esta en esa carpeta"})
            continue
        try:
            target = _unique_target(dest, src.name)
            m0 = _mtime(src)
            if mode == "copy":
                shutil.copy2(str(src), str(target))
                _cache_carry(src, m0, target, copy=True)
                _index_copy(src, target)
            else:
                shutil.move(str(src), str(target))
                _cache_carry(src, m0, target)     # misma foto: sus miniaturas la siguen
                _index_move(src, target)
            _trigger_reindex(target)
            ok.append({"file": rel, "name": src.name, "new": target.name})
        except Exception as e:
            errors.append({"file": src.name, "error": str(e)})
    root = _work_root()
    return jsonify({"ok": ok, "errors": errors, "dest": str(dest.relative_to(root))})

@app.route("/api/gps_map")
def gps_map():
    """
    Coordenadas de las fotos de una carpeta (y sus subcarpetas) para el mapa.
    Se resuelve con UNA sola llamada a ExifTool sobre el arbol: lanzar un
    proceso por foto seria inviable con miles de archivos.
    """
    rel = request.args.get("path", "")
    base = _resolve_path(rel)
    if base is None or not base.is_dir():
        return jsonify({"error": "la carpeta no existe"}), 404
    root = _work_root()

    # Se responde con lo que el indice ya sabe (instantaneo) y se pide un
    # repaso en segundo plano: la interfaz va completando el mapa sola
    _index_request(root)
    photos = []
    for path, lat, lon, date, mtime, rating, redo, lens, colors in _index_photos(base):
        try:
            relative = Path(path).relative_to(root)
        except Exception:
            continue
        folder = str(relative.parent)
        photos.append({
            "path": str(relative),
            "name": os.path.basename(path),
            "folder": "" if folder == "." else folder,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "date": date or "",
            # La galeria ordena y filtra por fecha de archivo: asi un grupo del
            # mapa se puede abrir como un album sin volver a leer nada
            "mtime": mtime or 0,
            "ext": os.path.splitext(path)[1].lower(),
            "rating": _clamp_rating(rating) or 0,
            "redo": 1 if redo else 0,
            "lens": lens or "",
            "colors": colors or "",
        })
    return jsonify({
        "photos": photos,
        "total": _index_count(base),
        "with_gps": len(photos),
        "index": _index_status_dict(),
    })

@app.route("/api/index_status")
def index_status():
    """Como va el indice, para que la interfaz avise y se refresque sola."""
    return jsonify(_index_status_dict())

@app.route("/api/auto_edit", methods=["POST"])
def auto_edit_files():
    """
    Aplica el "Auto restaurar" a varias fotos de una vez: para cada una se
    calculan sus propios niveles por canal y su relleno de sombras. Recodifica
    y sobrescribe el original (la interfaz avisa antes); los RAW generan un
    JPEG derivado y quedan intactos.
    """
    data = request.json or {}
    files = data.get("files", [])
    if not files:
        return jsonify({"error": "sin archivos"}), 400
    try:
        sharpen = max(-100.0, min(150.0, float(data.get("sharpen") or 0)))
    except (TypeError, ValueError):
        sharpen = 0.0

    ok, errors = [], []
    root = _work_root()
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists() or not path.is_file():
            errors.append({"file": rel, "error": "no existe o ruta invalida"})
            continue
        if path.suffix.lower() not in SUPPORTED_EXTS:
            errors.append({"file": path.name, "error": "formato no soportado"})
            continue
        try:
            with _user_decode():
                img = _open_for_edit(path)
                adj = _auto_levels(_downscaled(img, (512, 512)))
                img = _apply_sharpen(img, sharpen)
                img = _apply_adjustments(img, adj)
                dest, derived = _save_edit(img, path, "auto restaurar",
                                           {"adj": adj, "sharpen": sharpen})
            ok.append({"name": path.name, "new": dest.name,
                       "path": str(dest.relative_to(root)), "derived": derived})
        except Exception as e:
            errors.append({"file": path.name, "error": str(e)})
    return jsonify({"ok": ok, "errors": errors})

@app.route("/api/missing_gps")
def missing_gps():
    rel = request.args.get("path", "")
    base = _resolve_path(rel)
    if base is None or not base.exists():
        return jsonify({"error": "no existe", "files": []}), 404
    root = _work_root()
    # Del indice: antes esto lanzaba un ExifTool POR FOTO
    _index_request(root)
    found = []
    rootp = str(root).rstrip("/") + "/"
    vistos = {}            # carpeta -> nombres que hay (un listado por carpeta,
                           # no un stat por foto: en el NAS cada uno es un viaje)
    for path, mtime, date, rating, redo, lens, colors in _index_without_gps(base):
        if not path.startswith(rootp):
            continue
        carpeta, _, name = path.rpartition("/")
        nombres = vistos.get(carpeta)
        if nombres is None:
            try:
                nombres = vistos[carpeta] = set(os.listdir(carpeta))
            except OSError:
                nombres = vistos[carpeta] = set()
        if name not in nombres:
            continue
        relative = path[len(rootp):]
        found.append({
            "name": name,
            "path": relative,
            "ext": os.path.splitext(name)[1].lower(),
            "folder": relative.rpartition("/")[0],
            "mtime": mtime if mtime and mtime > 0 else 0,
            "date": _ui_date(date),
            "rating": _clamp_rating(rating) or 0,
            "redo": 1 if redo else 0,
            "lens": lens or "",
            "colors": colors or "",
        })
    found.sort(key=lambda f: f["mtime"], reverse=True)
    return jsonify({"files": found, "count": len(found), "index": _index_status_dict()})

@app.route("/api/rename", methods=["POST"])
def rename_files():
    """
    Renombra archivos. SOLO cambia el nombre (operacion de sistema de archivos
    via Path.rename). NO abre, NO lee el contenido de pixel, NO reescribe la
    imagen. El archivo es identico byte a byte tras el renombrado.
    """
    data = request.get_json(silent=True) or {}
    fallback_name = str(data.get("location_name") or "").strip()
    files = data.get("files") or []
    ok, errors = [], []
    seen = {}
    geocode_cache = {}
    geo_down = False
    for rel in files:
        path = _resolve_path(rel)
        if path is None or not path.exists():
            errors.append({"file": rel, "error": "no existe o ruta invalida"})
            continue
        try:
            location_name = ""
            # El indice ya tiene coordenadas y fecha de casi todas las fotos:
            # antes se lanzaban DOS ExifTool por foto solo para leerlas
            known = _index_get(path)
            coords = None
            if known is not None:
                coords = (known["lat"], known["lon"]) if known["lat"] is not None else None
            else:
                coords = _get_coords(path)
            if coords:
                # El nombre del lugar se guarda para siempre: consultarlo cuesta
                # una peticion de red MAS un segundo de espera obligatoria, y
                # antes se repetia por cada coordenada distinta (a 11 m, casi
                # una por foto)
                cache_key = _place_key(coords[0], coords[1])
                name = geocode_cache.get(cache_key) or _place_cached(cache_key)
                if name is None and not geo_down:
                    rev = _reverse_geocode(coords[0], coords[1])
                    if rev:
                        name = rev
                        _place_store(cache_key, rev)
                        time.sleep(1)      # limite de uso de Nominatim
                    else:
                        geo_down = True    # sin red: no insistir con el resto
                if name:
                    location_name = name
                    geocode_cache[cache_key] = name
            if not location_name and fallback_name:
                location_name = fallback_name
            if not location_name:
                location_name = "sin-ubicacion"
            location_name = re.sub(r'[^\w\s-]', '', location_name).strip()
            location_name = re.sub(r'\s+', '_', location_name)
            if known is not None:
                dt_raw = known["date"]
            else:
                # La fecha de la foto mirando TODOS los campos: un JPEG de un
                # editor puede tenerla solo en XMP y antes se renombraba con la
                # fecha de hoy como si no tuviera ninguna
                leido = _read_photo_dates_batch([path]).get(os.path.realpath(str(path)))
                dt_raw = (leido or {}).get("fecha", "")
            # Un valor que no sea una fecha no puede acabar en el nombre
            dt_raw = _clean_date(dt_raw)
            if dt_raw:
                dt = dt_raw.replace(":", "-", 2).replace(" ", "_").replace(":", "-")
            else:
                dt = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            base_name = dt + "_" + location_name
            ext = path.suffix
            candidate = path.parent / (base_name + ext)
            counter = 2
            # La propia foto no cuenta como "ocupado": si ya se llama asi (o
            # asi con su sufijo), renombrarla otra vez le ponia un _2 nuevo
            while candidate != path and (candidate.exists() or str(candidate) in seen.values()):
                candidate = path.parent / (base_name + "_" + str(counter) + ext)
                counter += 1
            seen[rel] = str(candidate)
            if candidate == path:
                ok.append({"old": path.name, "new": candidate.name})
                continue
            m0 = _mtime(path)
            path.rename(candidate)
            _cache_carry(path, m0, candidate)     # misma foto: sus miniaturas la siguen
            _index_move(path, candidate)
            ok.append({"old": path.name, "new": candidate.name})
        except Exception as e:
            errors.append({"file": path.name, "error": str(e)})
    return jsonify({"ok": ok, "errors": errors})

def _entero(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0

@app.route("/api/send_report", methods=["POST"])
def send_report():
    # Sin destinatario no hay nada que montar ni que enviar
    if not SMTP_PASS or not str(_load_settings().get("recipient_email") or "").strip():
        return jsonify({"ok": True, "sent": False})
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "Operacion")
    folder = str(data.get("folder") or "")
    ok_count = _entero(data.get("ok_count"))
    err_count = _entero(data.get("err_count"))
    total = _entero(data.get("total"))
    err_files = [str(x) for x in (data.get("err_files") or [])]
    ts = datetime.now().strftime("%d/%m/%Y %H:%M")

    status = "OK" if err_count == 0 else "CON ERRORES"
    subject = "GeoTagger: " + re.sub(r"[\r\n]+", " ", action) + " " + status + " (" + str(total) + " archivos)"

    body = "<div style='font-family:system-ui;max-width:500px;margin:0 auto;'>"
    body += "<h2 style='color:#1a73e8;'>GeoTagger — Reporte</h2>"
    body += "<table style='width:100%;border-collapse:collapse;'>"
    body += "<tr><td style='padding:8px;color:#888;'>Accion</td><td style='padding:8px;font-weight:600;'>" + html.escape(action) + "</td></tr>"
    body += "<tr><td style='padding:8px;color:#888;'>Carpeta</td><td style='padding:8px;'>" + html.escape(folder or "Raiz") + "</td></tr>"
    body += "<tr><td style='padding:8px;color:#888;'>Fecha</td><td style='padding:8px;'>" + ts + "</td></tr>"
    body += "<tr><td style='padding:8px;color:#888;'>Total</td><td style='padding:8px;'>" + str(total) + " archivos</td></tr>"
    body += "<tr><td style='padding:8px;color:#888;'>Exitosos</td><td style='padding:8px;color:#34a853;font-weight:600;'>" + str(ok_count) + "</td></tr>"
    body += "<tr><td style='padding:8px;color:#888;'>Errores</td><td style='padding:8px;color:" + ("#ea4335" if err_count > 0 else "#34a853") + ";font-weight:600;'>" + str(err_count) + "</td></tr>"
    body += "</table>"
    if err_files:
        body += "<h3 style='color:#ea4335;margin-top:16px;'>Archivos con error:</h3><ul>"
        for ef in err_files[:20]:
            body += "<li style='font-size:0.9em;'>" + html.escape(ef) + "</li>"
        if len(err_files) > 20:
            body += "<li>... y " + str(len(err_files) - 20) + " mas</li>"
        body += "</ul>"
    body += "</div>"

    # De fondo: el servidor de correo puede tardar segundos (o no contestar) y
    # quien espera no es el correo, es la galeria
    threading.Thread(target=_send_report, args=(subject, body), daemon=True).start()
    return jsonify({"ok": True, "sent": True})

@app.route("/api/delete", methods=["POST"])
def delete_files():
    """Elimina los archivos indicados de forma permanente."""
    data = request.get_json(silent=True) or {}
    files = data.get("files", [])
    ok, errors = [], []
    paths = []             # las rutas, no solo los nombres: con subcarpetas a la
                           # vista puede haber dos fotos que se llamen igual
    for rel in files:
        path = _resolve_path(rel)
        if path is None:
            errors.append({"file": rel, "path": rel, "error": "ruta inválida"})
            continue
        if not path.exists() or not path.is_file():
            errors.append({"file": rel, "path": rel, "error": "no existe"})
            continue
        try:
            _evict_thumb_cache(path)
            path.unlink()
            _index_forget(path)
            ok.append(path.name)
            paths.append(rel)
        except Exception as e:
            errors.append({"file": path.name, "path": rel, "error": str(e)})
    return jsonify({"ok": ok, "paths": paths, "errors": errors})

# ── Rostros: API (ver ROSTROS) ───────────────────────────────────────────────
def _faces_like(root):
    prefix = str(root).rstrip(os.sep) + os.sep
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

def _faces_status_dict():
    root = _work_root()
    conn = _faces_db()
    like = _faces_like(root)
    one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    analyzed = one("SELECT COUNT(*) FROM faces_photos WHERE path LIKE ? ESCAPE '\\'", like)
    faces = one("SELECT COUNT(*) FROM faces WHERE path LIKE ? ESCAPE '\\'", like)
    # Fotos del indice que el Linux aun no ha visto, o que cambiaron despues
    # (editadas, giradas): son las que tocara analizar en la proxima pasada
    pending = one(
        "SELECT COUNT(*) FROM photos p LEFT JOIN faces_photos f ON f.path = p.path "
        "WHERE p.path LIKE ? ESCAPE '\\' AND (f.path IS NULL OR f.size IS NOT p.size "
        "OR ABS(COALESCE(f.mtime, 0) - COALESCE(p.mtime, 0)) > 2)", like)
    persons = one("SELECT COUNT(*) FROM persons")
    named = one("SELECT COUNT(*) FROM persons WHERE name IS NOT NULL AND name != ''")
    shared = _faces_shared_path(root)
    return {
        "analyzed": analyzed, "faces": faces, "pending": pending,
        "persons": persons, "named": named,
        "last_import": _faces_meta_get("faces_last_import"),
        "embedding": _faces_meta_get("faces_embedding"),
        "shared_file": _faces_rel(shared, Path(NAS_ROOT).resolve()) or str(shared),
        "shared_exists": shared.is_file(),
        "work_root": _work_root_rel(),
        "format": FACES_FORMAT, "version": FACES_VERSION,
    }

@app.route("/api/faces/status")
def faces_status():
    return jsonify(_faces_status_dict())

@app.route("/api/faces/import", methods=["POST"])
def faces_import():
    """Recibe el fichero que genero el equipo Linux y lo fusiona."""
    up = request.files.get("file")
    if not up or not up.filename:
        return jsonify({"error": "sin fichero"}), 400
    if not _faces_lock.acquire(blocking=False):
        return jsonify({"error": "ya hay una importacion en marcha"}), 409
    try:
        try:
            data = _faces_read_upload(up.stream)
        except json.JSONDecodeError as e:
            return jsonify({"error": "el fichero no es un JSON valido (%s)" % e}), 400
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            return jsonify({"error": "no se pudo leer el fichero: %s" % e}), 400
        root = _work_root()
        try:
            summary = _faces_import(data, root)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        del data
        # Copia fusionada en el NAS para la siguiente pasada del Linux
        try:
            _faces_export(_faces_shared_path(root), root)
            summary["shared_ok"] = True
        except Exception as e:
            summary["shared_ok"] = False
            summary["shared_error"] = str(e)
        _release_memory()
        summary["status"] = _faces_status_dict()
        return jsonify(summary)
    finally:
        _faces_lock.release()

@app.route("/api/faces/export")
def faces_export():
    """Descarga el estado fusionado (lo mismo que hay en .geotagger/)."""
    root = _work_root()
    try:
        dest = _faces_export(_faces_shared_path(root), root)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return send_file(str(dest), as_attachment=True, download_name=FACES_SHARED_FILE,
                     mimetype="application/gzip")

@app.route("/api/faces/photo")
def faces_photo():
    """Caras de una foto (para pintarlas en el visor mas adelante)."""
    abs_path = _resolve_path(request.args.get("path", ""))
    if abs_path is None or not abs_path.is_file():
        return jsonify({"error": "no existe"}), 404
    conn = _faces_db()
    row = conn.execute("SELECT size, mtime, analyzed_at FROM faces_photos WHERE path = ?",
                       (str(abs_path),)).fetchone()
    if not row:
        return jsonify({"analyzed": False, "faces": []})
    st = abs_path.stat()
    stale = row[0] != st.st_size or abs(int(row[1] or 0) - int(st.st_mtime)) > 2
    faces = [{"id": r[0], "box": [r[1], r[2], r[3], r[4]], "score": r[5],
              "person": r[6], "name": r[7]}
             for r in conn.execute(
                 "SELECT f.id, f.x, f.y, f.w, f.h, f.score, f.person, p.name FROM faces f "
                 "LEFT JOIN persons p ON p.id = f.person WHERE f.path = ?", (str(abs_path),))]
    return jsonify({"analyzed": True, "stale": stale, "analyzed_at": row[2], "faces": faces})

@app.route("/api/faces/persons")
def faces_persons():
    conn = _faces_db()
    like = _faces_like(_work_root())
    rows = conn.execute(
        "SELECT p.id, p.name, p.cover, COUNT(f.id), COUNT(DISTINCT f.path) FROM persons p "
        "LEFT JOIN faces f ON f.person = p.id AND f.path LIKE ? ESCAPE '\\' "
        "GROUP BY p.id ORDER BY COUNT(f.id) DESC", (like,)).fetchall()
    return jsonify({"persons": [{"id": r[0], "name": r[1], "cover": r[2],
                                 "faces": r[3], "photos": r[4]} for r in rows]})

@app.route("/api/faces/person", methods=["POST"])
def faces_person():
    """Pone (o quita) nombre a una persona. Queda marcado como nombre local:
    las importaciones siguientes no lo pisan y el Linux lo recibe en la copia
    de .geotagger/ para seguir usando el mismo id."""
    data = request.json or {}
    pid = str(data.get("id") or "").strip()
    if not pid:
        return jsonify({"error": "falta el id"}), 400
    name = str(data.get("name") or "").strip() or None
    conn = _faces_db()
    with _index_write:
        cur = conn.execute("UPDATE persons SET name = ?, name_local = ? WHERE id = ?",
                           (name, 1 if name else 0, pid))
        conn.commit()
    if not cur.rowcount:
        return jsonify({"error": "persona desconocida"}), 404
    return jsonify({"ok": True, "id": pid, "name": name})

@app.route("/api/download")
def download_file():
    """Descarga el archivo original sin modificarlo. Con inline=1 se sirve
    para mostrarlo (el visor lo usa al ampliar: mas detalle que la vista previa)."""
    rel = request.args.get("path", "")
    abs_path = _resolve_path(rel)
    if abs_path is None or not abs_path.exists() or not abs_path.is_file():
        return "", 404
    if request.args.get("inline") == "1":
        return send_file(str(abs_path), conditional=True, max_age=0)
    return send_file(str(abs_path), as_attachment=True, download_name=abs_path.name)

@app.route("/api/download_zip", methods=["POST"])
def download_zip():
    """
    Crea un ZIP con los archivos seleccionados y lo sirve como descarga.
    Usa ZIP_STORED (sin comprimir) porque los RAW ya están comprimidos;
    evita consumo innecesario de CPU en el NAS.

    El ZIP se monta EN DISCO. Armandolo en memoria, veinte fotos de 25 MB eran
    medio giga retenido en el contenedor hasta que el navegador terminara de
    bajarlo, que con una conexion lenta puede ser un buen rato.
    """
    data = request.get_json(silent=True) or {}
    files = data.get("files", [])
    if not files:
        return jsonify({"error": "sin archivos"}), 400

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fd, tmp_path = tempfile.mkstemp(prefix="zip_", suffix=".zip", dir=TMP_DIR)
    os.close(fd)
    try:
        # strict_timestamps=False: el formato ZIP no admite fechas anteriores
        # a 1980 y una sola foto antigua (la app pone al archivo la fecha de la
        # foto) tiraba la descarga entera
        seen_names = set()
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED,
                             allowZip64=True, strict_timestamps=False) as zf:
            for rel in files:
                path = _resolve_path(rel)
                if not path or not path.exists() or not path.is_file():
                    continue
                # El nombre con sufijo tambien puede estar cogido (IMG.jpg de
                # dos carpetas y ademas un IMG_2.jpg): se busca uno libre de
                # verdad, sin distinguir mayusculas porque Windows no lo hace
                name, n = path.name, 2
                while name.lower() in seen_names:
                    name = path.stem + "_" + str(n) + path.suffix
                    n += 1
                seen_names.add(name.lower())
                zf.write(str(path), name)
    except Exception as e:
        _discard(tmp_path)
        return jsonify({"error": str(e)}), 500

    # El temporal se borra AHORA, con la descarga todavia por delante: en Linux
    # el archivo sigue existiendo mientras alguien lo tenga abierto, asi que el
    # ZIP se sirve entero y el espacio se libera solo al terminar. Pase lo que
    # pase -que el navegador cancele, que se caiga el contenedor- no queda
    # basura en el disco del NAS.
    try:
        handle = open(tmp_path, "rb")
        size = os.fstat(handle.fileno()).st_size
    except OSError as e:
        _discard(tmp_path)
        return jsonify({"error": str(e)}), 500
    _discard(tmp_path)
    resp = send_file(
        handle,
        mimetype="application/zip",
        as_attachment=True,
        download_name="GeoTagger_" + ts + ".zip"
    )
    # Sin ruta que mirar, send_file no sabe cuanto ocupa y manda la respuesta
    # "a trozos", sin tamano: el navegador se queda sin barra de progreso y sin
    # tiempo estimado. Se lo decimos nosotros, que el descriptor sigue abierto.
    resp.content_length = size
    return resp

def _discard(path):
    """Borra un temporal sin quejarse si ya no esta."""
    try:
        os.unlink(str(path))
    except OSError:
        pass

def _clean_tmp_dir():
    """Temporales que quedaron de una descarga cortada o de un reinicio."""
    try:
        for f in Path(TMP_DIR).iterdir():
            if f.is_file():
                _discard(f)
    except Exception:
        pass

_clean_tmp_dir()

def _safe_upload_name(filename):
    """Limpia el nombre de un archivo subido.
    - Elimina cualquier componente de ruta (solo se queda con el nombre base).
    - Sustituye caracteres invalidos por '-'.
    - Evita nombres ocultos o reservados (que empiecen por '.' o '@').
    Devuelve None si el nombre resultante no es utilizable."""
    if not filename:
        return None
    # Descartar cualquier ruta que pudiera venir en el nombre (../, C:\, etc.)
    name = os.path.basename(filename.replace("\\", "/")).strip()
    name = re.sub(r'[:\*\?"<>\|]', '-', name)
    while name.startswith(".") or name.startswith("@"):
        name = name[1:]
    name = name.strip()
    if not name or name in (".", ".."):
        return None
    return name

@app.route("/api/upload", methods=["POST"])
def upload_files():
    """
    Guarda las fotos subidas en la carpeta de destino indicada.
    Escribe el stream recibido TAL CUAL en disco (file.save copia byte a byte);
    NO recomprime ni re-codifica la imagen, respetando el principio de la app.
    Si un nombre ya existe, se anade un sufijo numerico para no sobrescribir.
    """
    rel = request.form.get("path", "")
    dest = _resolve_path(rel)
    if dest is None:
        return jsonify({"error": "ruta invalida"}), 400
    if not dest.exists() or not dest.is_dir():
        return jsonify({"error": "la carpeta de destino no existe"}), 404

    uploaded = request.files.getlist("files")
    if not uploaded:
        return jsonify({"error": "sin archivos"}), 400

    ok, errors = [], []
    for f in uploaded:
        if not f or not f.filename:
            continue
        name = _safe_upload_name(f.filename)
        if not name:
            errors.append({"file": f.filename, "error": "nombre invalido"})
            continue
        ext = Path(name).suffix.lower()
        if ext not in UPLOAD_EXTS:
            errors.append({"file": name, "error": "formato no soportado"})
            continue
        stem = Path(name).stem
        candidate = dest / name
        counter = 2
        while candidate.exists():
            candidate = dest / (stem + "_" + str(counter) + ext)
            counter += 1
        try:
            f.save(str(candidate))
            _trigger_reindex(candidate)
            ok.append(candidate.name)
        except Exception as e:
            _discard(candidate)            # nada de fotos a medias en la carpeta
            errors.append({"file": name, "error": str(e)})

    if ok:
        _index_request(_work_root(), force=True)   # las nuevas entran en el indice
    return jsonify({"ok": ok, "errors": errors})

if __name__ == "__main__":
    # threaded=True allows Flask to handle multiple thumbnail requests concurrently
    # instead of queuing them one-by-one (critical for gallery performance)
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
