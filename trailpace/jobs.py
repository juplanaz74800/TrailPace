"""Petites tâches (une par nom) avec progression, interrogeables par l'interface.

En local : thread en arrière-plan.
Sur Vercel (serverless) : exécution synchrone dans la requête HTTP (timeout Fluid Compute 300 s)
avec persistance de l'état dans Neon Postgres pour que toutes les instances voient le même statut.
"""
import threading
import time

from . import cloud

JOBS = {}
_lock = threading.Lock()


def start(name, fn):
    """Lance fn(report) ; report(progress 0..1, message). Refuse si déjà en cours."""
    now = time.time()
    with _lock:
        if JOBS.get(name, {}).get("state") == "running" and not cloud.is_serverless():
            return False
        JOBS[name] = {"state": "running", "progress": 0.0, "message": "Démarrage…", "started": now, "final": False}
    cloud.job_upsert(name, "running", 0.0, "Démarrage…", False, started=now, ended=None)

    def report(progress=None, message=None, final=False):
        j = JOBS[name]
        if progress is not None:
            j["progress"] = float(progress)
        if message:
            j["message"] = message
            j["final"] = final      # message à conserver tel quel à la fin de la tâche
        if cloud.db_enabled():
            cloud.job_upsert(name, j["state"], j["progress"], j["message"], j.get("final", False), started=j.get("started"))

    def target():
        try:
            fn(report)
            j = JOBS[name]
            msg = j["message"] if j.get("final") else "Terminé"
            ended = time.time()
            j.update(state="done", progress=1.0, ended=ended, message=msg)
            cloud.job_upsert(name, "done", 1.0, msg, j.get("final", False), started=j.get("started"), ended=ended)
        except Exception as e:  # on remonte le message à l'interface
            msg = f"{type(e).__name__}: {e}"
            ended = time.time()
            JOBS[name].update(state="error", message=msg, ended=ended)
            cloud.job_upsert(name, "error", JOBS[name].get("progress", 0.0), msg, False,
                             started=JOBS[name].get("started"), ended=ended)

    if cloud.is_serverless():
        target()
        return True

    threading.Thread(target=target, daemon=True).start()
    return True


def snapshot():
    if cloud.db_enabled():
        try:
            snap = cloud.job_snapshot()
            now = time.time()
            # Si un job serverless a expiré (ex. timeout 300s), ne pas laisser l'UI bloquée en "running"
            for name, j in snap.items():
                if j.get("state") == "running" and j.get("started") and (now - j["started"] > 310):
                    j["state"] = "error"
                    j["message"] = "Délai dépassé sur le serveur (relance le traitement)."
            return snap
        except Exception:
            pass
    return {k: dict(v) for k, v in JOBS.items()}
