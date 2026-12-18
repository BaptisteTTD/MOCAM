"""Enchaînement complet d'une prise."""
import itertools
import json
import os
import re
import shutil
import time
import unicodedata

import cv2
import numpy as np

from . import autocalib, fbx, intrinsics, markers as mk, motion_opt, pose2d, sync, syncbody, triangulate, video
from .paths import ROOT
from .skeleton import INDEX, JOINT_NAMES

DEFAULT_STUDIO = {
    "cameras": ["iphone", "poco"],
    "fps": 60,
    "output_fps": 30,     # cadence des animations exportées (FBX corps et visage)
    "face_front": True,   # tourner la prise pour que l'acteur regarde vers -Y (l'avant de Blender)
    "max_height": 1080,
    "marker_height": 0.01,
    "markers": [
        {"name": "A", "color": "rouge", "position": [0.0, 0.0, 0.0]},
        {"name": "B", "color": "vert", "position": [2.5, 0.0, 0.0]},
        {"name": "C", "color": "bleu", "position": [2.5, 2.5, 0.0]},
        {"name": "D", "color": "jaune", "position": [0.0, 2.5, 0.0]},
        {"name": "E", "color": "rouge", "position": [0.0, 1.25, 0.0]},
    ],
    "volume": {"margin": 0.5, "height": 2.3},
    # taille de l'acteur (cm) : le squelette exporté est mis à cette taille (vide = échelle des boules)
    "actor_height_cm": None,
    # personnes capturées en même temps (1, ou 2 en bêta) : la 2e donne <prise>_acteur2.fbx
    "actors": 1,
    "character": "",        # personnage animé après chaque traitement (studio/personnages/<id>) ; vide : MOCAM Bot
    "blender": "",          # chemin de blender.exe pour l'export FBX (vide = recherche automatique)
    "fbx": True,            # créer <prise>.fbx (squelette Mixamo animé) après le traitement
    "sync_by_motion": True,  # affiner la synchro du bip avec le mouvement de l'acteur
    "pose": {"mode": "performance", "device": "cpu", "backend": "onnxruntime"},
    "reconstruction": {"score_body": 0.3, "score_hands": 0.3, "score_face": 0.5,
                       "max_reproj_px": 25.0},
    "filtering": {"max_jump_m": 0.15, "max_gap_s": 0.3,
                  "cutoff_body_hz": 6.0, "cutoff_hands_hz": 8.0},
    # affinage global du mouvement (os de longueur constante, fluidité, pieds posés)
    "refine": {"enabled": True, "smooth_body": 2.0, "smooth_hands": 8.0, "bone_weight": 2000.0,
               "contact_weight": 2500.0,
               "knee_weight": 2000.0, "knee_min_deg": 2.0, "knee_side_deg": 30.0, "tie_weight": 3000.0},
}


def load_studio(studio_dir):
    path = os.path.join(studio_dir, "studio.json")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for k, v in DEFAULT_STUDIO.items():
        cfg.setdefault(k, v)
    h = cfg["marker_height"]
    for m in cfg["markers"]:
        p = list(m["position"]) + [0.0] * (3 - len(m["position"]))
        m["position_3d"] = [p[0], p[1], p[2] + h]
    return cfg


def init_studio(studio_dir):
    os.makedirs(os.path.join(studio_dir, "intrinseques"), exist_ok=True)
    path = os.path.join(studio_dir, "studio.json")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_STUDIO, f, indent=2, ensure_ascii=False)
    return path


def _markers_for_solver(cfg):
    return [dict(m, position=m["position_3d"]) for m in cfg["markers"]]


def _lens(meta, name):
    return ((meta or {}).get("cameras", {}).get(name, {}) or {}).get("lens") or "wide"


def _fov(meta, name):
    """Champ de vision choisi dans l'app (équivalent zoom), ou None (prises plus anciennes)."""
    c = ((meta or {}).get("cameras", {}).get(name, {}) or {})
    try:
        v = float(c.get("fov"))
        return v if 0.2 <= v <= 10 else None
    except (TypeError, ValueError):
        return None


def _evaluate_layout(views, ml):
    """Pose de chaque caméra pour une disposition donnée ; score total (plus bas = mieux)."""
    total, poses = 0.0, []
    for v in views:
        try:
            p = mk.solve_camera_pose(v["bg"], ml, v["K"], v["dist"], lens=v["lens"], cands=v["cands"],
                                     fov=v.get("fov"))
        except RuntimeError:
            p = None
        poses.append(p)
        total += p["score"] if p else 100.0
    return total, poses


def _layout_ok(poses, max_rms=8.0):
    # focale nominale (pas encore affinée) : quelques pixels d'écart restent normaux
    return all(p is not None and p["rms"] <= max_rms for p in poses)


FEMININE = {"vert": "verte", "bleu": "bleue", "violet": "violette"}


def _boule(m):
    return f"la boule {FEMININE.get(m['color'], m['color'])} ({m['name']})"


def choose_layout(views, mlist, log=print, swaps=True):
    """Disposition des boules qui explique le mieux toutes les caméras.

    * telle que décrite dans studio.json, ou son symétrique (B et C de l'autre côté de la
      ligne A-D : mêmes distances, seul le sens change) : pris en compte sans rien dire de plus ;
    * deux boules de couleurs différentes échangées : retenu seulement si c'est nettement
      mieux, avec un message pour l'utilisateur.
    Retourne (marqueurs, poses, description) ; poses[i] vaut None si la caméra i échoue."""
    base = []
    for mir in (False, True):
        ml = mk.mirrored(mlist) if mir else mlist
        sc, ps = _evaluate_layout(views, ml)
        base.append((sc, mir, ps, ml))
    base.sort(key=lambda r: (round(r[0], 2), r[1]))
    found = []
    for i, j in itertools.combinations(range(len(mlist)) if swaps else [], 2):
        if mlist[i]["color"] == mlist[j]["color"]:
            continue
        for mir in (False, True):
            ml = mk.swapped(mlist, i, j)
            ml = mk.mirrored(ml) if mir else ml
            sc, ps = _evaluate_layout(views, ml)
            found.append((sc, mir, ps, ml, (i, j)))
    found.sort(key=lambda r: (round(r[0], 2), r[1]))   # à égalité : l'explication sans miroir
    sc, mir, poses, ml = base[0]
    if found and _layout_ok(found[0][2]) and (not _layout_ok(poses) or found[0][0] < 0.7 * sc):
        sc, mir, poses, ml, (i, j) = found[0]
        a, b = mlist[i], mlist[j]
        log(f"  ATTENTION : {_boule(a)} et {_boule(b)} semblent échangées par rapport à studio.json. "
            "Le traitement en tient compte ; vous pouvez les laisser ainsi.")
        return ml, poses, f"{a['name']}<->{b['name']}" + (" miroir" if mir else "")
    if mir and _layout_ok(poses):
        log("  disposition des boules en miroir par rapport à studio.json (B et C de l'autre côté "
            "de la ligne A-D) : prise en compte automatiquement")
    return ml, poses, "miroir" if mir else "telle que décrite"


def calibrate_extrinsics(cfg, studio_dir, norm_videos, work, log=print, meta=None):
    mlist = _markers_for_solver(cfg)
    views = []
    for name, path in norm_videos.items():
        ipath = os.path.join(studio_dir, "intrinseques", f"{name}.json")
        info = video.video_info(path)
        bg = video.median_frame(path)
        cv2.imwrite(os.path.join(work, f"fond_{name}.jpg"), bg)
        fixed = os.path.exists(ipath)   # calibration optique au damier (optionnelle)
        if fixed:
            intr = intrinsics.scaled_to(intrinsics.load(ipath), info["width"], info["height"])
            K, dist = intr["K"], intr["dist"]
        else:                           # sans damier : focale de l'objectif, affinée ensuite
            K, dist = None, None
        frames = video.sample_frames(path, 30)
        views.append(dict(name=name, info=info, bg=bg, K=K, dist=dist, fixed=fixed, lens=_lens(meta, name),
                          fov=_fov(meta, name), cands=mk.find_candidates(bg, mlist, frames)))
    mlist, poses, layout = choose_layout(views, mlist, log)
    failed = [v["name"] for v, p in zip(views, poses) if p is None]
    if failed:
        raise RuntimeError(
            f"Boules introuvables ou incohérentes pour : {', '.join(failed)}. Chaque caméra doit voir au "
            "moins 4 boules, et leur disposition doit correspondre à studio.json (mêmes distances). "
            f"Regardez fond_*.jpg dans {work}.")
    # positions réellement utilisées (miroir / inversion) : reprises pour l'export
    by_name = {m["name"]: m for m in mlist}
    for m in cfg["markers"]:
        m["position_3d"] = list(by_name[m["name"]]["position"])
    vol = mk.volume_box(mlist, cfg["volume"]["margin"], cfg["volume"]["height"])
    cams = []
    for v, pose in zip(views, poses):
        name, info = v["name"], v["info"]
        dbg = mk.draw_debug(v["bg"], mlist, pose["K"], pose["dist"], pose, vol)
        cv2.imwrite(os.path.join(work, f"calibration_{name}.jpg"), dbg)
        miss = f" (non utilisées : {', '.join(pose['missing'])})" if pose["missing"] else ""
        if v["fixed"]:
            src = "damier"
        elif pose.get("aligned"):
            src = "approximative : boules vues presque alignées"
        else:
            src = "estimée par les boules"
        log(f"  {name} : erreur {pose['rms']:.2f} px, focale {pose['K'][0, 0]:.0f} px ({src}), "
            f"caméra à ({pose['center'][0]:.2f}, {pose['center'][1]:.2f}, {pose['center'][2]:.2f}) m{miss}")
        if pose["rms"] > 4:
            log(f"  ATTENTION {name} : erreur élevée, vérifiez calibration_{name}.jpg")
        f_nom = (v["K"] if v["K"] is not None else
                 mk.default_K(info["width"], info["height"], v["lens"], v.get("fov")))[0, 0]
        cams.append(dict(name=name, K=pose["K"], dist=np.asarray(pose["dist"], float), R=pose["R"],
                         t=np.asarray(pose["t"]), center=pose["center"], rms=pose["rms"],
                         width=info["width"], height=info["height"],
                         marker_obs=pose["marker_obs"], intrinsics_fixed=v["fixed"],
                         lens=v["lens"], f_nominal=float(f_nom)))
    return cams, vol


def actor_height(X):
    """Taille approximative de l'acteur (m) d'après la longueur médiane des jambes
    (hanche -> cheville ≈ 0,49 × la taille). Sert à repérer une erreur d'échelle :
    distances entre boules de studio.json différentes de la réalité."""
    J = {n: i for i, n in enumerate(JOINT_NAMES)}
    legs = []
    for side in ("l", "r"):
        a = np.linalg.norm(X[:, J[f"{side}_hip"]] - X[:, J[f"{side}_knee"]], axis=1)
        b = np.linalg.norm(X[:, J[f"{side}_knee"]] - X[:, J[f"{side}_ankle"]], axis=1)
        legs.append(a + b)
    leg = np.concatenate(legs)
    leg = leg[np.isfinite(leg)]
    if len(leg) < 10:
        return None
    return float(np.median(leg) / 0.49)


def _seg_median(X, a, b):
    v = np.linalg.norm(X[:, a] - X[:, b], axis=1)
    v = v[np.isfinite(v)]
    return float(np.median(v)) if v.size > 10 else None


def rig_height(X):
    """Taille (m) du squelette Mixamo exporté, debout, du sol au sommet de la tête.

    Même règle que l'add-on Blender (create_mixamo_armature) : cuisses, tibias, buste et cou
    mesurés sur la prise, chevilles et crâne en proportion. Saisir la taille réelle de
    l'acteur met donc le squelette exporté exactement à cette taille."""
    def mid(a, b):
        return (X[:, INDEX[a]] + X[:, INDEX[b]]) / 2
    seg = {}
    for k, (a, b) in dict(thigh=("hip", "knee"), shin=("knee", "ankle")).items():
        v = [_seg_median(X, INDEX[f"{s}_{a}"], INDEX[f"{s}_{b}"]) for s in ("l", "r")]
        v = [x for x in v if x is not None]
        if not v:
            return None
        seg[k] = float(np.mean(v))
    Y = np.stack([mid("l_hip", "r_hip"), mid("l_shoulder", "r_shoulder"), mid("l_ear", "r_ear")], axis=1)
    torso, neck = _seg_median(Y, 0, 1), _seg_median(Y, 1, 2)
    if torso is None or neck is None:
        return None
    sc = (seg["thigh"] + seg["shin"]) / 0.85
    return seg["shin"] + seg["thigh"] + torso + neck + 0.24 * sc


def target_height_m(cfg, meta, key="actor_height_cm"):
    """Taille indiquée pour l'acteur (take.json de la prise, sinon studio.json), en m.
    key : "actor2_height_cm" pour le 2e acteur d'une capture à deux."""
    for src in (meta or {}, cfg):
        v = src.get(key)
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if 50 <= v <= 260:
            return v / 100.0
    return None


def actor_name(cfg, meta, n):
    """Nom donné à l'acteur n (1 ou 2), sinon « Acteur n »."""
    key = "actor_name" if n == 1 else "actor2_name"
    for src in (meta or {}, cfg or {}):
        v = str(src.get(key) or "").strip()
        if v:
            return v
    return f"Acteur {n}"


def scale_actor(X, k):
    """Met un acteur à l'échelle k autour de sa propre position au sol, image par image (le
    trajet dans la pièce et les pieds au sol ne changent pas, seule la taille du corps change)."""
    if abs(k - 1.0) < 1e-9:
        return X
    X = np.asarray(X, float)
    hips = (X[:, INDEX["l_hip"]] + X[:, INDEX["r_hip"]]) / 2
    ok = np.isfinite(hips).all(1)
    root = np.zeros((X.shape[0], 3))
    if ok.any():
        idx = np.where(ok)[0]
        for a in (0, 1):
            root[:, a] = np.interp(np.arange(X.shape[0]), idx, hips[idx, a])
    return root[:, None] + k * (X - root[:, None])


def scale_world(X, cams, vol, s):
    """Met toute la scène à l'échelle autour de l'origine (le sol reste le sol)."""
    X = X * s
    for c in cams:
        c["t"] = (np.asarray(c["t"], float) * s).reshape(np.shape(c["t"]))
        c["center"] = [float(v) * s for v in c["center"]]
    vol = (np.asarray(vol[0], float) * s, np.asarray(vol[1], float) * s)
    return X, cams, vol


def facing_angle(X, fps, seconds=2.0):
    """Direction (degrés, 0 = +X, -90 = -Y) vers laquelle regarde l'acteur au début de la prise,
    tirée des épaules et des hanches (gauche -> droite). None si on ne peut pas la mesurer."""
    L = (X[:, 5] + X[:, 11]) / 2
    R = (X[:, 6] + X[:, 12]) / 2
    v = R - L
    f = np.stack([-v[:, 1], v[:, 0]], 1)                 # Z vers le haut x (gauche -> droite)
    ok = np.isfinite(f).all(1) & (np.linalg.norm(f, axis=1) > 1e-3)
    for n in (int(seconds * fps), len(f)):
        sel = ok[:n]
        if sel.sum() >= max(5, 0.2 * min(n, len(f))):
            u = f[:n][sel] / np.linalg.norm(f[:n][sel], axis=1, keepdims=True)
            m = u.mean(0)
            if np.linalg.norm(m) > 0.3:                   # direction assez nette
                return float(np.degrees(np.arctan2(m[1], m[0])))
    return None


def rotate_world(X, cams, vol, markers, deg, pivot):
    """Tourne toute la scène de deg degrés autour de l'axe vertical passant par pivot (x, y)."""
    a = np.radians(deg)
    Q = np.array([[np.cos(a), -np.sin(a), 0.0], [np.sin(a), np.cos(a), 0.0], [0.0, 0.0, 1.0]])
    p = np.array([pivot[0], pivot[1], 0.0])
    X = (X - p) @ Q.T + p
    for c in cams:
        R = np.asarray(c["R"], float)
        t = np.asarray(c["t"], float).reshape(3)
        c["R"] = R @ Q.T
        c["t"] = (t + R @ (p - Q.T @ p)).reshape(np.shape(c["t"]))
        c["center"] = [float(v) for v in Q @ (np.asarray(c["center"], float) - p) + p]
    corners = np.array([[x, y, z] for x in (vol[0][0], vol[1][0]) for y in (vol[0][1], vol[1][1])
                        for z in (vol[0][2], vol[1][2])], float)
    corners = (corners - p) @ Q.T + p
    vol = (corners.min(0), corners.max(0))
    markers = [dict(m, position_3d=[float(v) for v in Q @ (np.asarray(m["position_3d"], float) - p) + p])
               for m in markers]
    return X, cams, vol, markers


def load_take_meta(take_dir):
    """Métadonnées écrites par MOCAM Studio (take.json), ou None pour une prise manuelle."""
    path = os.path.join(take_dir, "take.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def compute_delays(norm_videos, manual=None, take_meta=None, log=print):
    names = list(norm_videos)
    manual = manual or {}
    audio = {n: video.read_audio(norm_videos[n]) for n in names}

    # 0) mode autonome : téléphones sans PC, bip joué par un des téléphones (ou clap)
    if take_meta and take_meta.get("standalone") and not manual and len(names) > 1:
        return _standalone_delays(names, audio, take_meta, log)

    # 1) prise lancée par MOCAM Studio : bips joués par le PC (départ, et arrêt)
    chirps = (take_meta or {}).get("chirps_at_pc") or (
        [take_meta["chirp_at_pc"]] if take_meta and take_meta.get("chirp_at_pc") else [])
    if chirps and not manual:
        offs = [(c - chirps[0]) / 1000.0 for c in chirps]
        cams = take_meta.get("cameras", {})
        st = {n: (cams.get(n) or {}).get("started_at_pc") for n in names}
        clocks = all(v is not None for v in st.values())
        found = {}
        for n in names:
            if clocks:       # le bip ne peut être qu'à l'instant donné par les horloges
                found[n] = sync.find_expected_chirps(audio[n], [(c - st[n]) / 1000.0 for c in chirps])
            else:
                peaks = sync.find_chirps(audio[n], max_n=len(chirps) + 2)
                found[n] = sync.match_chirps(peaks, offs)
            desc = ", ".join(f"{t:.3f} s" for _, t in sorted(found[n].items())) or "aucun"
            log(f"  {n} : bip(s) trouvé(s) à {desc}")
        common = set.intersection(*(set(f) for f in found.values())) if found else set()
        if clocks:
            # tout le son de la pièce : contrôle les bips, ou les remplace s'ils sont inaudibles
            prior = [-(st[n] - st[names[0]]) / 1000.0 for n in names]
            amb = [(0.0, True)] + [sync.ambient_delay(audio[names[0]], audio[n], p)
                                   for n, p in zip(names[1:], prior[1:])]
            if common:
                d = [float(np.mean([found[n][k] - found[names[0]][k] for k in common])) for n in names]
                if any(ok and abs(a - b) > 0.08 for a, (b, ok) in zip(d, amb)):
                    log("  bips contredits par le reste du son : ignorés")
                    common = set()
            if not common:
                log("  ATTENTION : bip de synchro inaudible (volume du PC coupé ou trop bas ?).")
                take_meta["_sync_rough"] = not all(ok for _, ok in amb)
                delays = [0.0]
                for n, p, (a, ok) in zip(names[1:], prior[1:], amb[1:]):
                    delays.append(a if ok else p)
                    log(f"  {n} : décalage {delays[-1] * 1000:+.1f} ms par rapport à {names[0]} "
                        + ("(son de la pièce)" if ok else "(horloges des téléphones, approximatif)"))
                return delays
        if common:
            ks = sorted(common)
            delays = []
            for n in names:
                d = [found[n][k] - found[names[0]][k] for k in ks]
                delays.append(float(np.mean(d)))
                if n != names[0]:
                    drift = (d[-1] - d[0]) * 1000 if len(d) > 1 else None
                    extra = f", dérive {drift:+.1f} ms entre les 2 bips" if drift is not None else ""
                    log(f"  {n} : décalage {delays[-1] * 1000:+.1f} ms par rapport à {names[0]}"
                        f" ({len(ks)} bip(s){extra})")
                    if drift is not None and abs(drift) > 20:
                        log("  ATTENTION : forte dérive entre les deux bips, vérifiez les cadences.")
            return delays

    # 2) prise manuelle : clap au début
    delays = [0.0]
    for n in names[1:]:
        if n in manual:
            d, conf = float(manual[n]), None
        else:
            d, conf = sync.audio_delay(audio[names[0]], audio[n])
        delays.append(d)
        c = "manuel" if conf is None else f"confiance {conf:.1f}"
        log(f"  {n} : décalage {d * 1000:+.1f} ms par rapport à {names[0]} ({c})")
        if conf is not None and conf < 1.5:
            log("  ATTENTION : synchro audio peu fiable. Faites un clap net au début, "
                "ou indiquez le décalage avec --decalage.")
    return delays


def _two_actor_heights(Xa, Xb, cfg, meta, log):
    """Capture à deux : reconnaît chaque acteur à sa taille (le plus grand avec la plus grande
    taille saisie), met la scène à l'échelle moyenne des deux, puis chaque corps à sa taille exacte.
    Renvoie (X acteur 1, X acteur 2, stats)."""
    t1 = target_height_m(cfg, meta)
    t2 = target_height_m(cfg, meta, "actor2_height_cm")
    n1, n2 = actor_name(cfg, meta, 1), actor_name(cfg, meta, 2)
    ha, hb = rig_height(Xa), rig_height(Xb)
    st = {}
    if ha and hb:
        log(f"  tailles mesurées : {ha * 100:.0f} cm et {hb * 100:.0f} cm")
    if ha and hb and t1 and t2:
        keep = abs(np.log(ha / t1)) + abs(np.log(hb / t2))
        swap = abs(np.log(hb / t1)) + abs(np.log(ha / t2))
        if swap < keep:
            Xa, Xb, ha, hb = Xb, Xa, hb, ha
        if abs(t1 - t2) < 0.04:
            log(f"  ATTENTION : {n1} et {n2} ont presque la même taille : impossible de savoir qui est qui"
                " (vérifiez les deux FBX).")
        else:
            log(f"  {n1} ({t1 * 100:.0f} cm) et {n2} ({t2 * 100:.0f} cm) reconnus à leur taille")
    elif not (t1 and t2):
        log("  tailles des deux acteurs non indiquées : ordre des acteurs au hasard, échelle des boules gardée")
    pairs = [(t, h) for t, h in ((t1, ha), (t2, hb)) if t and h]
    if pairs:
        s = float(np.exp(np.mean([np.log(t / h) for t, h in pairs])))    # échelle de la scène
        if abs(s - 1) > 0.15:
            log(f"  ATTENTION : écart de {abs(s - 1) * 100:.0f} % entre les boules et les tailles saisies")
        # une seule échelle pour la pièce (positions, trajets), puis chaque corps à sa taille
        Xa, Xb = Xa * s, Xb * s
        st["scale_applied"] = s
        for (t, X, nm, key) in ((t1, Xa, n1, "a"), (t2, Xb, n2, "b")):
            h = rig_height(X)
            if t and h:
                X2 = scale_actor(X, t / h)
                if key == "a":
                    Xa = X2
                else:
                    Xb = X2
                log(f"  {nm} : {rig_height(X2) * 100:.0f} cm (indiquée)")
        st["_scale_world"] = s
    st["actor_name"], st["actor2_name"] = n1, n2
    st["actor2_height_m"] = rig_height(Xb)
    return Xa, Xb, st


def _standalone_delays(names, audio, take_meta, log):
    """Prise filmée en mode autonome : les bips de synchro sont joués par un téléphone, à des
    instants inconnus du PC. Ils sont cherchés dans chaque piste et superposés ; les horloges
    des téléphones (heure de départ de chaque vidéo) servent de guide, puis de secours."""
    cams = take_meta.get("cameras", {})
    st = {n: (cams.get(n) or {}).get("started_at_ms") for n in names}
    clocks = all(isinstance(v, (int, float)) for v in st.values())
    # téléphones jumelés : heures notées sur l'horloge du maître, justes à quelques ms près
    groups = {(cams.get(n) or {}).get("group") for n in names}
    paired = clocks and len(groups) == 1 and None not in groups
    win = 0.5 if paired else 3.0
    if paired:
        log("  téléphones jumelés : départs notés sur l'horloge du téléphone maître")
    peaks = {}
    for n in names:
        peaks[n] = sync.find_chirps(audio[n], max_n=8)
        desc = ", ".join(f"{t:.3f} s" for t, _ in peaks[n]) or "aucun"
        log(f"  {n} : bip(s) trouvé(s) à {desc}")
    ref = max(names, key=lambda n: (len(peaks[n]), -names.index(n)))
    # horloges : un son à t dans ref est à t - (départ de n - départ de ref) dans n
    prior = {n: -(st[n] - st[ref]) / 1000.0 for n in names} if clocks else {}
    rel, ok = {ref: 0.0}, bool(peaks[ref])
    for n in names:
        if n == ref:
            continue
        r = None
        if peaks[ref] and peaks[n]:
            if clocks:
                r = sync.align_chirp_sets(peaks[ref], peaks[n], prior[n], window=win)
            if r is None and not paired:
                r = sync.align_chirp_sets(peaks[ref], peaks[n])
        if r is not None:
            d, k, drift = r
            extra = f", dérive {drift * 1000:+.1f} ms" if drift is not None else ""
            log(f"  {n} : décalage {d * 1000:+.1f} ms par rapport à {ref} ({k} bip(s){extra})")
            if drift is not None and abs(drift) > 0.02:
                log("  ATTENTION : forte dérive entre les bips, vérifiez les cadences.")
        else:
            ok = False
            d, conf = sync.audio_delay(audio[ref], audio[n])
            if paired and abs(d - prior[n]) > 0.3:
                conf = 0.0          # son de la pièce en désaccord avec les horloges jumelées : non retenu
            if conf >= 1.5 or not clocks:
                log(f"  {n} : pas de bip commun, synchro par le clap : décalage {d * 1000:+.1f} ms"
                    f" (confiance {conf:.1f})")
                if conf < 1.5:
                    log("  ATTENTION : synchro audio peu fiable. Jouez le bip de synchro (bouton Bip)"
                        " pendant que tous les téléphones filment, ou faites un clap net.")
            else:
                d = prior[n]
                log(f"  {n} : ni bip ni clap net, synchro par les horloges des téléphones : "
                    f"{d * 1000:+.1f} ms (approximatif)")
        rel[n] = d
    take_meta["_chirp_ok"] = ok
    return [rel[n] - rel[names[0]] for n in names]


def _jsonable(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(type(o))


def export_motion(path, X, fps, cams, cfg, vol, stats):
    pos = [[None if not np.isfinite(p).all() else [round(float(v), 4) for v in p]
            for p in frame] for frame in X]
    data = {
        "format": "mocapcam", "version": 1, "fps": fps, "units": "m", "up": "Z",
        "joint_names": JOINT_NAMES, "frame_count": int(X.shape[0]),
        # temps (s) de la première image, par rapport au début de la vidéo de référence
        "start_time_s": stats.get("start_time_s", round(stats.get("first_frame", 0) / fps, 4)),
        "positions": pos,
        "cameras": [dict(name=c["name"], K=np.asarray(c["K"]).tolist(),
                         dist=np.asarray(c["dist"]).ravel().tolist(), width=c["width"],
                         height=c["height"], R=np.asarray(c["R"]).tolist(),
                         t=np.asarray(c["t"]).tolist(), center=list(c["center"]))
                    for c in cams],
        "markers": [dict(name=m["name"], color=m["color"], position=m["position_3d"])
                    for m in cfg["markers"]],
        "volume": {"min": vol[0].tolist(), "max": vol[1].tolist()},
        "stats": stats,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), default=_jsonable)
    return path


# --------------------------------------------------------------------------- personnages riggés

def characters_dir(studio_dir):
    return os.path.join(studio_dir, "personnages")


def list_characters(studio_dir):
    d = characters_dir(studio_dir)
    out = []
    if os.path.isdir(d):
        for cid in sorted(os.listdir(d)):
            mf = os.path.join(d, cid, "personnage.json")
            if os.path.exists(mf):
                try:
                    with open(mf, encoding="utf-8") as f:
                        m = json.load(f)
                except (OSError, ValueError):
                    continue
                m["id"] = cid
                out.append(m)
    return out


def get_character(studio_dir, cid):
    return next((c for c in list_characters(studio_dir) if c["id"] == cid), None)


# personnages fournis avec le programme (ex. Y Bot de Mixamo) : fichiers posés dans ce dossier,
# installés tout seuls dans studio/personnages/ et animés par défaut. Ce dossier n'est pas
# publié sur GitHub (les fichiers Mixamo ne peuvent pas être redistribués tels quels).
BUNDLED_DIR = os.path.join(ROOT, "personnages_fournis")
# même chose dans les Documents de l'utilisateur : ce dossier ne bouge pas quand on installe une
# nouvelle version de MOCAM Studio.exe (dézippée ailleurs), le personnage par défaut reste donc là
USER_BUNDLED_DIR = os.path.join(os.path.expanduser("~"), "Documents", "MOCAM", "personnages_fournis")
MODEL_EXTS = (".fbx", ".glb", ".gltf", ".blend")
# personnage natif de MOCAM, livré avec MOCAM Studio.exe et animé par défaut
NATIVE_CHARACTER = "mocam_bot"


def character_id(name):
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return (re.sub(r"[^A-Za-z0-9_\-]+", "_", s).strip("_")[:40] or "personnage").lower()


def _pretty_name(stem):
    """« YBot » -> « Y Bot », « x_bot » -> « x bot »."""
    s = re.sub(r"[_\-]+", " ", stem)
    return re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])|(?<=[a-z])(?=[A-Z])", " ", s).strip() or stem


def default_character(studio_dir, cfg):
    """Personnage animé après chaque traitement : celui choisi dans Studio, sinon le premier
    personnage natif (MOCAM Bot), sinon un autre personnage fourni, sinon aucun (le squelette
    seul est exporté)."""
    chars = list_characters(studio_dir)
    cid = (cfg or {}).get("character") or ""
    if any(c["id"] == cid for c in chars):
        return cid
    builtin = [c["id"] for c in chars if c.get("builtin")]
    if NATIVE_CHARACTER in builtin:
        return NATIVE_CHARACTER
    return builtin[0] if builtin else ""


def install_bundled_characters(studio_dir, blender=None, log=print, bundled_dir=None):
    """Installe les personnages du dossier personnages_fournis/ (une fois) et les marque
    « fournis ». Renvoie les identifiants installés ou mis à jour."""
    dirs = [bundled_dir] if bundled_dir else [BUNDLED_DIR, USER_BUNDLED_DIR]
    files, seen = [], set()
    for src_dir in dirs:
        if not os.path.isdir(src_dir):
            continue
        for fn in sorted(os.listdir(src_dir)):
            stem, ext = os.path.splitext(fn)
            if ext.lower() in MODEL_EXTS and character_id(stem) not in seen:
                seen.add(character_id(stem))
                files.append((src_dir, fn))
    if not files:
        return []
    root = characters_dir(studio_dir)
    os.makedirs(root, exist_ok=True)
    done = []
    for src_dir, fn in files:
        stem, ext = os.path.splitext(fn)
        cid = character_id(stem)
        d = os.path.join(root, cid)
        mf = os.path.join(d, "personnage.json")
        if os.path.exists(mf):                      # déjà là (importé à la main) : marqué fourni
            try:
                with open(mf, encoding="utf-8") as f:
                    m = json.load(f)
            except (OSError, ValueError):
                continue
            if not m.get("builtin"):
                m["builtin"] = True
                if m.get("name") == stem:
                    m["name"] = _pretty_name(stem)
                with open(mf, "w", encoding="utf-8") as f:
                    json.dump(m, f, indent=2, ensure_ascii=False)
                done.append(cid)
            continue
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, fn)
        shutil.copy2(os.path.join(src_dir, fn), dst)
        info = fbx.inspect_character(dst, os.path.join(d, "apercu.glb"), blender, log)
        if not info:
            shutil.rmtree(d, ignore_errors=True)
            log(f"personnage fourni {fn} non installé (Blender introuvable ou fichier illisible)")
            continue
        with open(mf, "w", encoding="utf-8") as f:
            json.dump(dict(name=_pretty_name(stem), file=fn, info=info, builtin=True,
                           created=time.strftime("%Y-%m-%d %H:%M:%S")), f, indent=2, ensure_ascii=False)
        log(f"personnage fourni installé : {_pretty_name(stem)}")
        done.append(cid)
    return done


ACTOR2 = "_acteur2"     # suffixe des fichiers du 2e acteur (capture à deux personnes, bêta)


def take_actors(take_dir):
    """Suffixes des acteurs d'une prise traitée : [""] ou ["", "_acteur2"]."""
    name = os.path.basename(os.path.normpath(take_dir))
    two = os.path.exists(os.path.join(take_dir, "mocapcam", f"{name}{ACTOR2}.mocap.json"))
    return ["", ACTOR2] if two else [""]


def root_mode_for(take_dir):
    """À deux acteurs, chacun garde sa place dans la pièce (ABSOLUTE) ; seul, l'acteur part de
    l'origine de la scène (RELATIVE)."""
    return "ABSOLUTE" if len(take_actors(take_dir)) > 1 else "RELATIVE"


def character_outputs(take_dir, cid, suffix=""):
    name = os.path.basename(os.path.normpath(take_dir)) + suffix
    return (os.path.join(take_dir, f"{name}_{cid}.fbx"),
            os.path.join(take_dir, "mocapcam", f"{name}_{cid}.glb"))


def animate_character(take_dir, studio_dir, cid, log=print, blender=None):
    """Anime un personnage riggé avec la prise : <prise>_<personnage>.fbx dans la prise
    (et <prise>_acteur2_<personnage>.fbx pour le 2e acteur d'une capture à deux)."""
    out = None
    for suffix in take_actors(take_dir):
        r = _animate_character_one(take_dir, studio_dir, cid, suffix, log, blender)
        out = out or r
    return out


def _animate_character_one(take_dir, studio_dir, cid, suffix, log, blender):
    name = os.path.basename(os.path.normpath(take_dir)) + suffix
    anim = os.path.join(take_dir, f"{name}.fbx")
    if not os.path.exists(anim):
        raise FileNotFoundError("FBX de la prise absent : traitez-la d'abord")
    ch = get_character(studio_dir, cid)
    if ch is None:
        raise FileNotFoundError(f"personnage inconnu : {cid}")
    src = os.path.join(characters_dir(studio_dir), cid, ch["file"])
    out, glb = character_outputs(take_dir, cid, suffix)
    os.makedirs(os.path.dirname(glb), exist_ok=True)
    if blender is None:
        blender = load_studio(studio_dir).get("blender") or None
    log(f"Animation de « {ch.get('name', cid)} » avec {name}…")
    rep = fbx.retarget(anim, src, out, glb, root_mode=root_mode_for(take_dir), blender=blender, log=log)
    if not rep:
        raise RuntimeError("le personnage n'a pas pu être animé (voir le journal)")
    return out


def _animated_characters(take_dir, studio_dir):
    return [c["id"] for c in list_characters(studio_dir) if os.path.exists(character_outputs(take_dir, c["id"])[0])]


def _load_positions(data):
    return np.array([[[np.nan] * 3 if p is None else p for p in fr] for fr in data["positions"]], float)


EXPORT_FPS = (24, 30, 60)


def take_export_fps(take_dir, cfg=None):
    """Cadence des FBX de la prise : celle choisie pour la prise (take.json), sinon celle du Studio."""
    meta = load_take_meta(take_dir) or {}
    v = meta.get("export_fps") or (cfg or {}).get("output_fps") or DEFAULT_STUDIO.get("output_fps", 30)
    return int(v)


def export_skeleton_fbx(take_dir, mocap_json, export_fps=None, blender=None, log=print, suffix=None):
    """FBX du squelette seul (<prise>.fbx) à la cadence voulue. La capture (.mocap.json) garde sa
    cadence d'origine : elle est rééchantillonnée dans un fichier à part pour l'export.
    Capture à deux acteurs : appelée pour chacun (suffix "" puis "_acteur2")."""
    if suffix is None:
        out = None
        name0 = os.path.basename(os.path.normpath(take_dir))
        for sfx in take_actors(take_dir):
            src = mocap_json if not sfx else os.path.join(take_dir, "mocapcam", f"{name0}{sfx}.mocap.json")
            r = export_skeleton_fbx(take_dir, src, export_fps, blender, log, suffix=sfx)
            out = out or r
        return out
    name = os.path.basename(os.path.normpath(take_dir)) + suffix
    src = mocap_json
    if export_fps:
        with open(mocap_json, encoding="utf-8") as f:
            data = json.load(f)
        fps = float(data["fps"])
        if abs(fps - export_fps) > 1e-6:
            X, fps2 = triangulate.resample_frames(_load_positions(data), fps, float(export_fps))
            data["positions"] = [[None if not np.isfinite(p).all() else [round(float(v), 4) for v in p]
                                  for p in frame] for frame in X]
            data["fps"], data["frame_count"] = fps2, int(X.shape[0])
            d = os.path.join(take_dir, "mocapcam", "export")
            os.makedirs(d, exist_ok=True)
            src = os.path.join(d, f"{name}.mocap.json")        # même nom : même nom d'animation
            with open(src, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"), default=_jsonable)
        log(f"  FBX exporté à {int(export_fps)} images/s")
    return fbx.export(src, os.path.join(take_dir, f"{name}.fbx"), blender=blender,
                      root_mode=root_mode_for(take_dir), log=log)


def _rescale_actor(take_dir, height_cm, actor, blender, log, studio_dir):
    name = os.path.basename(os.path.normpath(take_dir))
    path = os.path.join(take_dir, "mocapcam", f"{name}{ACTOR2 if actor == 2 else ''}.mocap.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    X = _load_positions(data)
    h = rig_height(X)
    if h is None:
        raise RuntimeError("squelette incomplet : taille impossible à mesurer")
    X = scale_actor(X, height_cm / 100.0 / h)
    data["positions"] = [[None if not np.isfinite(p).all() else [round(float(v), 4) for v in p]
                          for p in frame] for frame in X]
    st = data.setdefault("stats", {})
    st["actor_height_m"] = rig_height(X)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), default=_jsonable)
    key = "actor_height_cm" if actor == 1 else "actor2_height_cm"
    meta_path = os.path.join(take_dir, "take.json")
    meta = load_take_meta(take_dir) or {}
    meta[key] = round(height_cm, 1)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    rp = os.path.join(take_dir, "mocapcam", "rapport.json")
    if os.path.exists(rp):
        try:
            with open(rp, encoding="utf-8") as f:
                rep = json.load(f)
            rep["actor_height_m" if actor == 1 else "actor2_height_m"] = rig_height(X)
            with open(rp, "w", encoding="utf-8") as f:
                json.dump(rep, f, indent=2, ensure_ascii=False, default=_jsonable)
        except (OSError, ValueError):
            pass
    cfg = load_studio(studio_dir) if studio_dir else {}
    log(f"{name} : {actor_name(cfg, meta, actor)} mis(e) à {height_cm:.0f} cm")
    out = path
    if blender is not False:
        bl = blender or cfg.get("blender") or None
        out = export_skeleton_fbx(take_dir, os.path.join(take_dir, "mocapcam", f"{name}.mocap.json"),
                                  take_export_fps(take_dir, cfg), blender=bl, log=log) or path
        for cid in (_animated_characters(take_dir, studio_dir) if studio_dir else []):
            try:
                animate_character(take_dir, studio_dir, cid, log=log, blender=bl)
            except (RuntimeError, FileNotFoundError) as e:
                log(f"  {cid} : {e}")
    return out


def set_export_fps(take_dir, fps, studio_dir=None, blender=None, log=print):
    """Change la cadence des FBX d'une prise : enregistrée dans take.json ; si la prise est déjà
    traitée, son FBX et ceux des personnages animés sont refaits, sans retraiter."""
    fps = int(fps)
    if fps not in EXPORT_FPS:
        raise ValueError("cadence : 24, 30 ou 60 images/s")
    name = os.path.basename(os.path.normpath(take_dir))
    meta_path = os.path.join(take_dir, "take.json")
    meta = load_take_meta(take_dir) or {}
    meta["export_fps"] = fps
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    path = os.path.join(take_dir, "mocapcam", f"{name}.mocap.json")
    if not os.path.exists(path):
        log(f"{name} : sera exportée à {fps} images/s")
        return None
    cfg = load_studio(studio_dir) if studio_dir else {}
    bl = blender or cfg.get("blender") or None
    log(f"{name} : export à {fps} images/s")
    out = export_skeleton_fbx(take_dir, path, fps, blender=bl, log=log)
    for cid in (_animated_characters(take_dir, studio_dir) if studio_dir else []):
        try:
            animate_character(take_dir, studio_dir, cid, log=log, blender=bl)
        except (RuntimeError, FileNotFoundError) as e:
            log(f"  {cid} : {e}")
    return out


def rescale_take(take_dir, height_cm, blender=None, log=print, studio_dir=None, actor=1):
    """Met une prise déjà traitée à la taille indiquée (cm), sans refaire le traitement,
    puis recrée son FBX. Retourne le chemin du FBX (ou de la capture si pas de Blender).
    Capture à deux : actor (1 ou 2) choisit l'acteur ; seul son corps change de taille."""
    name = os.path.basename(os.path.normpath(take_dir))
    path = os.path.join(take_dir, "mocapcam", f"{name}.mocap.json")
    if not os.path.exists(path):
        raise FileNotFoundError(f"Prise non traitée : {take_dir}")
    height_cm = float(height_cm)
    if not 50 <= height_cm <= 260:
        raise ValueError("taille entre 50 et 260 cm")
    if len(take_actors(take_dir)) > 1:
        return _rescale_actor(take_dir, height_cm, int(actor), blender, log, studio_dir)
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    X = _load_positions(data)
    h = rig_height(X)
    if h is None:
        raise RuntimeError("squelette incomplet : taille impossible à mesurer")
    s = height_cm / 100.0 / h
    cams = [dict(c) for c in data.get("cameras", [])]
    vol = (data["volume"]["min"], data["volume"]["max"]) if "volume" in data else ([0, 0, 0], [0, 0, 0])
    X, cams, vol = scale_world(X, cams, vol, s)
    data["positions"] = [[None if not np.isfinite(p).all() else [round(float(v), 4) for v in p]
                          for p in frame] for frame in X]
    for c in cams:
        c["t"] = np.asarray(c["t"]).tolist()
    data["cameras"] = cams
    data["volume"] = {"min": np.asarray(vol[0]).tolist(), "max": np.asarray(vol[1]).tolist()}
    st = data.setdefault("stats", {})
    st["scale_applied"] = float(st.get("scale_applied") or 1.0) * s
    st["actor_height_m"] = rig_height(X)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), default=_jsonable)
    p2 = os.path.join(take_dir, "mocapcam", f"{name}{ACTOR2}.mocap.json")
    if os.path.exists(p2):           # 2e acteur : même échelle de la scène
        with open(p2, encoding="utf-8") as f:
            d2 = json.load(f)
        X2 = _load_positions(d2) * s
        d2["positions"] = [[None if not np.isfinite(q).all() else [round(float(v), 4) for v in q]
                            for q in frame] for frame in X2]
        d2["cameras"], d2["volume"] = data["cameras"], data["volume"]
        with open(p2, "w", encoding="utf-8") as f:
            json.dump(d2, f, separators=(",", ":"), default=_jsonable)
    meta_path = os.path.join(take_dir, "take.json")
    meta = {}
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    meta["actor_height_cm"] = round(height_cm, 1)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    rp = os.path.join(take_dir, "mocapcam", "rapport.json")
    if os.path.exists(rp):                              # taille affichée par Studio
        try:
            with open(rp, encoding="utf-8") as f:
                rep = json.load(f)
            rep["actor_height_m"] = st["actor_height_m"]
            with open(rp, "w", encoding="utf-8") as f:
                json.dump(rep, f, indent=2, ensure_ascii=False, default=_jsonable)
        except (OSError, ValueError):
            pass
    log(f"{name} : squelette mis à {height_cm:.0f} cm (× {s:.3f})")
    out = path
    if blender is not False:
        cfg = load_studio(studio_dir) if studio_dir else {}
        chars = _animated_characters(take_dir, studio_dir) if studio_dir else []
        out = export_skeleton_fbx(take_dir, path, take_export_fps(take_dir, cfg),
                                  blender=blender or cfg.get("blender") or None, log=log) or path
        for cid in chars:          # personnages déjà animés avec cette prise : refaits à la bonne taille
            try:
                animate_character(take_dir, studio_dir, cid, log=log, blender=blender or cfg.get("blender") or None)
            except (RuntimeError, FileNotFoundError) as e:
                log(f"  {cid} : {e}")
    return out


def process_take(studio_dir, take_dir, force=False, manual_delays=None, only_calib=False,
                 log=print):
    t0 = time.time()
    cfg = load_studio(studio_dir)
    work = os.path.join(take_dir, "mocapcam")
    os.makedirs(work, exist_ok=True)
    meta = load_take_meta(take_dir)
    if meta:   # prise MOCAM Studio : les caméras sont celles de la prise
        names = [n for n, c in meta["cameras"].items() if c.get("file")]
    else:
        names = cfg["cameras"]
    raw = video.find_camera_videos(take_dir, names)
    fps = cfg["fps"]

    log("1/6 Normalisation des vidéos (cadence fixe)…")
    norm, cam_fps = {}, {}
    for n, p in raw.items():
        # chaque vidéo garde sa cadence d'origine (30 ou 60 i/s…) : pas d'images dupliquées
        cam_fps[n] = min(video.native_fps(p), 120)
        norm[n] = video.normalize(p, os.path.join(work, f"norm_{n}_{cam_fps[n]}.mp4"), cam_fps[n],
                                  cfg["max_height"], force=force)
    fps = max(cam_fps.values())          # base de temps commune = la plus rapide
    log("  cadences : " + ", ".join(f"{n} {f} i/s" for n, f in cam_fps.items())
        + (f" -> interpolées sur une base commune de {fps} i/s" if len(set(cam_fps.values())) > 1 else ""))

    log("2/6 Synchronisation par le son…")
    delays = compute_delays(norm, manual_delays, meta, log)
    delays_s = list(delays)

    log("3/6 Calibration automatique par les boules au sol…")
    cams, vol = calibrate_extrinsics(cfg, studio_dir, norm, work, log, meta=meta)
    if only_calib:
        log(f"Images de contrôle dans {work}")
        return None

    log("4/6 Détection 2D corps + mains (long la première fois)…")
    poses = []
    for n, p in norm.items():
        poses.append(pose2d.run_video(p, os.path.join(work, f"pose2d_{n}_{cam_fps[n]}.npz"),
                                      force=force, log=log, **cfg["pose"]))

    poses, _ = triangulate.track_people(poses, [cam_fps[n] for n in norm])
    poses, crossed, spikes = triangulate.clean_detections(poses, [cam_fps[n] for n in norm])
    if crossed or spikes:
        log(f"  erreurs isolées du détecteur : {crossed} point(s) gauche/droite inversés remis en place, "
            f"{spikes} point(s) aberrant(s) ignoré(s)")
    poses, hidden = triangulate.hide_guessed(poses)
    if hidden:
        log(f"  mains cachées, ignorées dans la vue concernée : {hidden} image(s)")

    # toutes les caméras ramenées sur la même base de temps (décalage sous-image inclus)
    names = list(norm)
    T = int(poses[0]["kp"].shape[0] / cam_fps[names[0]] * fps)
    if not manual_delays and cfg.get("sync_by_motion", True):
        # le bip date le son ; l'image d'un téléphone peut être décalée de son propre son
        wide = not ((meta or {}).get("chirps_at_pc") or (meta or {}).get("chirp_at_pc")
                    or (meta or {}).get("_chirp_ok"))
        delays = syncbody.refine(cams, poses, names, [cam_fps[n] for n in names], fps, delays, T, vol,
                                 cfg["reconstruction"], log,
                                 search_s=1.0 if wide else 0.5 if (meta or {}).get("_sync_rough") else 0.35)
    delays_body = list(delays)
    poses = [triangulate.resample_pose(p, cam_fps[n], fps, d, T) for p, n, d in zip(poses, names, delays)]
    delays = [0.0] * len(poses)

    log("5/6 Affinage des caméras avec le corps de l'acteur, puis triangulation 3D…")
    cams, ac = autocalib.refine(cams, poses, delays, fps, vol, cfg["reconstruction"],
                                fixed_intrinsics=[c["intrinsics_fixed"] for c in cams], log=log)
    if ac:
        log(f"  {ac['observations']} observations ; erreur {ac['reproj_before_px']:.1f} px "
            f"-> {ac['reproj_after_px']:.1f} px")
        for c in ac["cameras"]:
            log(f"  {c['name']} : focale {c['focal_px']:.0f} px, déformation k1 {c['k1']:+.3f} k2 {c['k2']:+.3f}")
    X, stats, choices = triangulate.reconstruct(cams, poses, delays, fps, vol,
                                                cfg["reconstruction"], log, return_choices=True)
    log(f"  images reconstruites : {stats['frames_ok']}/{stats['frames']}, "
        f"erreur médiane {stats['median_reproj_px'] or float('nan'):.1f} px, "
        f"inversions gauche/droite corrigées : {stats['lr_swaps_fixed']}")
    n_actors = int((meta or {}).get("actors") or cfg.get("actors") or 1)
    second = None                    # (X, stats, choices, poses) du 2e acteur
    if n_actors >= 2:
        log("  capture à deux personnes (bêta) : recherche du 2e acteur…")
        poses2, removed = triangulate.mask_actor(poses, choices, X, cams)
        X2, st2, ch2 = triangulate.reconstruct(cams, poses2, delays, fps, vol,
                                               cfg["reconstruction"], log, return_choices=True)
        log(f"  2e acteur : images reconstruites {st2['frames_ok']}/{st2['frames']}, "
            f"erreur médiane {st2['median_reproj_px'] or float('nan'):.1f} px")
        if st2["frames_ok"] >= max(10, 0.1 * stats["frames_ok"]):
            second = (X2, st2, ch2, poses2)
        else:
            log("  ATTENTION : 2e acteur introuvable (vu par moins de deux caméras) : une seule personne exportée.")

    log("6/6 Nettoyage, affinage global du mouvement (quelques minutes), export FBX…")
    X = triangulate.postprocess(X, fps, cfg["filtering"])
    T0 = X.shape[0]
    Xt, first = triangulate.trim_take(X, fps)
    last = first + Xt.shape[0]
    if second is not None:           # mêmes images pour les deux acteurs : animations calées
        X2 = triangulate.postprocess(second[0], fps, cfg["filtering"])
        X2t, f2 = triangulate.trim_take(X2, fps)
        first, last = min(first, f2), max(last, f2 + X2t.shape[0])
        X2 = X2[first:last]
    X = X[first:last]
    stats["first_frame"] = int(first)
    if X.shape[0] < T0:
        log(f"  début/fin sans acteur coupés : {first / fps:.1f} s au début, "
            f"{(T0 - first - X.shape[0]) / fps:.1f} s à la fin")
    rcfg = dict(cfg["reconstruction"], **cfg.get("refine", {}))
    if rcfg.get("enabled", True):
        X, stats["global_refine"] = motion_opt.optimize(X, cams, poses, choices, fps, rcfg, log,
                                                        frames=np.arange(first, first + X.shape[0]))
        if second is not None:
            log("  2e acteur :")
            X2, _ = motion_opt.optimize(X2, cams, second[3], second[2], fps, rcfg, log,
                                        frames=np.arange(first, first + X2.shape[0]))
    nj = X.shape[1]
    ok = np.isfinite(X[..., 0])
    stats["coverage_body"] = float(ok[:, :23].mean())
    stats["coverage_hands"] = float(ok[:, 91:].mean())
    stats["delays_s"] = dict(zip(norm.keys(), delays_body))
    stats["delays_sound_s"] = dict(zip(norm.keys(), delays_s))
    stats["camera_fps"] = cam_fps
    stats["autocalibration"] = ac
    h = rig_height(X)
    target = target_height_m(cfg, meta)
    stats["actor_height_raw_m"] = h
    if second is not None:
        X, X2, stats2_extra = _two_actor_heights(X, X2, cfg, meta, log)
        sw = stats2_extra.pop("_scale_world", None)
        if sw:                       # caméras et volume à la même échelle que les acteurs
            _, cams, vol = scale_world(np.zeros((1, 1, 3)), cams, vol, sw)
        stats.update(stats2_extra)
        target = None                # échelle déjà appliquée, acteur par acteur
        h = rig_height(X)
        X = np.concatenate([X, X2], axis=1)       # transformés ensemble (même scène)
    if h is not None and target is not None:
        s = target / h
        X, cams, vol = scale_world(X, cams, vol, s)
        stats["scale_applied"] = s
        h = rig_height(X)
        log(f"  taille de l'acteur : {h * 100:.0f} cm (indiquée), mise à l'échelle × {s:.3f}")
    elif h is not None and second is None:
        log(f"  taille de l'acteur mesurée : {h * 100:.0f} cm (aucune taille indiquée)")
        if not 1.35 <= h <= 2.15:
            log("  ATTENTION : taille peu plausible. Indiquez la taille de l'acteur en cm dans "
                "MOCAM Studio : le squelette sera mis à la bonne taille.")
    stats["actor_height_m"] = h
    stats["start_time_s"] = round(first / fps, 4)
    if cfg.get("face_front", True):
        ang = facing_angle(X[:, :nj], fps)
        if ang is not None:
            turn = (-90.0 - ang + 180.0) % 360.0 - 180.0
            if abs(turn) > 1.0:
                hips = (X[:, 11] + X[:, 12]) / 2      # acteur 1
                okh = np.isfinite(hips).all(1)
                pivot = hips[okh][0, :2] if okh.any() else np.zeros(2)
                X, cams, vol, mk_rot = rotate_world(X, cams, vol, cfg["markers"], turn, pivot)
                cfg = dict(cfg, markers=mk_rot)
                log(f"  acteur tourné de {turn:+.0f}° : il regarde vers l'avant de Blender (-Y)")
            stats["front_rotation_deg"] = round(turn, 1)
    stats["capture_fps"] = fps       # la capture garde sa cadence ; le FBX est rééchantillonné
    name = os.path.basename(os.path.normpath(take_dir))
    # points 3D bruts : données de travail (dans mocapcam/), d'où est tiré le FBX
    p2 = os.path.join(work, f"{name}{ACTOR2}.mocap.json")
    if second is not None:
        X, X2 = X[:, :nj], X[:, nj:]
        stats["actors"] = 2
        ok1 = np.isfinite(X[..., 0])                 # acteur 1 (ordre fixé par les tailles)
        stats["coverage_body"], stats["coverage_hands"] = float(ok1[:, :23].mean()), float(ok1[:, 91:].mean())
        st2 = dict(stats, actor=2, coverage_body=float(np.isfinite(X2[..., 0])[:, :23].mean()),
                   coverage_hands=float(np.isfinite(X2[..., 0])[:, 91:].mean()), actor_height_m=rig_height(X2),
                   reconstruction=second[1])
        export_motion(p2, X2, fps, cams, cfg, vol, st2)
        log(f"  {stats.get('actor2_name', '2e acteur')} : couverture corps {st2['coverage_body'] * 100:.0f} %"
            f" -> {name}{ACTOR2}.fbx")
    else:
        import glob                  # restes d'un traitement à deux acteurs
        for f in [p2] + glob.glob(os.path.join(glob.escape(take_dir), f"{glob.escape(name)}{ACTOR2}*.fbx")) \
                + glob.glob(os.path.join(glob.escape(work), f"{glob.escape(name)}{ACTOR2}_*.glb")):
            if os.path.exists(f):
                os.remove(f)
    out = export_motion(os.path.join(work, f"{name}.mocap.json"), X, fps, cams, cfg, vol, stats)
    old = os.path.join(take_dir, f"{name}.mocap.json")      # ancien emplacement
    if os.path.exists(old):
        os.remove(old)
    with open(os.path.join(work, "rapport.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2, default=_jsonable)
    result = out
    if cfg.get("fbx", True):
        result = export_skeleton_fbx(take_dir, out, take_export_fps(take_dir, cfg),
                                     blender=cfg.get("blender") or None, log=log) or out
    cid = default_character(studio_dir, cfg)
    if cid and result.endswith(".fbx"):
        try:
            animate_character(take_dir, studio_dir, cid, log=log, blender=cfg.get("blender") or None)
        except (RuntimeError, FileNotFoundError) as e:
            log(f"  personnage non animé : {e}")
    log(f"Terminé en {time.time() - t0:.0f} s -> {result}")
    log(f"  couverture corps {stats['coverage_body'] * 100:.0f} %, mains {stats['coverage_hands'] * 100:.0f} %")
    return result
