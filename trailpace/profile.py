"""Profil coureur : courbe vitesse/pente, vitesse critique, FC, durabilité (Theil-Sen).

Références : coût énergétique de la course en pente (Minetti et al., 2002, J Appl Physiol) ;
modèle vitesse/puissance critique (Monod & Scherrer 1965 ; Jones et al. 2019) ;
durabilité (Maunder et al., 2021, Sports Med).
"""
import numpy as np
from scipy.stats import theilslopes

from .course import smooth

W = 30  # fenêtre d'analyse (s)


def minetti_cost(g):
    """Coût de la course (J/kg/m), g = pente en fraction. Valide pour |g| <= 0.45."""
    g = np.clip(g, -0.45, 0.45)
    return 155.4 * g**5 - 30.4 * g**4 - 43.3 * g**3 + 46.3 * g**2 + 19.5 * g + 3.6


def gap_factor(g):
    """Facteur multiplicatif vitesse réelle -> vitesse équivalente à plat (iso-coût énergétique)."""
    return minetti_cost(g) / minetti_cost(0.0)


def _fill(x):
    x = x.copy()
    ok = np.isfinite(x)
    if ok.sum() < 2:
        return x
    idx = np.arange(len(x))
    x[~ok] = np.interp(idx[~ok], idx[ok], x[ok])
    return x


def to_1hz(a):
    """Ramène une activité sur une grille d'1 s (les trous > 10 s restent à NaN)."""
    t = a["t"]
    grid = np.arange(0, int(t[-1]) + 1)
    out = {"t": grid.astype(float)}
    for k in ("dist", "alt", "hr", "power"):
        v = a[k]
        ok = np.isfinite(v)
        out[k] = np.interp(grid, t[ok], v[ok]) if ok.sum() > 2 else np.full(len(grid), np.nan)
    # trous d'enregistrement (pauses automatiques) -> NaN
    gaps = np.diff(t, prepend=t[0]) > 10
    for i in np.where(gaps)[0]:
        out["dist"][int(t[i - 1]):int(t[i])] = np.nan
    return out


def windows(a):
    """Fenêtres de 30 s : vitesse, pente, vitesse équivalente à plat, FC, puissance."""
    g = to_1hz(a)
    n = (len(g["t"]) - 1) // W
    if n < 5 or not np.isfinite(g["dist"]).any():
        return None
    alt = smooth(_fill(g["alt"]), 9) if np.isfinite(g["alt"]).any() else None
    if alt is None:
        return None
    rows = []
    for i in range(n):
        s, e = i * W, (i + 1) * W
        dd = g["dist"][e] - g["dist"][s]
        if not np.isfinite(dd) or dd <= 0:
            continue
        v = dd / W
        grade = (alt[e] - alt[s]) / dd
        hr = np.nanmean(g["hr"][s:e]) if np.isfinite(g["hr"][s:e]).any() else np.nan
        pw = np.nanmean(g["power"][s:e]) if np.isfinite(g["power"][s:e]).any() else np.nan
        rows.append((s, v, grade, hr, pw, alt[e] - alt[s]))
    if not rows:
        return None
    r = np.array(rows)
    return {"t": r[:, 0], "v": r[:, 1], "grade": r[:, 2], "hr": r[:, 3], "power": r[:, 4], "dalt": r[:, 5],
            "gap": r[:, 1] * gap_factor(r[:, 2])}


BINS = [(-30, -15), (-15, -8), (-8, -3), (-3, 3), (3, 8), (8, 15), (15, 25), (25, 45)]
BIN_LABELS = ["descente raide <-15%", "descente -15/-8%", "descente douce -8/-3%", "roulant ±3%",
              "montée douce 3/8%", "montée 8/15%", "montée raide 15/25%", "très raide >25%"]


def estimate_hrmax(wins):
    allhr = np.concatenate([w["hr"][np.isfinite(w["hr"])] for w in wins])
    return float(np.percentile(allhr, 99.8))


def grade_profile(wins, hrmax):
    """Vitesse médiane par classe de pente en effort sous-maximal (70-90 % FCmax), et indice vs Minetti."""
    v = np.concatenate([w["v"] for w in wins])
    g = np.concatenate([w["grade"] for w in wins]) * 100
    hr = np.concatenate([w["hr"] for w in wins])
    dalt = np.concatenate([w["dalt"] for w in wins])
    pw = np.concatenate([w["power"] for w in wins])
    sub = np.isfinite(hr) & (hr >= 0.70 * hrmax) & (hr <= 0.90 * hrmax) & (v > 0.7)
    res = []
    base_v = None
    for (lo, hi), label in zip(BINS, BIN_LABELS):
        m = sub & (g >= lo) & (g < hi)
        n = int(m.sum())
        if n < 20:
            res.append({"label": label, "n_min": n * W / 60, "speed_kmh": None})
            continue
        gm = np.median(g[m]) / 100
        row = {"label": label, "n_min": n * W / 60, "grade_med": float(gm * 100),
               "speed_kmh": float(np.median(v[m]) * 3.6),
               "hr": float(np.median(hr[m])),
               "vam": float(np.median(dalt[m]) / W * 3600) if lo >= 3 else None,
               "power": float(np.nanmedian(pw[m])) if np.isfinite(pw[m]).any() else None}
        res.append(row)
        if label.startswith("roulant"):
            base_v = row["speed_kmh"]
    # indice = vitesse observée / vitesse attendue (Minetti, à effort constant) rapportée au roulant
    if base_v:
        exp_costs = {}
        for row in res:
            if row["speed_kmh"] is None:
                continue
            expected = base_v * minetti_cost(0.0) / minetti_cost(row["grade_med"] / 100)
            row["expected_kmh"] = float(expected)
            row["index"] = row["speed_kmh"] / expected
        idx = [r["index"] for r in res if r.get("index")]
        ref = np.median(idx) if idx else 1
        for row in res:
            if row.get("index"):
                row["index_rel"] = row["index"] / ref
    return res


def hr_model(wl, hrmax, min_windows=400):
    """Modèle personnel de fréquence cardiaque : FC = a + b x puissance + c x temps écoulé (h).

    Étape 1 (a, b) : fenêtres de 30 s en course (> 1,5 m/s), puissance > 80 W, FC plausible, après 20 min d'échauffement ; deux passes en écartant
    les résidus > 2,5 écarts-types.
    Étape 2 (dérive cardiaque c, bpm/h à puissance constante) : pour chaque sortie d'au moins 1 h 30, pente du résidu de FC en fonction du temps, après 30 min ;
    médiane des pentes, bornée à 0–5 bpm/h. Elle n'est retenue qu'avec au moins 3 sorties longues, sinon None (dérive non mesurable).
    Retourne None s'il n'y a pas assez de données de puissance."""
    per = []
    for info, w in wl:
        m = (np.isfinite(w["hr"]) & np.isfinite(w["power"]) & (w["power"] > 80) & (w["v"] > 1.5) & (w["t"] >= 1200)
             & (w["hr"] > 0.5 * hrmax) & (w["hr"] <= hrmax))
        if m.sum():
            per.append((info["duration_s"], w["power"][m], w["hr"][m], w["t"][m] / 3600))
    if not per:
        return None
    P, H = np.concatenate([x[1] for x in per]), np.concatenate([x[2] for x in per])
    if len(P) < min_windows:
        return None
    keep = np.ones(len(P), bool)
    for _ in range(3):
        b, a0 = np.polyfit(P[keep], H[keep], 1)
        res = H - (a0 + b * P)
        keep = np.abs(res) < 2.5 * res[keep].std()
    b, a0 = np.polyfit(P[keep], H[keep], 1)
    res = H[keep] - (a0 + b * P[keep])
    r2 = 1 - float((res ** 2).sum()) / float(((H[keep] - H[keep].mean()) ** 2).sum())
    slopes = []
    for dur, Pi, Hi, Ti in per:
        m = Ti >= 0.5
        if dur >= 5400 and m.sum() >= 40 and Ti[m].max() - Ti[m].min() >= 0.75:
            slopes.append(float(np.polyfit(Ti[m], Hi[m] - (a0 + b * Pi[m]), 1)[0]))
    drift = float(np.clip(np.median(slopes), 0.0, 5.0)) if len(slopes) >= 3 else None
    blocks = []             # écart de la FC moyenne sur 10 min (20 fenêtres) : la fourchette utile pour une section du plan
    for _, Pi, Hi, _ in per:
        r = Hi - (a0 + b * Pi)
        blocks += [float(r[k:k + 20].mean()) for k in range(0, len(r) - 19, 20)]
    rmse10 = float(np.std(blocks)) if len(blocks) >= 10 else float(res.std())
    return {"a": float(a0), "b": float(b), "c_per_h": drift, "drift_sessions": len(slopes), "rmse": float(res.std()), "rmse_10min": rmse10, "r2": r2,
            "n": int(keep.sum()), "t_max_h": float(np.percentile(np.concatenate([x[3] for x in per]), 99))}


def hr_predict(model, power, t_h, hrmax):
    """FC attendue (bpm) à une puissance donnée et un temps écoulé ; la dérive cesse de croître au-delà de 6 h et la FC est bornée à 97 % de la FCmax."""
    c = model.get("c_per_h") or 0.0
    hr = model["a"] + model["b"] * power + c * min(max(t_h, 0.0), 6.0)
    return float(min(hr, 0.97 * hrmax))


DURATIONS = [60, 120, 180, 300, 600, 1200, 1800, 2700, 3600, 5400, 7200]


def mean_max(x, d):
    c = np.cumsum(np.insert(np.nan_to_num(x), 0, 0))
    if len(x) < d:
        return None, None
    s = (c[d:] - c[:-d]) / d
    i = int(np.argmax(s))
    return float(s[i]), i


def mean_max_hr(x, d, hr, hr_min, mask=None, min_frac=0.8):
    """Meilleure moyenne de x sur d s, parmi les fenêtres où la FC moyenne atteint hr_min (effort réel).
    Si mask est fourni, exige qu'au moins min_frac de la fenêtre respecte mask."""
    if len(x) < d:
        return None, None
    c = np.cumsum(np.insert(np.nan_to_num(x), 0, 0))
    s = (c[d:] - c[:-d]) / d
    fin = np.isfinite(hr)
    ch = np.cumsum(np.insert(np.where(fin, hr, 0.0), 0, 0))
    cn = np.cumsum(np.insert(fin.astype(float), 0, 0))
    n = cn[d:] - cn[:-d]
    with np.errstate(invalid="ignore", divide="ignore"):
        h = (ch[d:] - ch[:-d]) / n
    valid = (n >= 0.9 * d)
    if hr_min is not None:
        valid = valid & (h >= hr_min)
    if mask is not None:
        cm = np.cumsum(np.insert(mask.astype(float), 0, 0))
        valid = valid & ((cm[d:] - cm[:-d]) / d >= min_frac)
    s = np.where(valid, s, -np.inf)
    i = int(np.argmax(s))
    return (float(s[i]), i) if np.isfinite(s[i]) else (None, None)


def critical_model(acts_1hz, hrmax=None):
    """Courbes records (1 min – 2 h) et modèle critique à 2 paramètres (3 – 30 min) :
    - gap : vitesse équivalente à plat (CS, D')
    - vam : vitesse ascensionnelle en côte > 8 % (VAM critique, D+')
    - power : puissance toutes pentes (CP, W')
    - power_flat : puissance à plat (-3 % <= pente <= +3 %)
    - power_uphill : puissance en côte (pente > 8 %)

    Si hrmax est fourni, un record doit correspondre à un effort réel : FC moyenne >= 70 % de la FCmax
    (écarte les tronçons en véhicule, les descentes roulées, les capteurs défaillants)."""
    hr_min = 0.70 * hrmax if hrmax else None
    keys = ("gap", "vam", "power", "power_flat", "power_uphill")
    out = {k: {} for k in keys}
    hr_keys = {"gap": "hr_at_best", "vam": "hr_at_best_vam", "power": "hr_at_best_power",
               "power_flat": "hr_at_best_power_flat", "power_uphill": "hr_at_best_power_uphill"}
    for hk in hr_keys.values():
        out[hk] = {}

    for d in DURATIONS:
        best = {k: 0.0 for k in keys}
        hr_best = {k: None for k in keys}
        for g in acts_1hz:
            v = np.diff(g["dist"], prepend=g["dist"][0])
            ok = np.isfinite(v) & (v >= 0) & (v < 8)
            alt = smooth(_fill(g["alt"]), 9) if np.isfinite(g["alt"]).any() else None
            if alt is None or ok.sum() < d:
                continue
            dalt = np.gradient(smooth(alt, 15))
            gr = dalt / np.maximum(smooth(np.where(ok, v, 0.0), 15), 0.5)
            uphill = ok & (gr > 0.08) & (gr < 0.45)
            flat = ok & (gr >= -0.03) & (gr <= 0.03)

            gap_s = np.where(ok & (gr > -0.08) & (gr < 0.35), v * gap_factor(gr), 0.0)
            vam_s = np.where(ok & (dalt > 0) & (gr < 0.45), dalt, 0.0)

            has_pw = np.isfinite(g["power"]).sum() >= d
            pw_s = np.where(np.isfinite(g["power"]), g["power"], 0.0) if has_pw else None
            pw_ok = np.isfinite(g["power"]) if has_pw else None

            candidates = [
                ("gap", gap_s, None),
                ("vam", vam_s, uphill),
            ]
            if has_pw:
                candidates.extend([
                    ("power", pw_s, pw_ok),
                    ("power_flat", pw_s, pw_ok & flat),
                    ("power_uphill", pw_s, pw_ok & uphill),
                ])

            for k, arr, mask in candidates:
                m, idx = mean_max_hr(arr, d, g["hr"], hr_min, mask=mask, min_frac=0.80)
                if m and m > best[k]:
                    best[k] = m
                    seg_hr = g["hr"][idx:idx + d]
                    hr_best[k] = float(np.nanmean(seg_hr)) if np.isfinite(seg_hr).any() else None

        for k in keys:
            if best[k] > 0:
                out[k][d] = best[k]
                out[hr_keys[k]][d] = hr_best[k]

    for k in keys:
        ds = np.array([d for d in (180, 300, 600, 1200, 1800) if d in out[k]], dtype=float)
        if len(ds) >= 3:
            vals = np.array([out[k][int(d)] for d in ds])
            work = vals * ds
            slope, intercept = np.polyfit(ds, work, 1)
            out[k + "_cs"] = float(slope)
            out[k + "_dprime"] = float(intercept)
    return out


def durability(acts, hrmax, min_dur_s=5400, warmup_s=1200, blk=600):
    """Dérive de l'efficience (vitesse équivalente / FC) au fil des sorties longues, pente de Theil-Sen.

    Pour ne pas confondre fatigue et profil du terrain, on ne garde que les fenêtres en terrain
    modéré (pente entre -3 % et +8 %), en course (> 1,5 m/s) et en effort sous-maximal (65-92 % FCmax),
    après l'échauffement. Pente exprimée en %/h relative à l'efficience du début de sortie.
    """
    per, px, py = [], [], []
    for info, w in acts:
        if info["duration_s"] < min_dur_s or w is None:
            continue
        t, hr, gap, gr, v = w["t"], w["hr"], w["gap"], w["grade"] * 100, w["v"]
        ok = (t >= warmup_s) & np.isfinite(hr) & (gr > -3) & (gr < 8) & (v > 1.5) &              (hr >= 0.65 * hrmax) & (hr <= 0.92 * hrmax)
        xs, ys = [], []
        for b in range(int(t.max() // blk) + 1):
            m = ok & (t >= b * blk) & (t < (b + 1) * blk)
            if m.sum() < 6:        # au moins 3 min de données valides dans le bloc
                continue
            xs.append((b + 0.5) * blk / 3600)
            ys.append(np.median(gap[m] / hr[m]))
        if len(xs) < 5 or max(xs) - min(xs) < 0.75:
            continue
        xs, ys = np.array(xs), np.array(ys)
        slope, intercept, lo, hi = theilslopes(ys, xs)
        ref = float(np.median(ys[: max(2, len(ys) // 4)]))
        px.extend(xs.tolist())
        py.extend((ys / ref).tolist())
        per.append({"file": info["file"], "dur_h": info["duration_s"] / 3600, "n_blocks": len(xs),
                    "pct_per_h": float(slope / ref * 100), "ci_lo": float(lo / ref * 100), "ci_hi": float(hi / ref * 100)})
    agg = None
    if per:
        vals = np.array([p["pct_per_h"] for p in per])
        agg = {"median_pct_per_h": float(np.median(vals)), "n": len(per),
               "q25": float(np.percentile(vals, 25)), "q75": float(np.percentile(vals, 75))}
        sl, _, lo, hi = theilslopes(np.array(py), np.array(px))
        agg.update({"pooled_pct_per_h": float(sl * 100), "pooled_lo": float(lo * 100), "pooled_hi": float(hi * 100),
                    "pooled_blocks": len(px)})
    return per, agg


def _score(val, lo, hi):
    if val is None or not np.isfinite(val):
        return None
    return float(np.clip((val - lo) / (hi - lo) * 100.0, 0.0, 100.0))


def _wavg(parts):
    """Moyenne pondérée des composantes disponibles [(score, poids), ...]."""
    valid = [(s, w) for s, w in parts if s is not None]
    if not valid:
        return None
    return round(sum(s * w for s, w in valid) / sum(w for _, w in valid), 1)


def runner_card(cs_kmh, d_prime_m, cp_w, vam_crit_mh, mean_max_gap_kmh, grade_profile,
                longest_h, durability_agg, hr_model_data, weight_kg=None):
    """Carte 6 axes (0–100) selon un barème trail transparent et documenté."""
    # 1. Physiologie : CS (9 -> 19 km/h), complétée par W/kg (2.5 -> 5.5) si poids connu
    s_cs = _score(cs_kmh, 9.0, 19.0)
    wkg = (cp_w / weight_kg) if (cp_w and weight_kg and weight_kg > 30) else None
    s_wkg = _score(wkg, 2.5, 5.5)
    physio = _wavg([(s_cs, 0.5 if s_wkg is not None else 1.0), (s_wkg, 0.5)])
    physio_txt = f"CS {cs_kmh:.1f} km/h" + (f" · {wkg:.2f} W/kg" if wkg else (f" · CP {cp_w:.0f} W" if cp_w else ""))

    # 2. Endurance : plus longue sortie (1 -> 6 h) + maintien sur 1h–2h (% CS, 65 -> 95 %)
    s_long = _score(longest_h, 1.0, 6.0)
    long_d = next((d for d in (7200, 5400, 3600) if str(d) in mean_max_gap_kmh or d in mean_max_gap_kmh), None)
    v_long = mean_max_gap_kmh.get(str(long_d), mean_max_gap_kmh.get(long_d)) if long_d else None
    ratio_long = (v_long / cs_kmh) if (v_long and cs_kmh) else None
    s_ratio = _score(ratio_long, 0.65, 0.95)
    endurance = _wavg([(s_long, 0.5), (s_ratio, 0.5)])
    endur_txt = f"Max {longest_h:.1f} h" + (f" · {ratio_long*100:.0f} % CS sur {long_d//60} min" if ratio_long else "")

    # 3. Montée : VAM critique >8 % (500 -> 1500 m/h) + indice relatif montée >8 % (0.80 -> 1.20)
    s_vam = _score(vam_crit_mh, 500.0, 1500.0)
    up_idx = [r["index_rel"] for r in grade_profile if r.get("index_rel") and r.get("grade_med", 0) >= 8]
    up_med = float(np.mean(up_idx)) if up_idx else None
    s_up_idx = _score(up_med, 0.80, 1.20)
    montee = _wavg([(s_vam, 0.6), (s_up_idx, 0.4)])
    montee_txt = " · ".join(p for p in [
        f"VAM {vam_crit_mh:.0f} m/h" if vam_crit_mh else None,
        f"ind. {up_med:.2f}" if up_med else None,
    ] if p) or "données insuffisantes"

    # 4. Descente : indice relatif descente <-3 % (0.75 -> 1.25)
    dn_idx = [r["index_rel"] for r in grade_profile if r.get("index_rel") and r.get("grade_med", 0) <= -3]
    dn_med = float(np.mean(dn_idx)) if dn_idx else None
    descente = _wavg([(_score(dn_med, 0.75, 1.25), 1.0)])
    descente_txt = f"ind. {dn_med:.2f} vs Minetti" if dn_med else "données insuffisantes"

    # 5. Vitesse : records courts 1–3 min (12 -> 23 km/h) + D' (50 -> 350 m)
    short_vals = [mean_max_gap_kmh.get(str(d), mean_max_gap_kmh.get(d)) for d in (60, 120, 180)]
    short_vals = [v for v in short_vals if v]
    v_short = float(np.mean(short_vals)) if short_vals else None
    s_vshort = _score(v_short, 12.0, 23.0)
    s_dp = _score(d_prime_m, 50.0, 350.0)
    vitesse = _wavg([(s_vshort, 0.7), (s_dp, 0.3)])
    vitesse_txt = f"1–3 min : {v_short:.1f} km/h" + (f" · D' {d_prime_m:.0f} m" if d_prime_m else "")

    # 6. Résilience : dérive d'efficience (-4 -> 0 %/h) ou à défaut dérive FC (5 -> 0 bpm/h)
    drift = (durability_agg or {}).get("pooled_pct_per_h")
    s_drift = _score(drift, -4.0, 0.0)
    c_hr = (hr_model_data or {}).get("c_per_h")
    s_chr = _score(-c_hr, -5.0, 0.0) if c_hr is not None else None
    resilience = _wavg([(s_drift, 1.0)]) if s_drift is not None else _wavg([(s_chr, 1.0)])
    resil_txt = (f"Dérive {drift:+.1f} %/h" if drift is not None
                 else (f"Dérive FC +{c_hr:.1f} bpm/h" if c_hr is not None else "données insuffisantes"))

    return [
        {"key": "physiologie", "label": "Physiologie", "score": physio, "summary": physio_txt,
         "scale": "CS 9–19 km/h" + (" · CP 2,5–5,5 W/kg" if wkg else "")},
        {"key": "endurance", "label": "Endurance", "score": endurance, "summary": endur_txt,
         "scale": "Sortie max 1–6 h · maintien 65–95 % CS"},
        {"key": "montee", "label": "Montée", "score": montee, "summary": montee_txt,
         "scale": "VAM >8 % 500–1500 m/h · ind. 0,80–1,20"},
        {"key": "descente", "label": "Descente", "score": descente, "summary": descente_txt,
         "scale": "Indice descente 0,75–1,25 vs Minetti"},
        {"key": "vitesse", "label": "Vitesse", "score": vitesse, "summary": vitesse_txt,
         "scale": "1–3 min 12–23 km/h · D' 50–350 m"},
        {"key": "resilience", "label": "Résilience", "score": resilience, "summary": resil_txt,
         "scale": "Dérive d'efficience −4 à 0 %/h"},
    ]


def slope_vam_vdm(wl, hrmax):
    """VAM (montée) et VDM (descente) par pas de 1 % de pente : P25, P50, P75 (m/h)."""
    g = np.concatenate([w["grade"] for _, w in wl]) * 100
    v = np.concatenate([w["v"] for _, w in wl])
    hr = np.concatenate([w["hr"] for _, w in wl])
    dalt = np.concatenate([w["dalt"] for _, w in wl])
    ok = (v > 0.4) & (np.isnan(hr) | (hr >= 0.55 * hrmax))
    up, dn = [], []
    for p in range(1, 26):
        m = ok & (g >= p - 0.5) & (g < p + 0.5) & (dalt > 0)
        if m.sum() >= 10:
            vals = dalt[m] / W * 3600
            up.append({"grade": p, "p25": float(np.percentile(vals, 25)), "p50": float(np.percentile(vals, 50)),
                       "p75": float(np.percentile(vals, 75)), "n": int(m.sum())})
    for p in range(-25, 0):
        m = ok & (g >= p - 0.5) & (g < p + 0.5) & (dalt < 0)
        if m.sum() >= 10:
            vals = np.abs(dalt[m]) / W * 3600
            dn.append({"grade": p, "p25": float(np.percentile(vals, 25)), "p50": float(np.percentile(vals, 50)),
                       "p75": float(np.percentile(vals, 75)), "n": int(m.sum())})
    return up, dn


def continuous_segments(wl, ref_ts, days=84):
    """Compte les segments continus (>3 % montée, <-3 % descente) sur les 12 dernières semaines, par tranches de 5 min."""
    cutoff = ref_ts - days * 86400
    buckets = ["<5", "5-10", "10-15", "15-20", "20+"]
    up_cnt = {b: 0 for b in buckets}
    dn_cnt = {b: 0 for b in buckets}

    def _count(mask, target):
        run = 0
        for ok in mask:
            if ok:
                run += 1
            elif run > 0:
                mins = run * W / 60
                b = "<5" if mins < 5 else "5-10" if mins < 10 else "10-15" if mins < 15 else "15-20" if mins < 20 else "20+"
                target[b] += 1
                run = 0
        if run > 0:
            mins = run * W / 60
            b = "<5" if mins < 5 else "5-10" if mins < 10 else "10-15" if mins < 15 else "15-20" if mins < 20 else "20+"
            target[b] += 1

    for s, w in wl:
        if s["start"] < cutoff:
            continue
        _count((w["grade"] > 0.03) & (w["v"] > 0.3), up_cnt)
        _count((w["grade"] < -0.03) & (w["v"] > 0.3), dn_cnt)
    return {"buckets": buckets, "uphill": [up_cnt[b] for b in buckets], "downhill": [dn_cnt[b] for b in buckets]}


def weekly_elevation(wl):
    """D+ / D- et temps hebdomadaires par classe de pente (pour histogrammes empilés)."""
    from datetime import datetime, timedelta
    up_cls = [(2, 4, "2-4%"), (4, 6, "4-6%"), (6, 8, "6-8%"), (8, 10, "8-10%"), (10, 12, "10-12%"), (12, 15, "12-15%"), (15, 100, ">15%")]
    dn_cls = [(-4, -2, "-2 à -4%"), (-6, -4, "-4 à -6%"), (-10, -6, "-6 à -10%"), (-15, -10, "-10 à -15%"), (-20, -15, "-15 à -20%"), (-100, -20, "<-20%")]
    weeks = {}
    for s, w in wl:
        dt = datetime.fromtimestamp(s["start"])
        mon = (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")
        if mon not in weeks:
            weeks[mon] = {"up_m": [0.0] * len(up_cls), "up_min": [0.0] * len(up_cls),
                          "dn_m": [0.0] * len(dn_cls), "dn_min": [0.0] * len(dn_cls)}
        wk = weeks[mon]
        g = w["grade"] * 100
        dalt = w["dalt"]
        for i, (lo, hi, _) in enumerate(up_cls):
            m = (g >= lo) & (g < hi) & (dalt > 0)
            if m.any():
                wk["up_m"][i] += float(dalt[m].sum())
                wk["up_min"][i] += float(m.sum() * W / 60)
        for i, (lo, hi, _) in enumerate(dn_cls):
            m = (g >= lo) & (g < hi) & (dalt < 0)
            if m.any():
                wk["dn_m"][i] += float(np.abs(dalt[m]).sum())
                wk["dn_min"][i] += float(m.sum() * W / 60)
    keys = sorted(weeks.keys())
    return {
        "weeks": keys,
        "up_labels": [c[2] for c in up_cls],
        "dn_labels": [c[2] for c in dn_cls],
        "up_m": [[round(weeks[k]["up_m"][i]) for k in keys] for i in range(len(up_cls))],
        "up_min": [[round(weeks[k]["up_min"][i], 1) for k in keys] for i in range(len(up_cls))],
        "dn_m": [[round(weeks[k]["dn_m"][i]) for k in keys] for i in range(len(dn_cls))],
        "dn_min": [[round(weeks[k]["dn_min"][i], 1) for k in keys] for i in range(len(dn_cls))],
    }


def hr_cost_and_zones(wl, hrmax, hr_crit=None):
    """Coût cardiaque de l'allure (Vitesse GAP vs FC P25/P50/P75) et zones (Karvonen + FC critique)."""
    gap = np.concatenate([w["gap"] for _, w in wl]) * 3.6
    v = np.concatenate([w["v"] for _, w in wl])
    hr = np.concatenate([w["hr"] for _, w in wl])
    ok = np.isfinite(hr) & np.isfinite(gap) & (v > 1.2) & (hr > 0.45 * hrmax) & (hr <= hrmax)
    cost = []
    for sp in np.arange(6.0, 22.5, 0.5):
        m = ok & (gap >= sp - 0.25) & (gap < sp + 0.25)
        if m.sum() >= 15:
            cost.append({"speed_kmh": float(sp), "p25": float(np.percentile(hr[m], 25)),
                         "p50": float(np.percentile(hr[m], 50)), "p75": float(np.percentile(hr[m], 75)), "n": int(m.sum())})
    hr_rest = 55.0
    hrr = max(hrmax - hr_rest, 60.0)
    valid_hr = hr[np.isfinite(hr) & (hr > 0.35 * hrmax)]
    tot_h = len(valid_hr) * W / 3600

    def _bucket(bounds):
        out = []
        for lo_bpm, hi_bpm, lab in bounds:
            m = (valid_hr >= (0 if lo_bpm is None else lo_bpm)) & (valid_hr < (999 if hi_bpm is None else hi_bpm))
            hrs = float(m.sum() * W / 3600)
            out.append({"label": lab, "lo_bpm": lo_bpm, "hi_bpm": hi_bpm,
                        "hours": round(hrs, 1), "pct": round(100 * hrs / tot_h, 1) if tot_h else 0.0})
        return out

    karv_bounds = [
        (None, round(hr_rest + 0.60 * hrr), "Z1 Récup"),
        (round(hr_rest + 0.60 * hrr), round(hr_rest + 0.70 * hrr), "Z2 Endurance"),
        (round(hr_rest + 0.70 * hrr), round(hr_rest + 0.80 * hrr), "Z3 Tempo"),
        (round(hr_rest + 0.80 * hrr), round(hr_rest + 0.90 * hrr), "Z4 Seuil"),
        (round(hr_rest + 0.90 * hrr), None, "Z5 VO2"),
    ]
    zones_karv = _bucket(karv_bounds)

    zones_crit = None
    if hr_crit and hr_crit > 0.5 * hrmax:
        crit_bounds = [
            (None, round(0.85 * hr_crit), "Z1 Récup"),
            (round(0.85 * hr_crit), round(0.90 * hr_crit), "Z2 Endurance"),
            (round(0.90 * hr_crit), round(0.95 * hr_crit), "Z3 Tempo"),
            (round(0.95 * hr_crit), round(1.00 * hr_crit), "Z4 Seuil"),
            (round(1.00 * hr_crit), None, "Z5 Supra-seuil"),
        ]
        zones_crit = _bucket(crit_bounds)

    return {"cost": cost, "zones": zones_karv, "zones_crit": zones_crit, "hr_crit": hr_crit,
            "total_hr_h": round(tot_h, 1), "hr_coverage_pct": round(100 * len(valid_hr) / max(len(hr), 1), 0)}


def resilience_metrics(sessions, ref_ts):
    """Assiduité, charge récente (4 sem vs 4 fenêtres précédentes) et calendrier 28 jours."""
    from datetime import datetime, timedelta
    ref_dt = datetime.fromtimestamp(ref_ts).date()
    day_map = {}
    week_set = set()
    for s in sessions:
        d = datetime.fromtimestamp(s["start"]).date()
        is_hard = s["dur_h"] >= 1.25 or s["dist_km"] >= 15 or s["gain"] >= 500
        prev = day_map.get(d)
        day_map[d] = "hard" if (prev == "hard" or is_hard) else "run"
        week_set.add(d - timedelta(days=d.weekday()))
    cal_28 = []
    for i in range(27, -1, -1):
        d = ref_dt - timedelta(days=i)
        cal_28.append({"date": d.isoformat(), "status": day_map.get(d, "rest")})

    # Blocs de 28 jours (actuel + 4 précédents)
    blocks = []
    for b in range(5):
        hi_ts = ref_ts - b * 28 * 86400
        lo_ts = hi_ts - 28 * 86400
        bs = [s for s in sessions if lo_ts <= s["start"] < hi_ts]
        blocks.append({"label": "4 dernières sem." if b == 0 else f"S-{4*(b+1)} à S-{4*b}",
                       "km": round(sum(s["dist_km"] for s in bs), 1),
                       "gain": round(sum(s["gain"] for s in bs)), "runs": len(bs)})

    cur_mon = ref_dt - timedelta(days=ref_dt.weekday())
    min_mon = min(week_set) if week_set else cur_mon
    tot_weeks = max(1, (cur_mon - min_mon).days // 7 + 1)
    streak = 0
    w_ptr = cur_mon
    if w_ptr not in week_set:
        w_ptr -= timedelta(days=7)
    while w_ptr in week_set:
        streak += 1
        w_ptr -= timedelta(days=7)

    this_w = [s for s in sessions if datetime.fromtimestamp(s["start"]).date() >= cur_mon]
    return {
        "calendar_28d": cal_28,
        "load_blocks": list(reversed(blocks)),
        "recent_km": blocks[0]["km"],
        "recent_gain": blocks[0]["gain"],
        "active_weeks_pct": round(100 * len(week_set) / tot_weeks, 0),
        "active_weeks": len(week_set),
        "total_weeks": tot_weeks,
        "streak_weeks": streak,
        "this_week_km": round(sum(s["dist_km"] for s in this_w), 1),
        "this_week_runs": len(this_w),
    }


def matrix_summary(cs_kmh, d_prime_m, cp_w, vam_crit_mh, mean_max_gap_kmh, longest_h,
                   durability_agg, hr_model_data, vam_curve, vdm_curve, resilience, weight_kg=None):
    """Scores 0–100 (barème trail transparent), score global, archétype et lectures rapides."""
    s_cs = _score(cs_kmh, 9.0, 19.0)
    wkg = (cp_w / weight_kg) if (cp_w and weight_kg and weight_kg > 30) else None
    s_wkg = _score(wkg, 2.5, 5.5)
    physio = _wavg([(s_cs, 0.5 if s_wkg is not None else 1.0), (s_wkg, 0.5)])

    s_long = _score(longest_h, 1.0, 6.0)
    long_d = next((d for d in (7200, 5400, 3600) if str(d) in mean_max_gap_kmh or d in mean_max_gap_kmh), None)
    v_long = mean_max_gap_kmh.get(str(long_d), mean_max_gap_kmh.get(long_d)) if long_d else None
    ratio_long = (v_long / cs_kmh) if (v_long and cs_kmh) else None
    endurance = _wavg([(s_long, 0.5), (_score(ratio_long, 0.65, 0.95), 0.5)])

    vam_10_15 = [r["p50"] for r in vam_curve if 10 <= r["grade"] <= 15]
    vam_mid = float(np.median(vam_10_15)) if vam_10_15 else None
    montee = _wavg([(_score(vam_crit_mh, 500.0, 1500.0), 0.6), (_score(vam_mid, 400.0, 1200.0), 0.4)])

    vdm_10_20 = [r["p50"] for r in vdm_curve if -20 <= r["grade"] <= -10]
    vdm_mid = float(np.median(vdm_10_20)) if vdm_10_20 else None
    descente = _wavg([(_score(vdm_mid, 700.0, 2200.0), 1.0)])

    short_vals = [mean_max_gap_kmh.get(str(d), mean_max_gap_kmh.get(d)) for d in (60, 120, 180)]
    short_vals = [v for v in short_vals if v]
    v_short = float(np.mean(short_vals)) if short_vals else None
    vitesse = _wavg([(_score(v_short, 12.0, 23.0), 0.7), (_score(d_prime_m, 50.0, 350.0), 0.3)])

    drift = (durability_agg or {}).get("pooled_pct_per_h")
    s_drift = _score(drift, -5.0, 0.0)
    s_assid = _score(resilience.get("active_weeks_pct"), 40.0, 100.0)
    resil = _wavg([(s_drift, 0.55), (s_assid, 0.45)])

    dims = [
        {"key": "endurance", "label": "Endurance", "score": endurance,
         "summary": f"Max {longest_h:.1f} h" + (f" · {ratio_long*100:.0f} % CS" if ratio_long else ""),
         "scale": "Sortie max 1–6 h · maintien 65–95 % CS"},
        {"key": "montee", "label": "Montée", "score": montee,
         "summary": " · ".join(p for p in [f"VAM crit. {vam_crit_mh:.0f} m/h" if vam_crit_mh else None,
                                           f"P50 10–15% : {vam_mid:.0f} m/h" if vam_mid else None] if p) or "données insuffisantes",
         "scale": "VAM crit. 500–1500 m/h · P50 10–15 % 400–1200 m/h"},
        {"key": "descente", "label": "Descente", "score": descente,
         "summary": f"VDM 10–20% : {vdm_mid:.0f} m/h" if vdm_mid else "données insuffisantes",
         "scale": "VDM médiane (-10 à -20 %) 700–2200 m/h"},
        {"key": "vitesse", "label": "Vitesse", "score": vitesse,
         "summary": f"1–3 min : {v_short:.1f} km/h" + (f" · D' {d_prime_m:.0f} m" if d_prime_m else ""),
         "scale": "1–3 min 12–23 km/h · D' 50–350 m"},
        {"key": "resilience", "label": "Résilience", "score": resil,
         "summary": " · ".join(p for p in [f"Dérive {drift:+.1f} %/h" if drift is not None else None,
                                           f"{resilience['active_weeks_pct']:.0f} % sem. actives"] if p),
         "scale": "Durabilité −5 à 0 %/h · assiduité 40–100 %"},
        {"key": "physiologie", "label": "Physiologie", "score": physio,
         "summary": f"CS {cs_kmh:.1f} km/h" + (f" · {wkg:.2f} W/kg" if wkg else (f" · CP {cp_w:.0f} W" if cp_w else "")),
         "scale": "CS 9–19 km/h" + (" · CP 2,5–5,5 W/kg" if wkg else "")},
    ]

    valid_scores = [d["score"] for d in dims if d["score"] is not None]
    global_score = round(float(np.mean(valid_scores)), 0) if valid_scores else None
    for d in dims:
        if d["score"] is not None and global_score is not None:
            diff = round(d["score"] - global_score)
            d["vs_profile"] = (f"+{diff} pts au-dessus de votre moyenne" if diff > 2
                               else (f"{diff} pts en dessous de votre moyenne" if diff < -2
                                     else "Dans la moyenne de votre profil"))
        else:
            d["vs_profile"] = "Données insuffisantes"

    archetype = "Électron libre"
    desc = "Vos atouts ne se rangent dans aucun moule : c'est un profil composite, fiez-vous au détail par dimension."
    if valid_scores and len(valid_scores) >= 4:
        best = max((d for d in dims if d["score"] is not None), key=lambda x: x["score"])
        if np.std(valid_scores) >= 12 and best["score"] - global_score >= 10:
            arch_map = {
                "montee": ("Grimpeur", "Votre moteur s'exprime particulièrement dès que la pente s'élève."),
                "descente": ("Descendeur", "Votre engagement et votre technique en descente font la différence."),
                "endurance": ("Diesel / Endurant", "Votre capacité à tenir la distance et durer est votre atout majeur."),
                "vitesse": ("Explosif", "Votre vitesse de base et votre réserve anaérobie dominent votre profil."),
                "resilience": ("Inépuisable", "Votre régularité et votre résistance à la fatigue portent votre profil."),
                "physiologie": ("Moteur aérobie", "Votre socle physiologique (CS / CP) est le point fort de votre profil."),
            }
            archetype, desc = arch_map.get(best["key"], (archetype, desc))

    return {"global_score": global_score, "archetype": archetype, "archetype_desc": desc, "dimensions": dims}
