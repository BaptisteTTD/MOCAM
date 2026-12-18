"""Reconstruction 3D : choix de la personne, correction des inversions gauche/droite,
triangulation pondérée, rejet des points aberrants, comblement des trous, lissage."""
import itertools
import warnings

import cv2
import numpy as np
from scipy.signal import butter, filtfilt

from .skeleton import (CORE_IDX, HAND_IDX, FACE_IDX, INDEX, JOINT_NAMES as _NAMES, LHAND_IDX, LOWER_IDX,
                       RHAND_IDX, SWAP_LOWER, SWAP_UPPER, swap_perm)


def undistort_normalized(pts, K, dist):
    """Pixels -> coordonnées normalisées (sans distorsion). pts (...,2), NaN conservés."""
    shp = pts.shape
    flat = pts.reshape(-1, 2).astype(np.float64)
    ok = np.isfinite(flat).all(1)
    out = np.full_like(flat, np.nan)
    if ok.any():
        u = cv2.undistortPoints(flat[ok].reshape(-1, 1, 2), K, dist).reshape(-1, 2)
        out[ok] = u
    return out.reshape(shp)


def triangulate(xn, w, Rt):
    """xn (V,N,2) coords normalisées, w (V,N) poids, Rt (V,3,4).
    Retourne X (N,3) et erreur de reprojection normalisée (V,N)."""
    V, N, _ = xn.shape
    x = np.nan_to_num(xn)
    A = np.zeros((N, 2 * V, 4))
    for v in range(V):
        P = Rt[v]
        A[:, 2 * v] = w[v, :, None] * (x[v, :, 0:1] * P[2] - P[0])
        A[:, 2 * v + 1] = w[v, :, None] * (x[v, :, 1:2] * P[2] - P[1])
    _, _, Vt = np.linalg.svd(A)
    Xh = Vt[:, -1]
    X = Xh[:, :3] / Xh[:, 3:4]
    err = np.full((V, N), np.nan)
    Xh1 = np.concatenate([X, np.ones((N, 1))], 1)
    for v in range(V):
        pc = Xh1 @ Rt[v].T
        with np.errstate(invalid="ignore", divide="ignore"):
            pr = pc[:, :2] / pc[:, 2:3]
            e = np.linalg.norm(pr - xn[v], axis=1)
            e[pc[:, 2] <= 0] = np.inf
        err[v] = e
    nviews = (w > 0).sum(0)
    X[nviews < 2] = np.nan
    return X, err


def score_reference(poses):
    """Score typique d'un point bien vu (médiane des points du corps, toutes vues). L'échelle
    des scores dépend du détecteur (RTMW donne ~1 à 7) : on raisonne en score relatif."""
    vals = []
    for p in poses:
        s = np.asarray(p["sc"])[..., :23]
        s = s[np.isfinite(s) & (s > 0)]
        if s.size:
            vals.append(s)
    return float(np.median(np.concatenate(vals))) if vals else 1.0


def score_weight(s, ref):
    """Poids d'un point 2D d'après son score relatif : 0 en dessous de la moitié du score
    typique (point deviné, souvent faux de plusieurs dizaines de pixels), 1 au-dessus de 0,9×."""
    with np.errstate(invalid="ignore"):
        return np.clip((np.asarray(s, float) / ref - 0.5) / 0.4, 0.0, 1.0)


def _thresholds(cfg):
    thr = np.full(133, cfg.get("score_body", 0.3), float)
    thr[HAND_IDX] = cfg.get("score_hands", 0.3)
    thr[FACE_IDX] = cfg.get("score_face", 0.5)
    return thr


# Segments dont la longueur ne change pas (ou peu) au cours d'une prise. Avec deux caméras à
# la même hauteur, gauche et droite sont sur la même ligne épipolaire : associer la hanche
# gauche d'une vue à la hanche droite de l'autre donne aussi un point 3D « cohérent », avec une
# erreur de reprojection parfois plus faible, mais un corps déformé (bassin 50 % trop large,
# tourné de 90°). La constance de ces longueurs départage les deux hypothèses.
SEGMENTS = [("l_hip", "r_hip"), ("l_shoulder", "r_shoulder"),
            ("l_shoulder", "r_hip"), ("r_shoulder", "l_hip"),
            ("l_hip", "l_knee"), ("r_hip", "r_knee"), ("l_knee", "l_ankle"), ("r_knee", "r_ankle"),
            ("l_shoulder", "l_elbow"), ("r_shoulder", "r_elbow"), ("l_elbow", "l_wrist"), ("r_elbow", "r_wrist")]
SEG_GROUP = np.array([0, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6])   # gauche et droite : même longueur
_SEG_CORE = [(CORE_IDX.index(INDEX[a]), CORE_IDX.index(INDEX[b])) for a, b in SEGMENTS]


def _segment_lengths(Xcore):
    return np.array([np.linalg.norm(Xcore[a] - Xcore[b]) for a, b in _SEG_CORE])


def _structure_dev(lengths, ref):
    """Écart relatif moyen aux longueurs de référence (0 = corps parfaitement constant).
    lengths (..., n_segments) ; renvoie un flottant, ou un tableau pour plusieurs corps."""
    r = ref[SEG_GROUP]
    with np.errstate(invalid="ignore", divide="ignore"):
        d = np.minimum(np.abs(np.asarray(lengths, float) / r - 1.0), 1.0)
    ok = np.isfinite(d)
    n = ok.sum(-1)
    out = np.where(n >= 3, np.where(ok, d, 0.0).sum(-1) / np.maximum(n, 1), 0.5)
    return float(out) if np.ndim(out) == 0 else out


# Points triangulés pour départager les hypothèses : le corps, plus la tête et les pieds qui
# disent de quel côté l'acteur regarde (le nez et les orteils sont devant).
_HYP_NAMES = ("l_shoulder", "r_shoulder", "l_elbow", "r_elbow", "l_wrist", "r_wrist",
              "l_hip", "r_hip", "l_knee", "r_knee", "l_ankle", "r_ankle",
              "nose", "l_eye", "r_eye", "l_ear", "r_ear",
              "l_big_toe", "l_small_toe", "l_heel", "r_big_toe", "r_small_toe", "r_heel")
HYP_IDX = [INDEX[n] for n in _HYP_NAMES]
_H = {n: i for i, n in enumerate(_HYP_NAMES)}
_NCORE = len(CORE_IDX)
assert HYP_IDX[:_NCORE] == CORE_IDX
_HYP_LOWER = np.array([INDEX[n] in LOWER_IDX for n in _HYP_NAMES])
# échange gauche/droite des étiquettes 3D, haut ou bas du corps, en indices de HYP_IDX
_HSW_U = np.array([_H[_NAMES[SWAP_UPPER[g]]] for g in HYP_IDX])
_HSW_L = np.array([_H[_NAMES[SWAP_LOWER[g]]] for g in HYP_IDX])


def _unit(v):
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(n > 1e-9, v / n, np.nan)


def _cos(a, b):
    c = np.sum(_unit(a) * _unit(b), -1)
    return np.where(np.isfinite(c), c, 0.0)


def chirality(Xh):
    """Cohérence anatomique de l'étiquetage gauche/droite d'un corps 3D (Z vers le haut).
    Xh (..., len(HYP_IDX), 3). Renvoie (haut, bas, torsion), cosinus dans [-1, 1] :
    haut : l'avant des épaules (gauche -> droite, vers le haut) va du côté du nez ;
    bas : l'avant du bassin va du côté des orteils et des genoux pliés ;
    torsion : épaules et bassin orientés dans le même sens (pas de buste tourné de 180°).
    0 quand on ne peut pas mesurer. Inverser les étiquettes d'un groupe change le signe."""
    g = lambda n: Xh[..., _H[n], :]
    hip = (g("l_hip") + g("r_hip")) / 2
    sh = (g("l_shoulder") + g("r_shoulder")) / 2
    up = sh - hip
    up = np.where(np.isfinite(up), up, np.array([0.0, 0.0, 1.0]))
    lat_s, lat_h = g("l_shoulder") - g("r_shoulder"), g("l_hip") - g("r_hip")
    ears = (g("l_ear") + g("r_ear")) / 2
    eyes = (g("l_eye") + g("r_eye")) / 2
    mid = np.where(np.isfinite(ears), ears, eyes)
    head = g("nose") - mid
    c_up = _cos(np.cross(lat_s, up), head)
    fwd_l = np.cross(lat_h, up)
    feet = 0.0
    for s in ("l", "r"):
        toe = (g(f"{s}_big_toe") + g(f"{s}_small_toe")) / 2 - g(f"{s}_heel")
        feet = feet + np.where(np.isfinite(toe), toe, 0.0)
        H, K, A = g(f"{s}_hip"), g(f"{s}_knee"), g(f"{s}_ankle")
        u = _unit(A - H)
        o = (K - H) - u * np.sum((K - H) * u, -1, keepdims=True)    # genou plié : vers l'avant
        o = np.where(np.isfinite(o), o, 0.0)
        on = np.linalg.norm(o, axis=-1, keepdims=True)
        # genou nettement plié (> 4 cm de la ligne hanche-cheville) : il indique l'avant
        feet = feet + 0.15 * o / np.maximum(on, 1e-9) * np.clip(on / 0.04 - 1, 0, 1)
    c_low = _cos(fwd_l, feet)
    c_tw = _cos(lat_s, lat_h)
    return c_up, c_low, c_tw


def _relabel(Xh, au, al):
    if au:
        Xh = Xh[..., _HSW_U, :]
    if al:
        Xh = Xh[..., _HSW_L, :]
    return Xh


def reconstruct(cams, poses, delays, fps, volume, cfg=None, log=print, frames=None,
                return_choices=False, return_errors=False):
    """cams : liste de dict(K, dist, R, t). poses : liste de dict(kp (T,P,133,2), sc (T,P,133)).
    delays[v] : décalage (s) de la vue v par rapport à la vue 0 (référence).
    Retourne X (T,133,3) en mètres dans le repère du sol, et des statistiques.

    Pour chaque image, toutes les hypothèses sont triangulées : quelle personne dans chaque
    vue, et, dans chaque vue (la référence comprise), gauche/droite inversés ou non pour le
    haut et pour le bas du corps. Une hypothèse est notée sur l'erreur de reprojection, la
    constance des longueurs du corps et la cohérence anatomique (nez et pieds devant, buste
    dans le sens du bassin) ; le choix est fait sur toute la prise à la fois (Viterbi) en
    imposant la continuité de chaque articulation d'une image à l'autre.
    choices[i] = (personne choisie par vue (image, indice) ou None, permutation des 133
    points de chaque vue ou None)."""
    cfg = cfg or {}
    V = len(cams)
    Rt = np.stack([np.hstack([c["R"], np.asarray(c["t"], float).reshape(3, 1)]) for c in cams])
    fx = np.array([c["K"][0, 0] for c in cams])
    thr = _thresholds(cfg)
    sref = score_reference(poses)
    max_err_px = cfg.get("max_reproj_px", 25.0)
    w_struct = cfg.get("structure_weight", 40.0)
    w_chir = cfg.get("chirality_weight", 6.0)
    w_move = cfg.get("continuity_weight", 250.0)       # coût (px) par mètre de saut
    v_max = cfg.get("continuity_speed", 1.5)           # m/s tolérés sans coût (médiane du corps)
    keep = int(cfg.get("hypotheses_kept", 8))
    lo, hi = volume
    T = poses[0]["kp"].shape[0]
    X_all = np.full((T, 133, 3), np.nan)
    chosen_err = np.full(T, np.nan)
    hyp = np.array(HYP_IDX)
    perms = {(u, l): np.array(swap_perm(u, l)) for u in (0, 1) for l in (0, 1)}

    # pré-calcul des coordonnées normalisées
    norm = [undistort_normalized(p["kp"], c["K"], c["dist"]) for p, c in zip(poses, cams)]

    def build(per_view, combo, bits, idx=None):
        n = 133 if idx is None else len(idx)
        xs = np.full((V, n, 2), np.nan)
        ws = np.zeros((V, n))
        for v in range(V):
            if combo[v] is None:
                continue
            x, s = per_view[v][combo[v]][:2]
            p = perms[bits[v]]
            if idx is not None:
                p = p[idx]
            x, s = x[p], s[p]
            xs[v], ws[v] = x, np.where(s >= thr[p], score_weight(s, sref), 0.0)
        return xs, ws

    # 1) toutes les hypothèses de chaque image
    rels = list(itertools.product([0, 1], repeat=V - 1))
    H = {}            # image -> dict de tableaux (une ligne par hypothèse)
    views_of = {}
    for i in (range(T) if frames is None else frames):
        per_view = []
        for v in range(V):
            j = int(round(i + delays[v] * fps))
            if j < 0 or j >= poses[v]["kp"].shape[0]:
                per_view.append([])
                continue
            sc = poses[v]["sc"][j]
            people = [p for p in range(sc.shape[0]) if np.nanmax(sc[p]) > 0]
            per_view.append([(norm[v][j, p], sc[p], j, p) for p in people])
        if sum(1 for pv in per_view if pv) < 2:
            continue
        rows = dict(base=[], pen=[], X=[], lengths=[], combo=[], bits=[])
        for combo in itertools.product(*[range(len(pv)) if pv else [None] for pv in per_view]):
            tri = {}
            for r in rels:            # tout le corps inversé ou non, vue par vue (relatif à la vue 0)
                bits = [(0, 0)] + [(f, f) for f in r]
                xs, ws = build(per_view, combo, bits, hyp)
                X, err = triangulate(xs, ws, Rt)
                e = err * fx[:, None]
                tri[r] = (X, np.where((ws > 0) & np.isfinite(e), e, np.nan))
            for ru in rels:           # haut et bas du corps : choix indépendants
                for rl in rels:
                    X = np.where(_HYP_LOWER[:, None], tri[rl][0], tri[ru][0])
                    E = np.where(_HYP_LOWER[None], tri[rl][1], tri[ru][1])[:, :_NCORE]
                    ok = np.isfinite(E)
                    if ok.sum() < 6:
                        continue
                    med = float(np.median(E[ok]))
                    if med > max_err_px * 2:
                        continue
                    pelvis = np.nanmean(X[[_H["l_hip"], _H["r_hip"]]], 0)
                    pen = 0.0
                    if not np.all(np.isfinite(pelvis)):
                        pen += 50
                    elif np.any(pelvis < lo) or np.any(pelvis > hi):
                        pen += 100
                    pen += 0.25 * (sum(ru) + sum(rl))
                    L = _segment_lengths(X[:_NCORE])
                    for au in (0, 1):     # étiquetage absolu : même points 3D, gauche/droite échangés
                        for al in (0, 1):
                            rows["base"].append(med)
                            rows["pen"].append(pen)
                            rows["X"].append(_relabel(X, au, al))
                            rows["lengths"].append(L)
                            rows["combo"].append(combo)
                            rows["bits"].append([(au, al)] + [(f ^ au, g ^ al) for f, g in zip(ru, rl)])
        if rows["base"]:
            Xh = np.array(rows["X"])
            cu, cl, ct = chirality(Xh)
            H[i] = dict(base=np.array(rows["base"]), pen=np.array(rows["pen"]), X=Xh,
                        chir=w_chir * ((1 - cu) + (1 - cl)) / 2 + 2 * w_chir * np.maximum(0.0, -ct),
                        lengths=np.array(rows["lengths"]), combo=rows["combo"], bits=rows["bits"])
            views_of[i] = per_view

    # 2) choix sur toute la prise : coût de chaque image + continuité des articulations
    def unary(h, ref):
        u = h["base"] + h["pen"] + h["chir"]
        if ref is not None:
            u = u + w_struct * _structure_dev(h["lengths"], ref)
        return u

    # coûts cumulés de chaque image (pour repartir après un trou)
    _last_D = {}

    def choose_all(ref):
        _last_D.clear()
        order = sorted(H)
        prev, back, kept = None, {}, {}
        max_gap = max(1, int(0.5 * fps))
        for i in order:
            h = H[i]
            u = unary(h, ref)
            k = np.argsort(u)[:keep * 4]
            kept[i] = k
            Xn = h["X"][k, :_NCORE]
            if prev is None or i - prev[0] > max_gap:
                D = u[k] + (0.0 if prev is None else prev[2].min())
                back[i] = None
            else:
                gap = i - prev[0]
                d = np.linalg.norm(Xn[None] - prev[1][:, None], axis=-1)      # (m, n, articulations)
                if np.isfinite(d).all():
                    md = np.median(d, axis=-1)
                else:
                    with np.errstate(all="ignore"), warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        md = np.nanmedian(d, axis=-1)
                    md = np.where(np.isfinite(md), md, 0.0)
                tot = prev[2][:, None] + w_move * np.maximum(0.0, md - v_max * gap / fps)
                bp = np.argmin(tot, 0)
                D = u[k] + tot[bp, np.arange(len(k))]
                back[i] = (prev[0], bp)
            _last_D[i] = D
            prev = (i, Xn, D)
        out = {}
        if prev is None:
            return out
        idx = len(order) - 1
        s = int(np.argmin(prev[2]))
        while idx >= 0:
            i = order[idx]
            out[i] = int(kept[i][s])
            b = back[i]
            idx -= 1
            if b is None:
                if idx >= 0:
                    s = int(np.argmin(_last_D[order[idx]]))
            else:
                s = int(b[1][s])
        return out

    def reference(sel):
        L = np.array([H[i]["lengths"][k] for i, k in sel.items()])
        if len(L) < 10:
            return None
        ref = np.array([np.nanmedian(L[:, SEG_GROUP == g]) if np.isfinite(L[:, SEG_GROUP == g]).any()
                        else np.nan for g in range(SEG_GROUP.max() + 1)])
        return ref if np.isfinite(ref).sum() >= 3 else None

    sel = choose_all(None)
    ref = reference(sel) if w_struct > 0 else None
    if ref is not None:
        sel = choose_all(ref)
        ref = reference(sel)      # une seconde passe, avec des références plus propres
        sel = choose_all(ref) if ref is not None else sel

    choices = {}
    swaps = 0
    E_all = np.full((T, len(CORE_IDX)), np.nan)   # erreur de reprojection (px) des points du corps
    for i, k in sorted(sel.items()):
        h, per_view = H[i], views_of[i]
        combo, bits = h["combo"][k], h["bits"][k]
        xs, ws = build(per_view, combo, bits)
        choices[i] = ([None if c is None else per_view[v][c][2:] for v, c in enumerate(combo)],
                      [None if c is None else perms[bits[v]] for v, c in enumerate(combo)])
        swaps += int(any(b != (0, 0) for v, b in enumerate(bits) if combo[v] is not None))
        X, err = triangulate(xs, ws, Rt)
        e_px = np.nanmax(np.where(ws > 0, err * fx[:, None], 0), axis=0)
        E_all[i] = np.where(np.isfinite(X[CORE_IDX, 0]), e_px[CORE_IDX], np.nan)
        X[e_px > max_err_px] = np.nan
        X_all[i] = X
        chosen_err[i] = h["base"][k]
        if frames is None and i % 300 == 0:
            log(f"    triangulation {i}/{T}")
    stats = dict(frames=T, frames_ok=int(np.isfinite(chosen_err).sum()),
                 median_reproj_px=float(np.nanmedian(chosen_err)) if np.isfinite(chosen_err).any() else None,
                 lr_swaps_fixed=swaps,
                 body_lengths_m=None if ref is None else [round(float(v), 3) for v in ref])
    if return_errors:
        return X_all, stats, E_all
    if return_choices:
        return X_all, stats, choices
    return X_all, stats


# ----------------------------------------------------------------------------- membres cachés

def clean_detections(poses, fps, half_s=0.12):
    """Erreurs isolées du détecteur, corrigées dans chaque vidéo avant toute interpolation (sinon une
    seule image fausse se mélange à ses voisines et entraîne l'échange des deux bras en 3D) :
    * gauche et droite permutés pendant une ou quelques images, pour tout le corps ou pour une seule
      paire (épaules croisées en X alors que les coudes sont justes) : remis dans l'ordre ;
    * point qui saute loin de sa trajectoire puis revient : ignoré sur cette image.
    Un vrai croisement de membres est progressif : il n'est pas concerné.
    Renvoie (poses, points permutés, points ignorés)."""
    from numpy.lib.stride_tricks import sliding_window_view
    single = [(INDEX["l_" + n], INDEX["r_" + n]) for n in
              ("eye", "ear", "shoulder", "elbow", "wrist", "hip", "knee", "ankle", "big_toe", "small_toe", "heel")]
    out, n_swap, n_spike = [], 0, 0
    for p, rate in zip(poses, fps):
        kp, sc = np.array(p["kp"], float), np.array(p["sc"], copy=True)
        T = len(kp)
        h = max(2, int(round(half_s * rate)))
        if T < 4 * h:
            out.append(p)
            continue
        for q in range(kp.shape[1]):
            K = kp[:, q]
            K = np.where((np.nan_to_num(sc[:, q]) > 0)[..., None], K, np.nan)
            with np.errstate(all="ignore"), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                torso = np.nanmedian(np.linalg.norm(K[:, INDEX["l_shoulder"]] - K[:, INDEX["l_hip"]], axis=1))
                if not np.isfinite(torso):
                    continue

                def around(Z):
                    """médiane et dispersion des images voisines (sans l'image elle-même)"""
                    w = sliding_window_view(np.concatenate([np.repeat(Z[:1] * np.nan, h, 0), Z,
                                                            np.repeat(Z[:1] * np.nan, h, 0)]), 2 * h + 1, axis=0)
                    w = np.delete(w, h, axis=-1)
                    m = np.nanmedian(w, axis=-1)
                    return m, np.nanmedian(np.linalg.norm(w - m[..., None], axis=-2), axis=-1)
                for _ in range(2):
                    med, _ = around(K[:, :23])
                    for a, b in single:
                        keep = np.linalg.norm(K[:, a] - med[:, a], axis=1) + np.linalg.norm(K[:, b] - med[:, b], axis=1)
                        alt = np.linalg.norm(K[:, b] - med[:, a], axis=1) + np.linalg.norm(K[:, a] - med[:, b], axis=1)
                        apart = np.linalg.norm(med[:, a] - med[:, b], axis=1)
                        sw = np.where((alt < 0.4 * keep) & (apart > 0.12 * torso))[0]
                        if not len(sw):
                            continue
                        ia, ib = [a], [b]
                        if a == INDEX["l_wrist"]:          # la main suit son poignet
                            ia, ib = [a] + LHAND_IDX, [b] + RHAND_IDX
                        for A in (K, kp[:, q], sc[:, q]):
                            t = A[np.ix_(sw, ia)].copy()
                            A[np.ix_(sw, ia)] = A[np.ix_(sw, ib)]
                            A[np.ix_(sw, ib)] = t
                        n_swap += len(sw)
                med, spread = around(K[:, :23])
                jump = np.linalg.norm(K[:, :23] - med, axis=-1)
                bad = (jump > 0.22 * torso) & (spread < 0.25 * jump)
                bad[:, [INDEX[n] for n in ("l_elbow", "r_elbow", "l_wrist", "r_wrist")]] &= (
                    jump[:, [INDEX[n] for n in ("l_elbow", "r_elbow", "l_wrist", "r_wrist")]] > 0.35 * torso)
            sc[:, q, :23] = np.where(bad, 0.0, sc[:, q, :23])
            n_spike += int(bad.sum())
        out.append(dict(p, kp=kp.astype(np.asarray(p["kp"]).dtype), sc=sc))
    return out, n_swap, n_spike


def hide_guessed(poses, hand_min=0.8, sure=0.7, elbow_min=0.6):
    """Retire les points que le détecteur a devinés au lieu de les voir.

    Une main cachée (derrière le dos, par le corps) reçoit quand même 21 points, posés au hasard ou
    sur l'autre main ; leur score est faible mais pas nul, et ils font tourner le poignet et sauter
    le bras. Dans chaque vue : main au score moyen trop bas ignorée ; deux mains au même endroit :
    celle dont le poignet est le moins sûr est ignorée (de vraies mains jointes ont deux poignets
    nets) ; le coude d'un bras dont le poignet est ignoré doit être nettement vu.
    L'autre caméra et la continuité du mouvement prennent le relais. Renvoie (poses, nombre)."""
    ref = score_reference(poses)
    out, n = [], 0
    for p in poses:
        kp, sc = np.asarray(p["kp"]), np.array(p["sc"], copy=True)
        seen = np.nanmax(np.nan_to_num(sc), axis=-1) > 0
        rel = np.nan_to_num(sc) / ref
        hand, wrist, bad = {}, {}, {}
        for s, idx in (("l", LHAND_IDX), ("r", RHAND_IDX)):
            hand[s] = rel[..., idx].mean(-1)
            wrist[s] = rel[..., INDEX[f"{s}_wrist"]]
            bad[s] = hand[s] < hand_min
        with np.errstate(invalid="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            palm = np.concatenate([np.linalg.norm(kp[..., i[0], :] - kp[..., i[9], :], axis=-1)[seen & (hand[s] > 0.9)]
                                   for s, i in (("l", LHAND_IDX), ("r", RHAND_IDX))])
            size = np.nanmedian(palm) if np.isfinite(palm).any() else np.nan
            gap = np.linalg.norm(kp[..., LHAND_IDX, :] - kp[..., RHAND_IDX, :], axis=-1).mean(-1)
            wgap = np.linalg.norm(kp[..., INDEX["l_wrist"], :] - kp[..., INDEX["r_wrist"], :], axis=-1)
            same = (gap < 0.6 * size) | (wgap < 0.4 * size)
        for s, o in (("l", "r"), ("r", "l")):
            b = seen & (bad[s] | (same & (wrist[s] < wrist[o]) & (wrist[s] < sure)))
            i, j = np.where(b)
            sc[np.ix_(range(sc.shape[0]), range(sc.shape[1]), LHAND_IDX if s == "l" else RHAND_IDX)] *= ~b[..., None]
            low = b & (wrist[s] < sure)
            sc[..., INDEX[f"{s}_wrist"]] *= ~low
            sc[..., INDEX[f"{s}_elbow"]] *= ~(low & (rel[..., INDEX[f"{s}_elbow"]] < elbow_min))
            n += len(i)
        out.append(dict(p, kp=kp, sc=sc))
    return out, n


# ----------------------------------------------------------------------------- nettoyage

def remove_spikes(X, fps, max_jump=0.15, win=7):
    """Supprime les points qui s'écartent brutalement de leur médiane locale."""
    from numpy.lib.stride_tricks import sliding_window_view
    T = X.shape[0]
    if T < win:
        return X
    pad = win // 2
    Xp = np.concatenate([np.repeat(X[:1], pad, 0), X, np.repeat(X[-1:], pad, 0)], 0)
    Xp = np.where(np.isfinite(Xp), Xp, np.nan)
    w = sliding_window_view(Xp, win, axis=0)  # (T,133,3,win)
    with np.errstate(all="ignore"), __import__("warnings").catch_warnings():
        __import__("warnings").simplefilter("ignore")
        med = np.nanmedian(w, axis=-1)
    d = np.linalg.norm(X - med, axis=-1)
    out = X.copy()
    out[d > max_jump] = np.nan
    return out


def fill_gaps(X, max_gap):
    """Interpolation linéaire des trous courts (<= max_gap images)."""
    T, J, _ = X.shape
    out = X.copy()
    t = np.arange(T)
    for j in range(J):
        ok = np.isfinite(X[:, j, 0])
        if ok.sum() < 2 or ok.all():
            continue
        idx = np.where(ok)[0]
        interp = np.stack([np.interp(t, idx, X[idx, j, k]) for k in range(3)], 1)
        # longueur de chaque trou
        miss = ~ok
        start = None
        for f in range(T + 1):
            m = f < T and miss[f]
            if m and start is None:
                start = f
            elif not m and start is not None:
                if start > 0 and f < T and (f - start) <= max_gap:
                    out[start:f, j] = interp[start:f]
                start = None
    return out


def smooth(X, fps, cutoff_body=6.0, cutoff_hands=8.0, order=2):
    """Filtre de Butterworth aller-retour (sans décalage) : possible car en différé."""
    out = X.copy()
    cut = np.full(X.shape[1], cutoff_body)
    cut[HAND_IDX] = cutoff_hands
    for c in np.unique(cut):
        wn = min(c / (fps / 2.0), 0.99)
        b, a = butter(order, wn)
        padlen = 3 * max(len(a), len(b))
        for j in np.where(cut == c)[0]:
            ok = np.isfinite(X[:, j, 0])
            # segments continus
            edges = np.flatnonzero(np.diff(np.concatenate([[0], ok.astype(int), [0]])))
            for s, e in zip(edges[::2], edges[1::2]):
                if e - s > padlen:
                    out[s:e, j] = filtfilt(b, a, X[s:e, j], axis=0)
    return out


def clean_hands(X, rel=0.35, wrist_tol=0.6):
    """Une main est un objet rigide : longueur de paume (poignet -> base du majeur) et largeur
    des jointures (index -> auriculaire) constantes. Quand elles s'écartent de plus de 35 % de
    leur valeur habituelle (main vue par la tranche, floue, ou mal reconnue), ou que le poignet
    de la main ne colle pas à celui du corps, la main de cette image est écartée : elle sera
    interpolée entre les images voisines au lieu de faire tourner l'avant-bras d'un coup."""
    out = X.copy()
    n_bad = 0
    for side, hidx in (("l", LHAND_IDX), ("r", RHAND_IDX)):
        h = lambda k: X[:, hidx[k]]
        palm = np.linalg.norm(h(0) - h(9), axis=1)
        kn = np.linalg.norm(h(5) - h(17), axis=1)
        wr = np.linalg.norm(h(0) - X[:, INDEX[f"{side}_wrist"]], axis=1)
        if np.isfinite(palm).sum() < 10:
            continue
        rp, rk = np.nanmedian(palm), np.nanmedian(kn)
        with np.errstate(invalid="ignore"):
            bad = ((np.abs(palm / rp - 1) > rel) | (np.abs(kn / rk - 1) > rel)
                   | (wr > wrist_tol * rp))
        bad &= np.isfinite(palm)
        out[np.ix_(bad, hidx)] = np.nan
        n_bad += int(bad.sum())
    return out, n_bad


def postprocess(X, fps, cfg=None):
    cfg = cfg or {}
    X, _ = clean_hands(X)
    X = remove_spikes(X, fps, max_jump=cfg.get("max_jump_m", 0.15))
    X = fill_gaps(X, max_gap=int(cfg.get("max_gap_s", 0.3) * fps))
    X = smooth(X, fps, cfg.get("cutoff_body_hz", 6.0), cfg.get("cutoff_hands_hz", 8.0))
    return X


def trim_take(X, fps, min_segment_s=1.0, min_gap_s=0.5):
    """Coupe le début et la fin de prise sans acteur exploitable : quelques images isolées
    (moins de min_segment_s), séparées du reste par un trou, avant le jeu ou après (quand
    l'acteur va arrêter les téléphones). Retourne (X coupé, première image gardée)."""
    ok = np.isfinite(X[:, CORE_IDX, 0]).mean(1) >= 0.5
    T = len(ok)
    segs, s0 = [], None
    for t in range(T + 1):
        if t < T and ok[t]:
            s0 = t if s0 is None else s0
        elif s0 is not None:
            segs.append((s0, t))
            s0 = None
    if not segs:
        return X, 0
    # on regroupe les morceaux séparés par de petits trous
    merged = [list(segs[0])]
    for a, b in segs[1:]:
        if a - merged[-1][1] < min_gap_s * fps:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    big = [m for m in merged if m[1] - m[0] >= min_segment_s * fps] or [max(merged, key=lambda m: m[1] - m[0])]
    first, last = big[0][0], big[-1][1]
    return X[first:last], first


# ----------------------------------------------------------------------------- cadences différentes

def _centroid(kp, sc, thr=0.3):
    ok = (sc >= thr) & np.isfinite(kp[:, 0])
    if ok.sum() < 3:
        return None
    return kp[ok].mean(0)


def resample_frames(X, fps_src, fps_dst):
    """Rééchantillonne une suite d'images (T, ...) de fps_src vers fps_dst par interpolation
    linéaire. Une valeur manquante (NaN) n'est interpolée que si ses deux voisines existent.
    Renvoie (X, fps_dst) ; inchangé si les cadences sont égales."""
    X = np.asarray(X, float)
    if not fps_dst or abs(fps_src - fps_dst) < 1e-6 or X.shape[0] < 2:
        return X, fps_src
    T = X.shape[0]
    n = int(np.floor((T - 1) * fps_dst / fps_src + 1e-9)) + 1
    t = np.arange(n) * (fps_src / fps_dst)              # positions dans les images source
    i0 = np.clip(np.floor(t).astype(int), 0, T - 1)
    i1 = np.clip(i0 + 1, 0, T - 1)
    w = (t - i0).reshape((-1,) + (1,) * (X.ndim - 1))
    a, b = X[i0], X[i1]
    out = a * (1 - w) + b * w
    exact = (w < 1e-9)
    out = np.where(exact & np.isfinite(a), a, out)       # image source exacte : pas de mélange
    return out, float(fps_dst)


def resample_pose(pose, fps_src, fps_dst, delay, T_dst, match_px=150.0):
    """Ramène les points 2D d'une caméra sur la base de temps commune (fps_dst), en tenant
    compte de son décalage (delay, s) : un événement au temps t de la référence apparaît au
    temps t + delay dans cette caméra. Interpolation linéaire entre les deux images voisines
    (avec appariement des personnes), donc synchro plus fine qu'une image et cadences mixtes
    (ex. 30 et 60 i/s) gérées sans dupliquer d'images."""
    kp, sc = pose["kp"], pose["sc"]
    Ts, P = kp.shape[:2]
    out_kp = np.full((T_dst,) + kp.shape[1:], np.nan, np.float32)
    out_sc = np.zeros((T_dst,) + sc.shape[1:], np.float32)
    s = (np.arange(T_dst) / fps_dst + delay) * fps_src
    a = np.floor(s).astype(int)
    w = s - a
    for i in np.where((a >= 0) & (a < Ts))[0]:
        ai, wi = a[i], float(w[i])
        bi = min(ai + 1, Ts - 1)
        if bi == ai or wi < 0.02 or wi > 0.98:
            k = bi if wi > 0.98 else ai
            out_kp[i], out_sc[i] = kp[k], sc[k]
            continue
        used = set()
        for p in range(P):
            if not np.nanmax(sc[ai, p]) > 0:
                continue
            ca = _centroid(kp[ai, p], sc[ai, p])
            best, bd = None, match_px
            if ca is not None:
                for q in range(P):
                    if q in used or not np.nanmax(sc[bi, q]) > 0:
                        continue
                    cb = _centroid(kp[bi, q], sc[bi, q])
                    if cb is not None and np.linalg.norm(cb - ca) < bd:
                        best, bd = q, np.linalg.norm(cb - ca)
            if best is None:          # pas de correspondance : image la plus proche
                out_kp[i, p], out_sc[i, p] = kp[ai, p], sc[ai, p]
                continue
            used.add(best)
            ka, kb = kp[ai, p], kp[bi, best]
            sa, sb = sc[ai, p], sc[bi, best]
            both = (sa > 0) & (sb > 0) & np.isfinite(ka[:, 0]) & np.isfinite(kb[:, 0])
            near_k, near_s = (ka, sa) if wi < 0.5 else (kb, sb)
            out_kp[i, p] = np.where(both[:, None], (1 - wi) * ka + wi * kb, near_k)
            out_sc[i, p] = np.where(both, np.minimum(sa, sb), near_s * (np.abs(wi - 0.5) > 0.25))
    return dict(kp=out_kp, sc=out_sc, width=pose.get("width"), height=pose.get("height"))


# ----------------------------------------------------------------------------- plusieurs acteurs

def mask_actor(poses, choices, X, cams, near_frac=0.05):
    """Retire des détections 2D la personne déjà reconstruite (X), pour chercher la suivante :
    la détection choisie dans chaque vue, et dans les vues où elle n'a pas servi, celle qui
    tombe sur sa reprojection (à near_frac de la taille de l'image près).
    poses : sur la base de temps commune (images de X). Renvoie (poses, détections retirées)."""
    out = [dict(p, kp=p["kp"].copy(), sc=p["sc"].copy()) for p in poses]
    n = 0
    for i, (sel, _) in choices.items():
        for v, c in enumerate(sel):
            if c is None:
                continue
            j, p = c
            if 0 <= j < out[v]["sc"].shape[0]:
                out[v]["sc"][j, p] = 0.0
                out[v]["kp"][j, p] = np.nan
                n += 1
    core = np.asarray(CORE_IDX)
    Xc = np.asarray(X, float)[:, core]                       # (T, nc, 3)
    T = Xc.shape[0]
    flat = Xc.reshape(-1, 3)
    ok = np.isfinite(flat).all(1)
    for v, c in enumerate(cams):
        kp, sc = out[v]["kp"], out[v]["sc"]
        Tv = min(T, kp.shape[0])
        if not ok.any() or Tv == 0:
            continue
        proj = np.full((flat.shape[0], 2), np.nan)
        rvec, _ = cv2.Rodrigues(np.asarray(c["R"], float))
        pts, _ = cv2.projectPoints(flat[ok].reshape(-1, 1, 3), rvec, np.asarray(c["t"], float).reshape(3, 1),
                                   np.asarray(c["K"], float), np.asarray(c["dist"], float).ravel())
        proj[ok] = pts.reshape(-1, 2)
        proj = proj.reshape(T, len(core), 2)[:Tv]
        size = float(max(c.get("width") or 1920, c.get("height") or 1080))
        d = np.linalg.norm(kp[:Tv][:, :, core] - proj[:, None], axis=-1)     # (T, P, nc)
        d = np.where(sc[:Tv][:, :, core] > 0.3, d, np.nan)
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            md = np.nanmedian(d, axis=-1)                                   # (T, P)
            cnt = np.isfinite(d).sum(-1)
        hit = (md < near_frac * size) & (cnt >= 4)
        if hit.any():
            n += int(hit.sum())
            sc[:Tv][hit] = 0.0
            kp[:Tv][hit] = np.nan
    return out, n


def track_people(poses, fps, gate_frac=0.25, forget_s=1.0):
    """Le détecteur range les personnes d'une image dans un ordre quelconque. On les remet dans
    des « pistes » stables (la même personne garde la même place d'une image à l'autre), pour que
    les filtres image par image (clean_detections) suivent bien une seule personne."""
    from scipy.optimize import linear_sum_assignment
    out, moved = [], 0
    for p, rate in zip(poses, fps):
        kp, sc = np.asarray(p["kp"]), np.asarray(p["sc"])
        T, P = kp.shape[:2]
        if P < 2:
            out.append(p)
            continue
        size = float(max(p.get("width") or 1920, p.get("height") or 1080))
        forget = max(1, int(forget_s * rate))
        nk, ns = np.full_like(kp, np.nan), np.zeros_like(sc)
        last = [None] * P            # (centre, image) de chaque piste
        for t in range(T):
            dets = [q for q in range(P) if np.nanmax(sc[t, q]) > 0]
            if not dets:
                continue
            cents = [_centroid(kp[t, q], sc[t, q]) for q in dets]
            C = np.full((P, len(dets)), 1e5)
            for s in range(P):
                if last[s] is None or t - last[s][1] > forget:
                    continue
                for j, c in enumerate(cents):
                    if c is None:
                        continue
                    d = float(np.linalg.norm(c - last[s][0]))
                    C[s, j] = d if d < gate_frac * size else 1e6
            rows, cols = linear_sum_assignment(C)
            for s, j in zip(rows, cols):
                q = dets[j]
                nk[t, s], ns[t, s] = kp[t, q], sc[t, q]
                moved += int(s != q)
                if cents[j] is not None:
                    last[s] = (cents[j], t)
        out.append(dict(p, kp=nk, sc=ns))
    return out, moved
