"""Synchronisation des activités depuis Intervals.icu (API v1, Basic Auth API_KEY)."""
import datetime
import gzip
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from . import store
from .fit_import import list_files

BASE = "https://intervals.icu/api/v1"
RUN_TYPES = {"Run", "TrailRun", "VirtualRun", "TrackRun"}


def load_config():
    if not os.path.exists(store.INTERVALS):
        return {}
    try:
        with open(store.INTERVALS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(athlete_id, api_key, last_sync=None):
    os.makedirs(store.DATA, exist_ok=True)
    cfg = load_config()
    cfg["athlete_id"] = (athlete_id or cfg.get("athlete_id") or "0").strip()
    if api_key:
        cfg["api_key"] = api_key.strip()
    if last_sync is not None:
        cfg["last_sync"] = last_sync
    with open(store.INTERVALS, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    return cfg


def clear_config():
    store.remove(store.INTERVALS)


def public_status():
    cfg = load_config()
    key = cfg.get("api_key") or ""
    return {
        "configured": bool(key),
        "athlete_id": cfg.get("athlete_id") or "0",
        "key_hint": ("••••" + key[-4:]) if len(key) >= 4 else ("••••" if key else ""),
        "last_sync": cfg.get("last_sync"),
    }


def _safe(name):
    s = re.sub(r"[^\w.\-]+", "_", name or "activite").strip("._") or "activite"
    return s[:80]


def _download_one(act_id, name, auth):
    url = f"{BASE}/activity/{act_id}/fit-file"
    r = requests.get(url, auth=auth, timeout=30)
    if r.status_code == 404:
        r = requests.get(f"{BASE}/activity/{act_id}/file", auth=auth, timeout=30)
    if r.status_code != 200 or not r.content:
        return None
    data = r.content
    ext = ".fit"
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except Exception:
            ext = ".fit.gz"
    dest = os.path.join(store.FIT_DIR, f"{act_id}_{_safe(name)}{ext}")
    with open(dest, "wb") as f:
        f.write(data)
    return dest


def sync(athlete_id=None, api_key=None, days=365, replace=False, progress=None):
    """Télécharge les activités de course à pied depuis Intervals.icu et retourne un résumé."""
    rep = progress or (lambda *a, **k: None)
    cfg = load_config()
    aid = (athlete_id or cfg.get("athlete_id") or "0").strip()
    key = (api_key or cfg.get("api_key") or "").strip()
    if not key:
        raise ValueError("Clé API Intervals.icu manquante.")

    save_config(aid, key)
    auth = ("API_KEY", key)
    today = datetime.date.today()
    oldest = (today - datetime.timedelta(days=int(days))).isoformat() if int(days) > 0 else "2015-01-01"
    newest = today.isoformat()

    rep(0.05, f"Connexion à Intervals.icu ({oldest} → {newest})…")
    try:
        r = requests.get(f"{BASE}/athlete/{aid}/activities",
                         params={"oldest": oldest, "newest": newest},
                         auth=auth, timeout=30)
    except requests.RequestException as e:
        raise ValueError(f"Erreur réseau Intervals.icu : {e}")

    if r.status_code in (401, 403):
        raise ValueError("Authentification refusée par Intervals.icu (vérifie ta clé API et ton Athlete ID).")
    if r.status_code == 404:
        raise ValueError(f"Athlète « {aid} » introuvable sur Intervals.icu.")
    if r.status_code != 200:
        raise ValueError(f"Erreur Intervals.icu (HTTP {r.status_code}).")

    acts = [a for a in r.json() if a.get("type") in RUN_TYPES and a.get("id")]
    store.ensure()
    if replace:
        for p in list_files(store.FIT_DIR):
            os.remove(p)

    existing_ids = set()
    for p in list_files(store.FIT_DIR):
        base = os.path.basename(p)
        if "_" in base:
            existing_ids.add(base.split("_", 1)[0])

    todo = [a for a in acts if str(a["id"]) not in existing_ids]
    if not todo:
        save_config(aid, key, last_sync=time.time())
        return {"found": len(acts), "downloaded": 0, "skipped": len(acts)}

    rep(0.15, f"Téléchargement de {len(todo)} activité(s) depuis Intervals.icu…")
    downloaded = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_download_one, str(a["id"]), a.get("name") or a.get("start_date_local", ""), auth) for a in todo]
        for i, fut in enumerate(as_completed(futs), 1):
            if fut.result():
                downloaded += 1
            rep(0.15 + 0.55 * (i / len(todo)), f"Intervals.icu : {i}/{len(todo)} téléchargées…")

    save_config(aid, key, last_sync=time.time())
    return {"found": len(acts), "downloaded": downloaded, "skipped": len(acts) - len(todo)}
