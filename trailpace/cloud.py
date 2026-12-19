"""Stockage persistant cloud pour Vercel : Neon Postgres (données structurées, caches, jobs)
et Vercel Blob privé (fichiers GPX et archives d'activités FIT/GPX/TCX).

Si DATABASE_URL / BLOB_READ_WRITE_TOKEN ne sont pas définis, l'application bascule
automatiquement sur le dossier local `data/` (aucune dépendance cloud requise en local).
"""
import os
import threading
import time

_lock = threading.Lock()
_schema_ready = False


def owner_id() -> str:
    return (os.environ.get("TRAILPACE_OWNER_ID") or "default").strip() or "default"


def is_serverless() -> bool:
    return bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))


def db_enabled() -> bool:
    return bool(os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL"))


def blob_enabled() -> bool:
    return bool(os.environ.get("BLOB_READ_WRITE_TOKEN"))


def _dsn() -> str:
    return os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""


def _connect():
    import psycopg2
    return psycopg2.connect(_dsn(), connect_timeout=15)


def _ensure_schema(conn):
    global _schema_ready
    if _schema_ready:
        return
    with _lock:
        if _schema_ready:
            return
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS documents (
                    owner_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    content TEXT NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (owner_id, key)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS activity_files (
                    owner_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    blob_pathname TEXT NOT NULL,
                    blob_url TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    ext TEXT NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (owner_id, filename)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    owner_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    progress DOUBLE PRECISION NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    final BOOLEAN NOT NULL DEFAULT FALSE,
                    started DOUBLE PRECISION,
                    ended DOUBLE PRECISION,
                    PRIMARY KEY (owner_id, name)
                )
            """)
        conn.commit()
        _schema_ready = True


def _with_conn(fn):
    conn = _connect()
    try:
        _ensure_schema(conn)
        result = fn(conn)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ------------------------------------------------------------------ documents (JSON / CSV / caches)
def doc_get(key: str):
    """Retourne (content: str, updated_at: float) ou None."""
    if not db_enabled():
        return None
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT content, updated_at FROM documents WHERE owner_id = %s AND key = %s",
                (oid, key),
            )
            return cur.fetchone()

    return _with_conn(_run)


def doc_mtime(key: str):
    if not db_enabled():
        return None
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT updated_at FROM documents WHERE owner_id = %s AND key = %s",
                (oid, key),
            )
            row = cur.fetchone()
            return float(row[0]) if row else None

    return _with_conn(_run)


def doc_exists(key: str) -> bool:
    return doc_mtime(key) is not None


def doc_put(key: str, content: str):
    if not db_enabled():
        return
    oid = owner_id()
    now = time.time()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO documents (owner_id, key, content, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (owner_id, key)
                DO UPDATE SET content = EXCLUDED.content, updated_at = EXCLUDED.updated_at
                """,
                (oid, key, content, now),
            )

    _with_conn(_run)


def doc_delete(key: str):
    if not db_enabled():
        return
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("DELETE FROM documents WHERE owner_id = %s AND key = %s", (oid, key))

    _with_conn(_run)


# ------------------------------------------------------------------ métadonnées des activités
def activity_list():
    if not db_enabled():
        return []
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT filename, blob_pathname, blob_url, size_bytes, ext, created_at
                FROM activity_files
                WHERE owner_id = %s
                ORDER BY filename
                """,
                (oid,),
            )
            rows = cur.fetchall()
            return [
                {
                    "filename": r[0],
                    "blob_pathname": r[1],
                    "blob_url": r[2],
                    "size_bytes": int(r[3]),
                    "ext": r[4],
                    "created_at": float(r[5]),
                }
                for r in rows
            ]

    return _with_conn(_run)


def activity_upsert(filename: str, blob_pathname: str, blob_url: str, size_bytes: int, ext: str):
    if not db_enabled():
        return
    oid = owner_id()
    now = time.time()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO activity_files (owner_id, filename, blob_pathname, blob_url, size_bytes, ext, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner_id, filename)
                DO UPDATE SET blob_pathname = EXCLUDED.blob_pathname,
                              blob_url = EXCLUDED.blob_url,
                              size_bytes = EXCLUDED.size_bytes,
                              ext = EXCLUDED.ext,
                              created_at = EXCLUDED.created_at
                """,
                (oid, filename, blob_pathname, blob_url, int(size_bytes), ext, now),
            )

    _with_conn(_run)


def activity_delete_all():
    if not db_enabled():
        return []
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT blob_url FROM activity_files WHERE owner_id = %s", (oid,))
            urls = [r[0] for r in cur.fetchall() if r[0]]
            cur.execute("DELETE FROM activity_files WHERE owner_id = %s", (oid,))
            return urls

    return _with_conn(_run)


# ------------------------------------------------------------------ suivi des tâches
def job_upsert(name: str, state: str, progress: float = 0.0, message: str = "", final: bool = False,
               started=None, ended=None):
    if not db_enabled():
        return
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO jobs (owner_id, name, state, progress, message, final, started, ended)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner_id, name)
                DO UPDATE SET state = EXCLUDED.state,
                              progress = EXCLUDED.progress,
                              message = EXCLUDED.message,
                              final = EXCLUDED.final,
                              started = COALESCE(EXCLUDED.started, jobs.started),
                              ended = EXCLUDED.ended
                """,
                (oid, name, state, float(progress), str(message or ""), bool(final), started, ended),
            )

    _with_conn(_run)


def job_snapshot():
    if not db_enabled():
        return {}
    oid = owner_id()

    def _run(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, state, progress, message, final, started, ended FROM jobs WHERE owner_id = %s",
                (oid,),
            )
            out = {}
            for name, state, progress, message, final, started, ended in cur.fetchall():
                d = {"state": state, "progress": float(progress), "message": message, "final": bool(final)}
                if started is not None:
                    d["started"] = float(started)
                if ended is not None:
                    d["ended"] = float(ended)
                out[name] = d
            return out

    return _with_conn(_run)


# ------------------------------------------------------------------ Vercel Blob (privé)
def blob_put(pathname: str, data: bytes, content_type: str = "application/octet-stream"):
    if not blob_enabled():
        return None
    from vercel.blob import sync as vblob
    uploaded = vblob.put_blob(
        pathname,
        data,
        access="private",
        content_type=content_type,
        add_random_suffix=False,
        allow_overwrite=True,
    )
    return {"url": uploaded.url, "pathname": uploaded.pathname}


def blob_get(url_or_pathname: str):
    if not blob_enabled():
        return None
    from vercel.blob import sync as vblob
    try:
        res = vblob.get_blob(url_or_pathname, access="private")
    except Exception:
        return None
    if res is None:
        return None
    return res.body


def blob_delete(targets):
    if not blob_enabled() or not targets:
        return
    from vercel.blob import sync as vblob
    if isinstance(targets, str):
        targets = [targets]
    # limite API : 1000 blobs par requête
    for i in range(0, len(targets), 500):
        chunk = [t for t in targets[i:i + 500] if t]
        if chunk:
            try:
                vblob.delete_blob(chunk)
            except Exception:
                pass
