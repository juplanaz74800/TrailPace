"""Dépôt et gestion des fichiers de l'utilisateur : GPX de course, archive d'activités, ravitos."""
import json
import os
import re
import shutil
import zipfile

from . import course as C
from . import intervals
from . import jobs
from . import osm as O
from . import service
from . import store
from .fit_import import _base_ext, list_files

ON_CHANGE = []          # fonctions à appeler quand les données changent (vidage des caches)
_summary = {}


def invalidate():
    _summary.clear()
    for fn in ON_CHANGE:
        fn()


class UploadError(ValueError):
    pass


def _safe_name(name):
    base = os.path.basename(name.replace("\\", "/"))
    base = re.sub(r"[^\w.\-]+", "_", base).strip("._") or "fichier"
    return base[:120]


def _unique(folder, name):
    root, ext = os.path.splitext(name)
    p, i = os.path.join(folder, name), 1
    while os.path.exists(p):
        p = os.path.join(folder, f"{root}_{i}{ext}")
        i += 1
    return p


def _copy_capped(src, dest, cap):
    """Copie par blocs ; abandonne (et supprime) au-delà de la taille maximale."""
    n = 0
    with open(dest, "wb") as out:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            n += len(chunk)
            if n > cap:
                out.close()
                os.remove(dest)
                return False
            out.write(chunk)
    return True


def _unique_name(existing_set, name):
    root, ext = os.path.splitext(name)
    cand, i = name, 1
    while cand in existing_set:
        cand = f"{root}_{i}{ext}"
        i += 1
    existing_set.add(cand)
    return cand


# ---------------------------------------------------------------- GPX de course
def save_gpx(fileobj, filename):
    os.makedirs(store.DATA, exist_ok=True)
    tmp = os.path.join(store.DATA, "course.upload.tmp")
    if not _copy_capped(fileobj, tmp, 30 * 1024 * 1024):
        raise UploadError("Fichier GPX trop volumineux (maximum 30 Mo).")
    try:
        name, lat, lon, ele, d, wps = C.load_gpx(tmp)
    except Exception as e:
        store.remove(tmp)
        raise UploadError(f"GPX illisible : {e}")
    import numpy as np
    if len(lat) < 50 or d[-1] < 1000:
        store.remove(tmp)
        raise UploadError("La trace est trop courte ou vide (aucun point de parcours trouvé).")
    if np.isnan(ele).mean() > 0.2:
        store.remove(tmp)
        raise UploadError("Ce GPX n'a pas d'altitude : le profil et le plan de course en ont besoin.")
    with open(tmp, "rb") as f:
        raw = f.read()
    store.remove(tmp)
    store.gpx_save_bytes(raw)
    store.doc_remove(store.OSM_CACHE)       # la technicité est propre à la trace
    store.doc_remove(store.AIDS)            # nouveaux ravitos à détecter
    invalidate()
    return {"name": name, "km": float(d[-1] / 1000), "points": int(len(lat)), "waypoints": len(wps)}


# ---------------------------------------------------------------- archive d'activités
def _accepted(low):
    return _base_ext(low) in store.ACTIVITY_EXT


def _read_capped(src, cap):
    buf = bytearray()
    while True:
        chunk = src.read(1024 * 1024)
        if not chunk:
            break
        if len(buf) + len(chunk) > cap:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _extract_zip(fileobj, existing_set):
    saved = skipped = 0
    total = 0
    try:
        zf = zipfile.ZipFile(fileobj)
    except zipfile.BadZipFile:
        raise UploadError("Archive zip invalide ou corrompue.")
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > store.MAX_ZIP_FILES:
        raise UploadError(f"Archive trop grosse ({len(infos)} fichiers, maximum {store.MAX_ZIP_FILES}).")
    for info in infos:
        low = info.filename.lower()
        if not _accepted(low) or info.file_size > store.MAX_FILE_BYTES:
            skipped += 1
            continue
        total += info.file_size
        if total > store.MAX_ZIP_TOTAL:
            raise UploadError("Archive trop volumineuse une fois décompressée (maximum 2 Go).")
        fname = _unique_name(existing_set, _safe_name(info.filename))   # on ne reprend jamais le chemin de l'archive
        with zf.open(info) as src:
            data = _read_capped(src, store.MAX_FILE_BYTES)
            if data is not None:
                store.activity_put_bytes(fname, data, _base_ext(low))
                saved += 1
            else:
                skipped += 1
    return saved, skipped


def save_archive(items, replace=False):
    """items : [(nom, fichier)] — .zip, .fit, .gpx, .tcx (et .gz de ceux-ci)."""
    store.ensure()
    if replace:
        store.activity_clear_all()
    existing_set = {it["filename"] for it in store.activity_list_meta()}
    saved = skipped = 0
    for name, f in items:
        low = name.lower()
        if low.endswith(".zip"):
            s, k = _extract_zip(f, existing_set)
        elif _accepted(low):
            data = _read_capped(f, store.MAX_FILE_BYTES)
            if data is not None:
                fname = _unique_name(existing_set, _safe_name(name))
                store.activity_put_bytes(fname, data, _base_ext(low))
                s, k = 1, 0
            else:
                s, k = 0, 1
        else:
            s, k = 0, 1
        saved += s
        skipped += k
    if saved == 0:
        raise UploadError("Aucune activité (.fit, .gpx, .tcx) trouvée dans ce dépôt.")
    store.doc_remove(store.PROFILE_CACHE)
    invalidate()
    return {"saved": saved, "skipped": skipped}


def clear_archive():
    store.activity_clear_all()
    store.doc_remove(store.PROFILE_CACHE)
    invalidate()


# ---------------------------------------------------------------- réglages
WINDOWS = (180, 365, 730, 0)       # jours d'historique analysés ; 0 = toute l'archive


def set_window(days):
    if days not in WINDOWS:
        raise UploadError("Période non prévue (6 mois, 1 an, 2 ans ou tout).")
    s = service.load_settings()
    s["window_days"] = days
    store.write_json(store.SETTINGS, s)
    store.doc_remove(store.PROFILE_CACHE)
    invalidate()


# ---------------------------------------------------------------- ravitos
def get_aids():
    r = _course_summary()
    return {"manual": store.doc_exists(store.AIDS), "total_km": r["total_km"],
            "aids": [{"name": a["name"], "km": round(a["km"], 2), "cutoff": a.get("cutoff")} for a in r["aid_stations"]]}


def set_aids(aids):
    clean = []
    for a in aids:
        try:
            km = float(a["km"])
        except (KeyError, TypeError, ValueError):
            raise UploadError("Chaque ravito doit avoir une distance (km).")
        total = _course_summary()["total_km"]
        if not 0.2 < km < total - 0.5:
            raise UploadError(f"Ravito à {km:g} km : il doit être entre 0,2 et {total - 0.5:.1f} km (la trace fait {total:.1f} km).")
        clean.append({"name": str(a.get("name") or "Ravitaillement")[:60], "km": km, "cutoff": str(a.get("cutoff") or "")[:12]})
    store.write_json(store.AIDS, clean, ensure_ascii=False)
    invalidate()


def reset_aids():
    store.doc_remove(store.AIDS)
    invalidate()


# ---------------------------------------------------------------- statut
def _course_summary():
    if "course" not in _summary:
        store.gpx_hydrate()
        _summary["course"] = C.analyse(store.GPX, aids_override=service.load_aids())
    return _summary["course"]


def status():
    out = {"jobs": jobs.snapshot(), "gpx": {"present": store.gpx_exists()}, "archive": {},
           "intervals": intervals.public_status(),
           "where": {"code": os.path.dirname(os.path.abspath(__file__)), "cwd": os.getcwd()}}
    if out["gpx"]["present"]:
        try:
            r = _course_summary()
            out["gpx"].update(name=r["name"].replace("�", "é"), km=round(r["total_km"], 1), gain=round(r["gain"]),
                              loss=round(r["loss"]), aids=len(r["aid_stations"]), osm=store.doc_exists(store.OSM_CACHE),
                              aids_manual=store.doc_exists(store.AIDS), mtime=store.gpx_mtime())
        except Exception as e:
            out["gpx"]["error"] = str(e)
    meta_files = store.activity_list_meta()
    exts = {}
    for it in meta_files:
        exts[it["ext"]] = exts.get(it["ext"], 0) + 1
    profile_ready = store.doc_exists(store.PROFILE_CACHE)
    out["archive"] = {"files": len(meta_files), "by_type": exts, "profile_ready": profile_ready,
                      "window_days": service.load_settings()["window_days"]}
    if profile_ready:
        pr = store.read_json(store.PROFILE_CACHE, default={}) or {}
        if pr:
            out["archive"].update(n_runs=pr.get("n_runs"), span_days=pr.get("span_days"), longest_h=pr.get("longest_h"),
                                  files_selected=pr.get("files_selected"), period_start=pr.get("period_start"),
                                  period_end=pr.get("period_end"), mtime=store.doc_mtime(store.PROFILE_CACHE))
    return out


# ---------------------------------------------------------------- tâches
def prepare_course(report):
    report(0.03, "Analyse de la trace…")
    store.gpx_hydrate()
    r = C.analyse(store.GPX, aids_override=service.load_aids())
    if not store.doc_exists(store.OSM_CACHE):
        report(0.08, "Téléchargement de la technicité OpenStreetMap…")
        try:
            O.fetch_ways(r["lat"], r["lon"], store.OSM_CACHE, progress=lambda x: report(0.08 + 0.85 * x))
        except Exception:
            report(0.95, "OpenStreetMap indisponible : technicité ignorée pour l'instant (relance le traitement plus tard).", final=True)
    invalidate()


def prepare_profile(report):
    store.doc_remove(store.PROFILE_CACHE)
    service.profile_json(force=True, progress=report)
    invalidate()


def prepare_intervals(athlete_id, api_key, days, replace, report):
    res = intervals.sync(athlete_id=athlete_id, api_key=api_key, days=days, replace=replace, progress=report)
    if res["downloaded"] > 0 or replace or not store.doc_exists(store.PROFILE_CACHE):
        if store.activity_list_meta():
            prepare_profile(lambda frac, msg=None, **k: report(0.70 + 0.30 * frac, msg, **k))
        report(1.0, f"Synchronisé : {res['downloaded']} nouvelle(s) activité(s) sur {res['found']}.", final=True)
    else:
        report(1.0, f"Déjà à jour ({res['found']} activité(s) sur la période, 0 nouvelle).", final=True)
