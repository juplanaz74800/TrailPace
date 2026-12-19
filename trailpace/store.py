"""Emplacements des données de l'utilisateur.

En local : tout vit dans `data/`.
Sur Vercel (serverless) : cache local temporaire dans `/tmp/trailpace`, persistance durable
dans Neon Postgres (`documents`, `activity_files`, `jobs`) et Vercel Blob privé (`course.gpx`, `activities/*`).
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from . import cloud

DATA = "/tmp/trailpace" if cloud.is_serverless() else "data"
GPX = f"{DATA}/course.gpx"
FIT_DIR = f"{DATA}/activities"
OSM_CACHE = f"{DATA}/osm_cache.json"
PROFILE_CACHE = f"{DATA}/profile.json"
AIDS = f"{DATA}/aids.json"
SETTINGS = f"{DATA}/settings.json"
NUTRITION = f"{DATA}/nutrition.json"
INTERVALS = f"{DATA}/intervals.json"
CATALOG_USER = f"{DATA}/catalog.csv"
WEATHER_CACHE = f"{DATA}/weather_cache.json"
START_CACHE = f"{DATA}/.start_cache.json"
DEFAULT_SETTINGS = {"window_days": 365}          # 0 = toute l'archive

ACTIVITY_EXT = (".fit", ".tcx", ".gpx")
MAX_FILE_BYTES = 150 * 1024 * 1024
MAX_ZIP_TOTAL = 2 * 1024 ** 3
MAX_ZIP_FILES = 6000

_GPX_META_KEY = "course_gpx_meta"


def ensure():
    os.makedirs(FIT_DIR, exist_ok=True)


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _doc_key(path: str) -> str:
    return os.path.basename(path)


# ------------------------------------------------------------------ documents texte / JSON (Postgres + cache local)
def doc_exists(path: str) -> bool:
    if os.path.exists(path):
        return True
    if cloud.db_enabled():
        return cloud.doc_exists(_doc_key(path))
    return False


def doc_mtime(path: str):
    if cloud.db_enabled():
        mt = cloud.doc_mtime(_doc_key(path))
        if mt is not None:
            return mt
    if os.path.exists(path):
        return os.path.getmtime(path)
    return None


def doc_read(path: str):
    """Lit un document texte (local ou Postgres). Hydrate le fichier local si nécessaire."""
    if os.path.exists(path):
        if not cloud.db_enabled():
            with open(path, encoding="utf-8") as f:
                return f.read()
        # Sur Vercel, vérifier si Postgres est plus récent (ou lire directement)
        row = cloud.doc_get(_doc_key(path))
        if row is not None:
            content, _ = row
            return content
        with open(path, encoding="utf-8") as f:
            return f.read()
    if cloud.db_enabled():
        row = cloud.doc_get(_doc_key(path))
        if row is not None:
            content, _ = row
            try:
                os.makedirs(os.path.dirname(path) or DATA, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
            except OSError:
                pass
            return content
    return None


def doc_write(path: str, content: str):
    os.makedirs(os.path.dirname(path) or DATA, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    if cloud.db_enabled():
        cloud.doc_put(_doc_key(path), content)


def doc_remove(path: str):
    remove(path)
    if cloud.db_enabled():
        cloud.doc_delete(_doc_key(path))


def read_json(path: str, default=None):
    txt = doc_read(path)
    if txt is None:
        return default
    try:
        return json.loads(txt)
    except ValueError:
        return default


def write_json(path: str, obj, ensure_ascii=False):
    doc_write(path, json.dumps(obj, ensure_ascii=ensure_ascii))


# ------------------------------------------------------------------ GPX de course (Blob privé + meta Postgres)
def _gpx_blob_path():
    return f"trailpace/{cloud.owner_id()}/course.gpx"


def gpx_exists() -> bool:
    if os.path.exists(GPX):
        return True
    if cloud.db_enabled():
        return cloud.doc_exists(_GPX_META_KEY)
    return False


def gpx_mtime():
    if cloud.db_enabled():
        mt = cloud.doc_mtime(_GPX_META_KEY)
        if mt is not None:
            return mt
    if os.path.exists(GPX):
        return os.path.getmtime(GPX)
    return None


def gpx_save_bytes(data: bytes):
    os.makedirs(DATA, exist_ok=True)
    with open(GPX, "wb") as f:
        f.write(data)
    if cloud.blob_enabled() and cloud.db_enabled():
        up = cloud.blob_put(_gpx_blob_path(), data, content_type="application/gpx+xml")
        cloud.doc_put(_GPX_META_KEY, json.dumps({
            "blob_url": up["url"],
            "blob_pathname": up["pathname"],
            "size_bytes": len(data),
            "updated_at": time.time(),
        }))


def gpx_hydrate() -> bool:
    """S'assure que `GPX` est présent sur le disque local (télécharge depuis Blob si absent ou périmé)."""
    if not cloud.db_enabled() or not cloud.blob_enabled():
        return os.path.exists(GPX)
    row = cloud.doc_get(_GPX_META_KEY)
    if row is None:
        return os.path.exists(GPX)
    raw_meta, updated_at = row
    if os.path.exists(GPX) and os.path.getmtime(GPX) >= float(updated_at) - 1:
        return True
    meta = json.loads(raw_meta)
    data = cloud.blob_get(meta.get("blob_url") or meta.get("blob_pathname"))
    if data is None:
        return False
    os.makedirs(DATA, exist_ok=True)
    with open(GPX, "wb") as f:
        f.write(data)
    return True


def gpx_remove():
    remove(GPX)
    if cloud.db_enabled():
        row = cloud.doc_get(_GPX_META_KEY)
        if row is not None and cloud.blob_enabled():
            try:
                meta = json.loads(row[0])
                cloud.blob_delete(meta.get("blob_url") or meta.get("blob_pathname"))
            except Exception:
                pass
        cloud.doc_delete(_GPX_META_KEY)


# ------------------------------------------------------------------ activités (Blob privé + index Postgres)
def _activity_blob_path(filename: str) -> str:
    return f"trailpace/{cloud.owner_id()}/activities/{filename}"


def activity_put_bytes(filename: str, data: bytes, ext: str):
    """Enregistre un fichier d'activité sur disque local et dans Vercel Blob + Postgres si actifs."""
    ensure()
    dest = os.path.join(FIT_DIR, filename)
    with open(dest, "wb") as f:
        f.write(data)
    if cloud.blob_enabled() and cloud.db_enabled():
        up = cloud.blob_put(_activity_blob_path(filename), data, content_type="application/octet-stream")
        cloud.activity_upsert(filename, up["pathname"], up["url"], len(data), ext)
    return dest


def activity_list_meta():
    if cloud.db_enabled():
        return cloud.activity_list()
    ensure()
    out = []
    for name in sorted(os.listdir(FIT_DIR)):
        p = os.path.join(FIT_DIR, name)
        if os.path.isfile(p):
            low = name.lower()
            base = low[:-3] if low.endswith(".gz") else low
            ext = os.path.splitext(base)[1]
            if ext in ACTIVITY_EXT:
                out.append({
                    "filename": name,
                    "size_bytes": os.path.getsize(p),
                    "ext": ext,
                    "created_at": os.path.getmtime(p),
                })
    return out


def activity_hydrate_all(progress=None):
    """Télécharge vers `/tmp/trailpace/activities` les fichiers d'activités manquants depuis Vercel Blob."""
    if not cloud.db_enabled() or not cloud.blob_enabled():
        return
    ensure()
    items = cloud.activity_list()
    todo = [it for it in items if not os.path.exists(os.path.join(FIT_DIR, it["filename"]))]
    if not todo:
        return
    if progress:
        progress(0.02, f"Chargement de {len(todo)} activité(s) depuis le stockage cloud…")

    def _dl(it):
        data = cloud.blob_get(it["blob_url"] or it["blob_pathname"])
        if data is None:
            return False
        dest = os.path.join(FIT_DIR, it["filename"])
        with open(dest, "wb") as f:
            f.write(data)
        return True

    with ThreadPoolExecutor(max_workers=6) as pool:
        for i, _ in enumerate(pool.map(_dl, todo), 1):
            if progress and (i == len(todo) or i % 10 == 0):
                progress(0.02 + 0.18 * (i / len(todo)), f"Chargement des activités… {i}/{len(todo)}")


def activity_clear_all():
    ensure()
    for name in os.listdir(FIT_DIR):
        p = os.path.join(FIT_DIR, name)
        if os.path.isfile(p):
            remove(p)
    if cloud.db_enabled():
        urls = cloud.activity_delete_all()
        if cloud.blob_enabled() and urls:
            cloud.blob_delete(urls)
