"""Technicité du terrain déduite d'OpenStreetMap (Overpass API)."""
import json
import math
import os
import time
import numpy as np
import requests

OVERPASS = "https://overpass-api.de/api/interpreter"
MIRRORS = [
    "https://overpass.openstreetmap.fr/api/interpreter",
    OVERPASS,
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

# Coefficient de ralentissement (1.0 = roulant). Valeurs de départ, à calibrer sur les données de l'athlète.
SURFACE_FACTOR = {
    "asphalt": 1.00, "paved": 1.00, "concrete": 1.00, "paving_stones": 1.03,
    "compacted": 1.03, "fine_gravel": 1.04, "gravel": 1.06, "ground": 1.10,
    "dirt": 1.10, "earth": 1.10, "grass": 1.12, "mud": 1.25, "sand": 1.25,
    "rock": 1.25, "pebblestone": 1.20, "unpaved": 1.08,
}
HIGHWAY_FACTOR = {
    "motorway": 1.0, "trunk": 1.0, "primary": 1.0, "secondary": 1.0, "tertiary": 1.0,
    "unclassified": 1.0, "residential": 1.0, "service": 1.0, "track": 1.06,
    "path": 1.15, "footway": 1.08, "bridleway": 1.10, "steps": 1.40, "cycleway": 1.0,
}
SAC_FACTOR = {
    "hiking": 1.05, "mountain_hiking": 1.15, "demanding_mountain_hiking": 1.35,
    "alpine_hiking": 1.55, "demanding_alpine_hiking": 1.8, "difficult_alpine_hiking": 2.0,
}
TRACKTYPE_FACTOR = {"grade1": 1.0, "grade2": 1.04, "grade3": 1.08, "grade4": 1.14, "grade5": 1.20}


def way_factor(tags):
    f = HIGHWAY_FACTOR.get(tags.get("highway"), 1.08)
    s = SURFACE_FACTOR.get(tags.get("surface"))
    if s is not None:
        # sur un sentier le revêtement s'ajoute à la difficulté du chemin ; sur route il la remplace
        f = max(f, s) if tags.get("highway") in ("path", "footway", "steps", "track", "bridleway") else s
    t = TRACKTYPE_FACTOR.get(tags.get("tracktype"))
    if t is not None and s is None:
        f = max(f, t)
    sac = SAC_FACTOR.get(tags.get("sac_scale"))
    if sac is not None:
        f = max(f, sac)
    vis = tags.get("trail_visibility")
    if vis in ("bad", "horrible", "no"):
        f *= 1.10
    return f


def _query(points, radius=35, q_timeout=20):
    poly = ",".join(f"{la:.5f},{lo:.5f}" for la, lo in points)
    return f"""[out:json][timeout:{q_timeout}];
way["highway"](around:{radius},{poly});
out tags geom;"""


def _fetch_chunk(part, start_idx=0, deadline=None, attempts=3, http_timeout=25):
    query = _query(part)
    headers = {"User-Agent": "trailpace/0.2 (course planning)"}
    for attempt in range(attempts):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Overpass : délai global dépassé")
        mirror = MIRRORS[(start_idx + attempt) % len(MIRRORS)]
        req_timeout = http_timeout
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 2:
                raise TimeoutError("Overpass : délai global dépassé")
            req_timeout = min(http_timeout, rem)
        try:
            r = requests.post(mirror, data={"data": query}, timeout=req_timeout, headers=headers)
            if r.status_code == 200:
                return r.json().get("elements", [])
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(min(1.5 * (attempt + 1), 3.0))
                continue
        except (requests.RequestException, ValueError):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Overpass : délai global dépassé")
            time.sleep(min(1.0 * (attempt + 1), 2.0))
    raise RuntimeError("Overpass indisponible")


def fetch_ways(lat, lon, cache_path=None, every=8, chunk=80, workers=4, progress=None, deadline_s=None):
    """Télécharge les chemins OSM proches de la trace, par larges tronçons répartis sur les miroirs."""
    from . import cloud, store
    if cache_path:
        cached = store.read_json(cache_path)
        if cached is not None:
            return cached
    from concurrent.futures import ThreadPoolExecutor, as_completed
    pts = list(zip(lat[::every], lon[::every]))
    if len(pts) > 1 and pts[-1] != (lat[-1], lon[-1]):
        pts.append((lat[-1], lon[-1]))
    parts = [pts[max(0, k - 1):k + chunk] for k in range(0, len(pts), chunk)]
    if deadline_s is None:
        deadline_s = 45.0 if cloud.is_serverless() else 180.0
    deadline = time.monotonic() + deadline_s
    seen, data = set(), []
    done = 0
    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(parts)))) as ex:
        futs = [ex.submit(_fetch_chunk, part, i, deadline) for i, part in enumerate(parts)]
        for fut in as_completed(futs):
            done += 1
            if progress:
                progress(done / len(parts))
            elements = fut.result()
            for el in elements:
                if el["id"] not in seen:
                    seen.add(el["id"])
                    data.append(el)
    if cache_path and data:
        store.write_json(cache_path, data)
    return data


def technicality(lat, lon, ways):
    """Pour chaque point de la trace : facteur de technicité du chemin OSM le plus proche (<25 m)."""
    lat0 = float(np.mean(lat))
    kx, ky = 111320 * math.cos(math.radians(lat0)), 111320
    seg_a, seg_b, seg_f, seg_t = [], [], [], []
    for w in ways:
        geom = [g for g in (w.get("geometry") or []) if g]
        if not geom or len(geom) < 2:
            continue
        tags = w.get("tags", {})
        f = way_factor(tags)
        for p, q in zip(geom[:-1], geom[1:]):
            seg_a.append((p["lon"] * kx, p["lat"] * ky))
            seg_b.append((q["lon"] * kx, q["lat"] * ky))
            seg_f.append(f)
            seg_t.append(tags.get("highway", "?") + ("/" + tags["surface"] if "surface" in tags else ""))
    A, B, F = np.array(seg_a), np.array(seg_b), np.array(seg_f)
    AB = B - A
    L2 = np.maximum((AB ** 2).sum(1), 1e-9)
    out_f = np.ones(len(lat))
    out_t = ["?"] * len(lat)
    out_d = np.full(len(lat), np.inf)
    for i in range(len(lat)):
        p = np.array([lon[i] * kx, lat[i] * ky])
        # pré-filtre rapide par boîte englobante
        near = (np.minimum(A[:, 0], B[:, 0]) - 30 < p[0]) & (np.maximum(A[:, 0], B[:, 0]) + 30 > p[0]) & \
               (np.minimum(A[:, 1], B[:, 1]) - 30 < p[1]) & (np.maximum(A[:, 1], B[:, 1]) + 30 > p[1])
        idx = np.where(near)[0]
        if idx.size == 0:
            continue
        t = np.clip(((p - A[idx]) * AB[idx]).sum(1) / L2[idx], 0, 1)
        proj = A[idx] + AB[idx] * t[:, None]
        dist = np.hypot(*(proj - p).T)
        j = int(np.argmin(dist))
        if dist[j] <= 25:
            out_f[i], out_d[i], out_t[i] = F[idx[j]], dist[j], seg_t[idx[j]]
    return out_f, out_t
