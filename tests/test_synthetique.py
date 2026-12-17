"""Test de bout en bout sur données de synthèse (nécessite le module bpy : pip install bpy).

  python tests/test_synthetique.py

Vérifie : synchro audio, calibration optique, détection des boules + PnP,
triangulation (bruit, inversions G/D, mains cachées, personne parasite),
lissage, export, puis application dans Blender sur 3 squelettes différents
(généré, A-pose, FBX Mixamo typique : échelle 0.01 + rotation 90°).
"""
import json
import math
import os
import sys
import tempfile

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "mocapcam"))

from mocapcam import intrinsics, markers as mk, sync, triangulate, pipeline  # noqa: E402
from mocapcam.skeleton import JOINT_NAMES, INDEX, HAND_IDX, BODY_IDX, SWAP_LR  # noqa: E402

RNG = np.random.default_rng(0)
FPS = 60
W, H = 1920, 1080
K = np.array([[1500.0, 0, 960], [0, 1500.0, 540], [0, 0, 1]])
DIST = np.zeros(5)
OUT = tempfile.mkdtemp(prefix="mocapcam_test_")
RESULTS = {}


def ok(name, cond, detail):
    RESULTS[name] = (bool(cond), detail)
    print(f"[{'OK' if cond else 'ÉCHEC'}] {name} : {detail}")


def look_at(C, target):
    C, target = np.asarray(C, float), np.asarray(target, float)
    z = target - C
    z /= np.linalg.norm(z)
    x = np.cross(z, [0, 0, 1.0])
    x /= np.linalg.norm(x)
    y = np.cross(z, x)
    R = np.stack([x, y, z])
    return R, -R @ C


CAMS_TRUE = [look_at([-1.0, -1.8, 1.4], [1.25, 1.25, 0.9]),
             look_at([3.4, -1.4, 1.2], [1.25, 1.25, 0.9])]
# objectifs réels, inconnus du logiciel quand il n'y a pas de damier
K_TRUE = [np.array([[1440.0, 0, 960], [0, 1440.0, 540], [0, 0, 1]]),
          np.array([[1580.0, 0, 960], [0, 1580.0, 540], [0, 0, 1]])]
DIST_TRUE = [np.array([0.0, 0, 0, 0, 0]), np.array([-0.06, 0, 0, 0, 0])]


# --------------------------------------------------------------------------- 1. synchro

def test_sync():
    sr = 16000
    n = sr * 12
    base = RNG.normal(0, 0.01, n).astype(np.float32)
    clap = np.zeros(n, np.float32)
    t0 = int(3.2 * sr)
    clap[t0:t0 + 400] = RNG.normal(0, 0.8, 400) * np.exp(-np.arange(400) / 80)
    a = base + clap
    true_d = 0.437
    shift = int(true_d * sr)
    b = np.concatenate([RNG.normal(0, 0.01, shift).astype(np.float32), a])[:n] * 0.6
    d, conf = sync.audio_delay(a, b, sr)
    ok("synchro audio", abs(d - true_d) < 0.003, f"trouvé {d * 1000:.1f} ms (vrai {true_d * 1000:.0f} ms), confiance {conf:.1f}")


def test_sync_pc():
    """Prise lancée par le Studio : bips audibles, puis bips inaudibles (volume du PC coupé) avec
    des bruits qui ressemblent à un bip, différents dans chaque téléphone."""
    sr, dur, true_d = 16000, 20.0, 0.21
    starts = {"a": 1000.0, "b": 1040.0}                # horloges : b part 40 ms après a
    chirps = [2240.0, 19700.0]
    room = np.zeros(int((dur + 2) * sr), np.float32)    # voix et chocs entendus par les deux
    for t in RNG.uniform(0.5, dur, 25):
        k, m = int(t * sr), int(0.12 * sr)
        room[k:k + m] += (RNG.normal(0, 0.3, m) * np.exp(-np.arange(m) / 500)).astype(np.float32)
    tpl = sync.chirp_signal(sr)
    read = pipeline.video.read_audio
    try:
        for audible in (True, False):
            src = room.copy()
            if audible:
                for c in chirps:
                    k = int((c - 1000.0) / 1000 * sr) + int(0.1 * sr) + sr
                    src[k:k + len(tpl)] += 0.5 * tpl
            n = int(dur * sr)
            a = src[sr:sr + n].copy()
            b = src[sr - int(true_d * sr):][:n].copy() * 0.5
            for x, t0 in ((a, 6.8), (b, 15.4)):         # faux bips, sans rapport entre eux
                x[int(t0 * sr):][:len(tpl)] += 0.6 * tpl
            snd = {"a": a + RNG.normal(0, 0.004, n).astype(np.float32),
                   "b": b + RNG.normal(0, 0.004, n).astype(np.float32)}
            pipeline.video.read_audio = lambda p: snd[p]
            meta = dict(chirps_at_pc=chirps, cameras={k: dict(started_at_pc=v) for k, v in starts.items()})
            d = pipeline.compute_delays({"a": "a", "b": "b"}, None, meta, log=lambda *x: None)
            ok(f"synchro PC, bips {'audibles' if audible else 'inaudibles + faux bips'}",
               abs(d[1] - d[0] - true_d) < 0.005, f"trouvé {(d[1] - d[0]) * 1000:.1f} ms (vrai {true_d * 1000:.0f} ms)")
    finally:
        pipeline.video.read_audio = read


# --------------------------------------------------------------------------- 2. intrinsèques

def test_intrinsics():
    board = cv2.imread(intrinsics.make_checkerboard(os.path.join(OUT, "damier.png")), 0)
    bh, bw = board.shape
    vid = os.path.join(OUT, "damier.mp4")
    vw = cv2.VideoWriter(vid, cv2.VideoWriter_fourcc(*"mp4v"), 30, (W, H))
    sw = 0.6  # écran de 60 cm
    corners_board = np.array([[0, 0], [bw, 0], [bw, bh], [0, bh]], np.float32)
    obj = np.array([[0, 0, 0], [sw, 0, 0], [sw, sw * bh / bw, 0], [0, sw * bh / bw, 0]])
    obj -= obj.mean(0)
    for i in range(60):
        rv = RNG.normal(0, 0.35, 3)
        tv = np.array([RNG.uniform(-0.25, 0.25), RNG.uniform(-0.15, 0.15), RNG.uniform(0.75, 1.2)])
        pts, _ = cv2.projectPoints(obj, rv, tv, K, DIST)
        Hm = cv2.getPerspectiveTransform(corners_board, pts.reshape(-1, 2).astype(np.float32))
        img = cv2.warpPerspective(board, Hm, (W, H), borderValue=110)
        vw.write(cv2.cvtColor(img, cv2.COLOR_GRAY2BGR))
    vw.release()
    data = intrinsics.calibrate_from_video(vid, log=lambda *a: None)
    fx = data["K"][0][0]
    ok("calibration optique (damier)", abs(fx - 1500) < 15 and data["rms"] < 1.0,
       f"focale {fx:.1f} px (vraie 1500), RMS {data['rms']:.2f} px, {data['views']} vues")


# --------------------------------------------------------------------------- 3. boules au sol

def color_bgr(name):
    h = mk.COLOR_PRESETS[name][0]
    hsv = np.uint8([[[h, 210, 210]]])
    return tuple(int(v) for v in cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)[0, 0])


def render_floor(R, t, markers, Kc=K, Dc=DIST):
    yy, xx = np.mgrid[0:H, 0:W]
    img = np.zeros((H, W, 3), np.uint8)
    img[:] = (70, 95, 120)
    img = (img + RNG.normal(0, 8, img.shape) + (yy[..., None] / H) * 30).clip(0, 255).astype(np.uint8)
    # parasites : grand meuble rouge, petite tache jaune hors zone
    cv2.rectangle(img, (1500, 100), (1800, 400), color_bgr("rouge"), -1)
    cv2.circle(img, (200, 150), 9, color_bgr("jaune"), -1)
    rvec, _ = cv2.Rodrigues(R)
    for m in markers:
        p, _ = cv2.projectPoints(np.array([m["position"]], float), rvec, t, Kc, Dc)
        depth = (R @ m["position"] + t)[2]
        r = max(3, int(round(Kc[0, 0] * 0.02 / depth)))
        cv2.circle(img, tuple(int(round(v)) for v in p.ravel()), r, color_bgr(m["color"]), -1, cv2.LINE_AA)
    return img


def test_markers():
    cfg = dict(pipeline.DEFAULT_STUDIO)
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in cfg["markers"]]
    msg = []
    worst = 0
    for ci, (R, t) in enumerate(CAMS_TRUE):
        img = render_floor(R, t, mlist, K_TRUE[ci], DIST_TRUE[ci])
        pose = mk.solve_camera_pose(img, mlist)          # sans calibration optique
        vol = mk.volume_box(mlist)
        cv2.imwrite(os.path.join(OUT, f"calibration_cam{ci}.jpg"),
                    mk.draw_debug(img, mlist, pose["K"], pose["dist"], pose, vol))
        dC = np.linalg.norm(np.array(pose["center"]) + R.T @ t)
        df = pose["K"][0, 0] / K_TRUE[ci][0, 0] - 1
        worst = max(worst, dC)
        msg.append(f"cam{ci}: écart {dC * 100:.1f} cm, focale {pose['K'][0, 0]:.0f} px "
                   f"(vraie {K_TRUE[ci][0, 0]:.0f}, {df * 100:+.1f} %)")
    ok("boules seules (sans damier) : première estimation", worst < 0.4, "; ".join(msg))


def _rigid2d(src, dst):
    """Transformation rigide du plan (sans miroir) qui amène src sur dst."""
    a, b = src - src.mean(0), dst - dst.mean(0)
    U, _, Vt = np.linalg.svd(a.T @ b)
    d = np.sign(np.linalg.det(Vt.T @ U.T))
    Rm = Vt.T @ np.diag([1, d]) @ U.T
    return Rm, dst.mean(0) - Rm @ src.mean(0), d > 0


CAMS_LAYOUT = [look_at([-1.6, -2.4, 1.6], [1.25, 1.25, 0.2]),
               look_at([4.3, -1.9, 1.5], [1.25, 1.25, 0.2])]


def test_layout_errors():
    """Boules mal placées comme chez un vrai utilisateur : posées à ±4 cm près, deux boules
    échangées ou tout en miroir, et une caméra qui ne voit que 4 boules (dont 3 alignées).
    Le logiciel doit retrouver la bonne disposition et la bonne position des caméras."""
    cfg = dict(pipeline.DEFAULT_STUDIO)
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in cfg["markers"]]
    rng = np.random.default_rng(3)
    idx = {m["name"]: i for i, m in enumerate(mlist)}
    mirror_in_place = [dict(m, position=[2.5 - m["position"][0]] + list(m["position"][1:])) for m in mlist]
    cases = {
        "telle que décrite": mlist,
        "miroir": mirror_in_place,
        "A<->D": mk.swapped(mlist, idx["A"], idx["D"]),
        "B<->C": mk.swapped(mlist, idx["B"], idx["C"]),
    }
    msg, good = [], True
    for label, phys in cases.items():
        phys = [dict(m, position=[m["position"][0] + rng.uniform(-0.04, 0.04),
                                  m["position"][1] + rng.uniform(-0.04, 0.04), 0.01]) for m in phys]
        views = []
        for ci, (R, t) in enumerate(CAMS_LAYOUT):
            # caméra 1 : la boule posée au coin (2,5 ; 0) est cachée par un meuble
            shown = [m for m in phys if not (ci == 1 and np.hypot(m["position"][0] - 2.5, m["position"][1]) < 0.2)]
            img = render_floor(R, t, shown, K_TRUE[ci], DIST_TRUE[ci])
            views.append(dict(name=f"cam{ci}", bg=img, K=None, dist=None, lens="wide",
                              cands=mk.find_candidates(img, mlist)))
        ml, poses, lab = pipeline.choose_layout(views, mlist, log=lambda m: None)
        # repère choisi par le logiciel <-> repère réel : doit être une transformation rigide
        src = np.array([m["position"][:2] for m in phys])
        dst = np.array([{x["name"]: x for x in ml}[m["name"]]["position"][:2] for m in phys])
        Rm, tm, proper = _rigid2d(src, dst)
        fit = np.abs(src @ Rm.T + tm - dst).max()
        errs = []
        for p, (R, t) in zip(poses, CAMS_LAYOUT):
            if p is None:
                errs.append(np.inf)
                continue
            C = -R.T @ t
            C2 = np.array([*(Rm @ C[:2] + tm), C[2]])
            errs.append(np.linalg.norm(np.array(p["center"]) - C2))
        # première estimation seulement (focale nominale, boules imprécises) : le corps
        # de l'acteur l'affine ensuite
        found = proper and fit < 0.15 and max(errs) < 0.8
        good &= found
        msg.append(f"{label} -> {lab} (caméras à {', '.join(f'{e * 100:.0f}' for e in errs)} cm)")
    ok("boules mal placées (échange, miroir, ±4 cm, 3 alignées + 1)", good, " ; ".join(msg))


# --------------------------------------------------------------------------- 4. mouvement de référence (Blender)

def reset_blender():
    import bpy
    bpy.ops.wm.read_factory_settings(use_empty=True)
    return bpy


def make_ground_truth(T=300, fps=60):
    bpy = reset_blender()
    import blender_script as mb
    from mathutils import Euler
    empty = {n: np.full((10, 3), np.nan) for n in JOINT_NAMES}
    arm = mb.create_mixamo_armature(bpy.context, empty, name="GT")
    arm.location = (1.25, 1.4, 0.0)
    P = mb.PREFIX
    anim = {
        "Hips": lambda s: Euler((0.1 * math.sin(s), 0.35 * math.sin(0.5 * s), 0)),
        "Spine1": lambda s: Euler((0.15 * math.sin(s), 0, 0.1 * math.cos(s))),
        "Neck": lambda s: Euler((0, 0.3 * math.sin(0.7 * s), 0)),
        "Head": lambda s: Euler((0.2 * math.sin(1.3 * s), 0.3 * math.sin(0.9 * s), 0)),
        "LeftArm": lambda s: Euler((0.5 * math.sin(s), 0.3, -0.9 + 0.6 * math.sin(0.8 * s))),
        "LeftForeArm": lambda s: Euler((0, 0.6 * math.sin(s), 0.9 + 0.7 * math.sin(1.2 * s))),
        "LeftHand": lambda s: Euler((0.4 * math.sin(2 * s), 0, 0.3 * math.cos(s))),
        "RightArm": lambda s: Euler((-0.4 * math.sin(s), -0.2, 1.0 + 0.5 * math.sin(0.7 * s))),
        "RightForeArm": lambda s: Euler((0, -0.5 * math.sin(s), -1.0 - 0.6 * math.sin(s))),
        "RightHand": lambda s: Euler((0.5 * math.sin(1.5 * s), 0.3 * math.sin(s), 0)),
        "LeftUpLeg": lambda s: Euler((0.5 * math.sin(s), 0, 0.1)),
        "LeftLeg": lambda s: Euler((0.6 * (1 - math.cos(s)), 0, 0)),
        "RightUpLeg": lambda s: Euler((-0.5 * math.sin(s), 0, -0.1)),
        "RightLeg": lambda s: Euler((0.6 * (1 + math.cos(s)), 0, 0)),
        "LeftFoot": lambda s: Euler((0.3 * math.sin(s), 0, 0)),
    }
    for side, sg in (("Left", 1), ("Right", -1)):
        for f in ("Index", "Middle", "Ring", "Pinky"):
            for k in (1, 2, 3):
                anim[f"{side}Hand{f}{k}"] = (lambda s, k=k, sg=sg, f=f:
                                            Euler((0, 0, -sg * 0.7 * (1 + math.sin(1.5 * s + k + len(f))) / 2 * (1.2 if k == 1 else 1.0))))
        for k in (1, 2, 3):
            anim[f"{side}HandThumb{k}"] = lambda s, sg=sg: Euler((0.4 * math.sin(s), 0, -sg * 0.3 * (1 + math.sin(s))))
    X = np.full((T, 133, 3), np.nan)
    for f in range(T):
        s = 2 * math.pi * (f * 60.0 / fps) / 150.0
        for bn, fn in anim.items():
            pb = arm.pose.bones[P + bn]
            pb.rotation_mode = "QUATERNION"
            pb.rotation_quaternion = fn(s).to_quaternion()
        arm.pose.bones[P + "Hips"].location = (0.15 * math.sin(0.5 * s), 0.0, 0.05 * math.sin(2 * s))
        bpy.context.view_layer.update()
        J = mb.virtual_joints(arm, P, posed=True)
        for n, v in J.items():
            if n in INDEX:
                X[f, INDEX[n]] = v
    return X


# --------------------------------------------------------------------------- 5. caméras virtuelles + triangulation

def project(X, R, t, Kc=K, Dc=DIST):
    shp = X.shape
    pr, _ = cv2.projectPoints(X.reshape(-1, 3).astype(np.float64), cv2.Rodrigues(R)[0], t, Kc, Dc)
    return pr.reshape(*shp[:-1], 2)


def synth_2d(X_gt):
    T = X_gt.shape[0]
    poses = []
    truth_valid = np.isfinite(X_gt[..., 0])
    for ci, (R, t) in enumerate(CAMS_TRUE):
        kp = np.full((T, 2, 133, 2), np.nan, np.float32)
        sc = np.zeros((T, 2, 133), np.float32)
        uv = project(np.nan_to_num(X_gt), R, t, K_TRUE[ci], DIST_TRUE[ci])
        noise = RNG.normal(0, 1.5, uv.shape)
        noise[:, HAND_IDX] = RNG.normal(0, 2.0, (T, len(HAND_IDX), 2))
        uv = uv + noise
        s = np.where(truth_valid, RNG.uniform(0.6, 0.95, (T, 133)), 0.0)
        # main droite cachée pour la caméra 0 entre 100 et 130 (occlusion)
        if ci == 0:
            s[100:130, 112:133] = 0.05
        # erreurs du détecteur : quelques points aberrants
        bad = RNG.random((T, 133)) < 0.01
        uv[bad] += RNG.normal(0, 80, (bad.sum(), 2))
        # inversion gauche/droite sur la caméra 1, une image sur 7
        if ci == 1:
            for f in range(0, T, 7):
                uv[f] = uv[f][SWAP_LR]
                s[f] = s[f][SWAP_LR]
        # personne parasite (spectateur) en première position une image sur 3
        for f in range(T):
            slot = 0
            if f % 3 == 0:
                kp[f, 0] = uv[f] + np.array([700.0, -50.0]) * (1 if ci == 0 else -1)
                sc[f, 0] = s[f] * 0.9
                slot = 1
            kp[f, slot] = uv[f]
            sc[f, slot] = s[f]
        poses.append(dict(kp=kp, sc=sc, width=W, height=H))
    return poses


def test_reconstruction(X_gt):
    cfg = pipeline.DEFAULT_STUDIO
    poses = synth_2d(X_gt)
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in cfg["markers"]]
    vol = mk.volume_box(mlist, 0.5, 2.3)
    # comme le logiciel réel, sans damier : boules -> première estimation
    cams = []
    for ci, (R, t) in enumerate(CAMS_TRUE):
        img = render_floor(R, t, mlist, K_TRUE[ci], DIST_TRUE[ci])
        pz = mk.solve_camera_pose(img, mlist)
        cams.append(dict(name=f"cam{ci}", K=pz["K"], dist=np.zeros(5), R=pz["R"], t=pz["t"],
                         center=pz["center"], marker_obs=pz["marker_obs"], width=W, height=H))
    # décalage de synchro : la caméra 1 a démarré 2 images plus tôt
    shift = 2
    poses[1]["kp"] = np.concatenate([np.full_like(poses[1]["kp"][:shift], np.nan), poses[1]["kp"]])
    poses[1]["sc"] = np.concatenate([np.zeros_like(poses[1]["sc"][:shift]), poses[1]["sc"]])
    delays = [0.0, shift / FPS]
    from mocapcam import autocalib
    X0, _ = triangulate.reconstruct(cams, poses, delays, FPS, vol, cfg["reconstruction"], log=lambda *a: None)
    cams, ac = autocalib.refine(cams, poses, delays, FPS, vol, cfg["reconstruction"], log=print)
    msg = []
    worst_f, worst_c = 0, 0
    for ci, (R, t) in enumerate(CAMS_TRUE):
        df = cams[ci]["K"][0, 0] / K_TRUE[ci][0, 0] - 1
        dC = np.linalg.norm(np.array(cams[ci]["center"]) + R.T @ t)
        worst_f, worst_c = max(worst_f, abs(df)), max(worst_c, dC)
        msg.append(f"cam{ci}: focale {cams[ci]['K'][0, 0]:.0f} px (vraie {K_TRUE[ci][0, 0]:.0f}, {df * 100:+.2f} %), "
                   f"k1 {cams[ci]['dist'][0]:+.3f} (vrai {DIST_TRUE[ci][0]:+.3f}), position à {dC * 100:.1f} cm")
    ok("auto-calibration boules + corps (sans damier)", worst_f < 0.01 and worst_c < 0.03,
       "; ".join(msg) + f" ; reprojection {ac['reproj_before_px']:.1f} -> {ac['reproj_after_px']:.1f} px")
    X, stats = triangulate.reconstruct(cams, poses, delays, FPS, vol, cfg["reconstruction"], log=lambda *a: None)
    Xs = triangulate.postprocess(X, FPS, cfg["filtering"])
    valid = np.isfinite(X_gt[..., 0])
    def err(idx, A):
        e = np.linalg.norm(A[:, idx] - X_gt[:, idx], axis=-1)
        m = valid[:, idx] & np.isfinite(e)
        return np.median(e[m]) * 1000, np.percentile(e[m], 95) * 1000, m.sum() / valid[:, idx].sum()
    body_idx = [i for i in BODY_IDX]
    eb_raw = err(body_idx, X)
    eb0 = err(body_idx, triangulate.postprocess(X0, FPS, cfg["filtering"]))
    print(f"    (pour comparaison, avec les boules seules : corps {eb0[0]:.1f} mm)")
    eb = err(body_idx, Xs)
    eh = err(HAND_IDX, Xs)
    ok("triangulation corps", eb[0] < 10 and eb[2] > 0.97,
       f"erreur médiane {eb[0]:.1f} mm (brut {eb_raw[0]:.1f}), 95 % < {eb[1]:.1f} mm, couverture {eb[2] * 100:.0f} %")
    ok("triangulation mains", eh[0] < 10 and eh[2] > 0.9,
       f"erreur médiane {eh[0]:.1f} mm, 95 % < {eh[1]:.1f} mm, couverture {eh[2] * 100:.0f} %")
    # affinage global (os constants, fluidité, pieds posés) à partir du même départ
    from mocapcam import motion_opt
    _, _, ch = triangulate.reconstruct(cams, poses, delays, FPS, vol, cfg["reconstruction"],
                                       log=lambda *a: None, return_choices=True)
    Xr, ost = motion_opt.optimize(Xs, cams, poses, ch, FPS, dict(cfg["reconstruction"], **cfg["refine"]),
                                  log=lambda *a: None)
    eo, eho = err(body_idx, Xr), err(HAND_IDX, Xr)
    def jit(A, idx):
        a = A[2:, idx] - 2 * A[1:-1, idx] + A[:-2, idx]
        return np.nanmedian(np.linalg.norm(a, axis=-1)) * 1000
    lens = np.linalg.norm(Xr[:, INDEX["l_hip"]] - Xr[:, INDEX["l_knee"]], axis=1)
    cv = np.nanstd(lens) / np.nanmean(lens)
    # genoux en charnière : jamais pliés vers l'arrière
    legs = [[INDEX[f"{s}_{n}"] for n in ("hip", "knee", "ankle", "big_toe", "small_toe", "heel")] for s in ("l", "r")]
    kb = int((motion_opt._knee_res(np.nan_to_num(Xr), legs, 0.0, 10.0)[..., 0] < -0.002).sum())
    ok("affinage global du mouvement", eo[0] < eb[0] * 1.15 and eo[2] > 0.99 and eho[0] < eh[0] * 1.15
       and cv < 0.01 and jit(Xr, body_idx) < jit(Xs, body_idx) and kb == 0,
       f"corps {eb[0]:.1f} -> {eo[0]:.1f} mm, mains {eh[0]:.1f} -> {eho[0]:.1f} mm (couverture {eho[2] * 100:.0f} %), "
       f"accélération résiduelle {jit(Xs, body_idx):.2f} -> {jit(Xr, body_idx):.2f} mm/image², cuisse constante à "
       f"{cv * 100:.2f} %, genoux pliés vers l'arrière : {kb} images")
    ok("inversions G/D + personne parasite", stats["lr_swaps_fixed"] >= (X_gt.shape[0] // 7) - 2,
       f"{stats['lr_swaps_fixed']} inversions corrigées, {stats['frames_ok']}/{stats['frames']} images")
    cams_full = [dict(c, name=n) for n, c in zip(["iphone", "poco"], cams)]
    cfg2 = json.loads(json.dumps(cfg))
    for m in cfg2["markers"]:
        m["position_3d"] = [m["position"][0], m["position"][1], 0.01]
    path = pipeline.export_motion(os.path.join(OUT, "test.mocap.json"), Xs, FPS, cams_full, cfg2, vol, stats)
    return path


# --------------------------------------------------------------------------- 6b. synchro par le mouvement

def test_sync_motion(X_gt):
    """Le son d'un téléphone est décalé de son image (90 ms ici, comme mesuré sur un vrai
    Poco) : le bip donne donc un décalage faux. La synchro par le mouvement doit le corriger."""
    from mocapcam import syncbody
    T = X_gt.shape[0]
    true_d = 0.090
    t = np.arange(T)
    poses = []
    for ci, (R, tc) in enumerate(CAMS_TRUE):
        # image j de la caméra 1 = instant j/FPS - true_d de la référence
        src = t - (true_d * FPS if ci == 1 else 0.0)
        Xs = np.full_like(X_gt, np.nan)
        for j in range(X_gt.shape[1]):
            valid = np.isfinite(X_gt[:, j, 0])
            if valid.sum() > 2:
                for k in range(3):
                    Xs[:, j, k] = np.interp(src, t[valid], X_gt[valid, j, k], left=np.nan, right=np.nan)
        uv = project(np.nan_to_num(Xs), R, tc, K_TRUE[ci], DIST_TRUE[ci]) + RNG.normal(0, 1.5, (T, 133, 2))
        sc = np.where(np.isfinite(Xs[..., 0]), 0.8, 0.0)
        uv[~np.isfinite(Xs[..., 0])] = np.nan
        poses.append(dict(kp=uv[:, None].astype(np.float32), sc=sc[:, None].astype(np.float32), width=W, height=H))
    cams = [dict(K=K_TRUE[i], dist=DIST_TRUE[i], R=R, t=tc) for i, (R, tc) in enumerate(CAMS_TRUE)]
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in pipeline.DEFAULT_STUDIO["markers"]]
    vol = mk.volume_box(mlist, 0.5, 2.3)
    logs = []
    d = syncbody.refine(cams, poses, ["cam0", "cam1"], [FPS, FPS], FPS, [0.0, 0.0], T, vol,
                        pipeline.DEFAULT_STUDIO["reconstruction"], log=logs.append)
    err = abs(d[1] - true_d) * 1000
    ok("synchro par le mouvement (son décalé de l'image)", err < 4,
       f"décalage trouvé {d[1] * 1000:.1f} ms (vrai {true_d * 1000:.0f} ms, bip : 0 ms) ; " + (logs[-1].strip() if logs else ""))



# --------------------------------------------------------------------------- 6c. gauche/droite, toutes vues

def test_lr_robust(X_gt):
    """Le détecteur 2D inverse gauche et droite : sur la caméra de référence (acteur de profil
    pour elle), sur les deux caméras à la fois (acteur de dos), ou pour les jambes seules.
    Le squelette 3D ne doit jamais sortir avec gauche et droite échangés (bassin tourné de
    180°, genoux à l'envers)."""
    from mocapcam.skeleton import SWAP_LOWER
    T = X_gt.shape[0]
    rng = np.random.default_rng(11)
    cams = [dict(K=K_TRUE[i], dist=DIST_TRUE[i], R=R, t=t) for i, (R, t) in enumerate(CAMS_TRUE)]
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in pipeline.DEFAULT_STUDIO["markers"]]
    vol = mk.volume_box(mlist, 0.5, 2.3)
    q = T // 10
    scenarios = {
        "caméra de référence": [(q, 3 * q, [0], SWAP_LR)],
        "deux caméras": [(4 * q, 6 * q, [0, 1], SWAP_LR)],
        "jambes seules": [(q, 3 * q, [1], SWAP_LOWER), (6 * q, 8 * q, [0], SWAP_LOWER)],
        "toute la prise de dos": [(0, T, [0, 1], SWAP_LR)],
    }
    msg, good = [], True
    for label, scn in scenarios.items():
        poses = []
        for ci, (R, t) in enumerate(CAMS_TRUE):
            uv = project(np.nan_to_num(X_gt), R, t, K_TRUE[ci], DIST_TRUE[ci]) + rng.normal(0, 1.5, (T, 133, 2))
            s = np.where(np.isfinite(X_gt[..., 0]), rng.uniform(0.6, 0.95, (T, 133)), 0.0)
            for a, b, cs, perm in scn:
                if ci in cs:
                    uv[a:b], s[a:b] = uv[a:b][:, perm], s[a:b][:, perm]
            poses.append(dict(kp=uv[:, None].astype(np.float32), sc=s[:, None].astype(np.float32), width=W, height=H))
        X, _ = triangulate.reconstruct(cams, poses, [0.0, 0.0], FPS, vol, pipeline.DEFAULT_STUDIO["reconstruction"],
                                       log=lambda *a: None)
        bad = 0
        for a, b in (("l_wrist", "r_wrist"), ("l_ankle", "r_ankle"), ("l_hip", "r_hip")):
            ia, ib = INDEX[a], INDEX[b]
            d_ok = np.linalg.norm(X[:, ia] - X_gt[:, ia], axis=1)
            d_sw = np.linalg.norm(X[:, ia] - X_gt[:, ib], axis=1)
            bad = max(bad, int((d_sw < d_ok).sum()))
        cover = np.isfinite(X[:, BODY_IDX, 0]).mean()
        good &= bad == 0 and cover > 0.95
        msg.append(f"{label} : {bad} image(s) inversée(s), couverture {cover * 100:.0f} %")
    ok("gauche/droite inversés par le détecteur (référence, 2 caméras, jambes)", good, " ; ".join(msg))


# --------------------------------------------------------------------------- 8b. torsion des os

def test_bone_twist():
    """Rotation complète des os (torsion autour de l'os comprise), absente des autres tests qui
    ne regardent que les directions. (a) bras tendus droit devant : le plan du coude n'existe
    pas, la torsion du haut du bras doit rester stable ; (b) coude plié : elle doit suivre le
    plan du coude ; (c) pied : rotation complète."""
    bpy = reset_blender()
    import importlib
    import blender_script as mb
    importlib.reload(mb)
    from mathutils import Euler
    P = mb.PREFIX
    rng = np.random.default_rng(5)

    def run(anim, T, bones):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        gt = mb.create_mixamo_armature(bpy.context, {n: np.full((10, 3), np.nan) for n in JOINT_NAMES}, name="GT")
        X = np.full((T, 133, 3), np.nan)
        Rg = {b: [] for b in bones}
        for f in range(T):
            for bn, e in anim(2 * math.pi * f / 150.0).items():
                pb = gt.pose.bones[P + bn]
                pb.rotation_mode = "QUATERNION"
                pb.rotation_quaternion = e.to_quaternion()
            bpy.context.view_layer.update()
            for n, v in mb.virtual_joints(gt, P, posed=True).items():
                if n in INDEX:
                    X[f, INDEX[n]] = v
            for b in bones:
                Rg[b].append(np.array((gt.matrix_world @ gt.pose.bones[P + b].matrix).to_3x3().normalized()))
        Xn = X + rng.normal(0, 0.004, X.shape)               # bruit après reconstruction
        Jm = {n: Xn[:, i] for i, n in enumerate(JOINT_NAMES)}
        tgt = mb.create_mixamo_armature(bpy.context, Jm, name="TGT")
        mb.apply_motion(tgt, Jm, 60.0)
        Rt = {b: [] for b in bones}
        for f in range(T):
            bpy.context.scene.frame_set(1 + f)
            for b in bones:
                Rt[b].append(np.array((tgt.matrix_world @ tgt.pose.bones[P + b].matrix).to_3x3().normalized()))
        return X, {b: np.array(v) for b, v in Rg.items()}, {b: np.array(v) for b, v in Rt.items()}

    # (a) bras tendus devant, presque immobiles
    def zombie(s):
        return {f"{side}Arm": Euler((0.1 * math.sin(s), 0, sg * (-1.5708 + 0.08 * math.sin(1.7 * s))))
                for side, sg in (("Left", 1), ("Right", -1))}
    _, _, Rt = run(zombie, 200, ["LeftArm", "RightArm"])
    jump, amp = 0.0, 0.0
    for b in ("LeftArm", "RightArm"):
        x, y = Rt[b][:, :, 0], Rt[b][:, :, 1]
        ang = np.degrees([math.atan2(np.dot(np.cross(x[i - 1], x[i]), y[i]), np.dot(x[i - 1], x[i]))
                          for i in range(1, len(x))])
        tw = np.cumsum(ang)
        jump, amp = max(jump, np.abs(ang).max()), max(amp, tw.max() - tw.min())

    # (b) coude qui plie vers l'avant (0 à 70°) + (c) pied qui tourne avec le bassin
    def bend(s):
        a = {"Hips": Euler((0, 0, 0.6 * math.sin(0.3 * s)))}
        for side, sg in (("Left", 1), ("Right", -1)):
            a[f"{side}Arm"] = Euler((0.9 * math.sin(s), 0.5 * math.sin(0.6 * s), sg * (-0.3 + 0.9 * math.sin(0.8 * s + 1))))
            a[f"{side}ForeArm"] = Euler((0, 0.6 * math.sin(1.3 * s), -sg * 1.2 * max(0.0, math.sin(0.45 * s + sg))))
            a[f"{side}Foot"] = Euler((0.2 * math.sin(s), 0, 0))
        return a
    X, Rg, Rt = run(bend, 300, ["LeftArm", "RightArm", "LeftFoot", "RightFoot"])

    def err(b):
        Rr = np.einsum("tij,tkj->tik", Rt[b], Rg[b])
        return np.degrees(np.arccos(np.clip((np.trace(Rr, axis1=1, axis2=2) - 1) / 2, -1, 1)))
    e_arm = []
    for s, b in (("l", "LeftArm"), ("r", "RightArm")):
        u = X[:, INDEX[f"{s}_elbow"]] - X[:, INDEX[f"{s}_shoulder"]]
        v = X[:, INDEX[f"{s}_wrist"]] - X[:, INDEX[f"{s}_elbow"]]
        bd = np.degrees(np.arccos(np.clip(np.sum(u * v, 1) / np.linalg.norm(u, axis=1) / np.linalg.norm(v, axis=1), -1, 1)))
        e_arm.append(err(b)[bd > 40])
    e_arm = np.concatenate(e_arm)
    e_foot = np.concatenate([err("LeftFoot"), err("RightFoot")])
    ok("torsion des os (bras tendus devant, coude plié, pied)",
       jump < 5 and amp < 40 and np.median(e_arm) < 4 and np.median(e_foot) < 4,
       f"bras tendus devant : torsion du bras {amp:.0f}° d'amplitude, saut max {jump:.1f}°/image ; "
       f"coude plié > 40° : erreur du bras {np.median(e_arm):.1f}° (95 % < {np.percentile(e_arm, 95):.0f}°) ; "
       f"pied : {np.median(e_foot):.1f}° (95 % < {np.percentile(e_foot, 95):.0f}°)")


# --------------------------------------------------------------------------- 7. export FBX

def test_fbx(path):
    """Capture -> FBX (squelette Mixamo animé) -> réimport : mêmes positions, mêmes noms d'os."""
    import bpy
    import blender_script as mb
    dst = os.path.join(OUT, "test_mixamo.fbx")
    rep = mb.capture_to_fbx(path, dst)
    arm = bpy.data.objects["Armature"]
    sc = bpy.context.scene
    frames = [sc.frame_start, (sc.frame_start + sc.frame_end) // 2, sc.frame_end]

    def heads(obj, frs):
        out = []
        for f in frs:
            bpy.context.scene.frame_set(f)
            bpy.context.view_layer.update()
            out.append({b.name: np.array(obj.matrix_world @ b.head) for b in obj.pose.bones})
        return out
    ref = heads(arm, frames)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=dst)
    a2 = [o for o in bpy.data.objects if o.type == "ARMATURE"][0]
    act = a2.animation_data.action
    off = int(round(act.frame_range[0])) - frames[0]   # Blender place le temps 0 à l'image 1
    got = heads(a2, [f + off for f in frames])
    err = max(np.linalg.norm(g[n] - r[n]) for g, r in zip(got, ref) for n in r)
    names = {b.name for b in a2.data.bones}
    n_frames = int(round(act.frame_range[1] - act.frame_range[0])) + 1
    # pose de repos du fichier = T-pose (bras à l'horizontale, jambes verticales)
    M = a2.matrix_world.to_3x3()
    tpose = {"LeftArm": (1, 0, 0), "LeftForeArm": (1, 0, 0), "RightArm": (-1, 0, 0), "RightForeArm": (-1, 0, 0),
             "LeftUpLeg": (0, 0, -1), "RightLeg": (0, 0, -1), "Spine": (0, 0, 1)}
    t_err = max(math.degrees(math.acos(min(1.0, float(np.dot(
        np.array((M @ (a2.data.bones["mixamorig:" + n].tail_local - a2.data.bones["mixamorig:" + n].head_local)).normalized()),
        np.array(v, float)))))) for n, v in tpose.items())
    ok("export FBX squelette Mixamo", err < 1e-3 and len(names) == 65 and t_err < 2
       and all(n.startswith("mixamorig:") for n in names) and n_frames == rep["frames"],
       f"{len(names)} os 'mixamorig:', pose de repos T-pose (écart {t_err:.1f}°), {n_frames} images à "
       f"{rep['fps']:g} i/s, animation « {act.name} », écart après réimport {err * 1000:.2f} mm, "
       f"{os.path.getsize(dst) / 1e6:.1f} Mo")


def test_default_character():
    """Personnage fourni (Y Bot) : déjà importé à la main -> marqué fourni et pris par défaut ;
    un personnage choisi dans Studio reste prioritaire ; un nom inconnu retombe sur Y Bot."""
    import shutil
    from mocapcam import pipeline
    st = os.path.join(OUT, "studio_fourni")
    src = os.path.join(OUT, "fournis")
    shutil.rmtree(st, ignore_errors=True)
    shutil.rmtree(src, ignore_errors=True)
    for cid, name in (("ybot", "YBot"), ("alpha", "Alpha")):
        os.makedirs(os.path.join(st, "personnages", cid))
        with open(os.path.join(st, "personnages", cid, "personnage.json"), "w", encoding="utf-8") as f:
            json.dump(dict(name=name, file=f"{name}.fbx", info={}), f)
    os.makedirs(src)
    open(os.path.join(src, "YBot.fbx"), "wb").close()
    open(os.path.join(src, "LISEZMOI.txt"), "w").close()
    done = pipeline.install_bundled_characters(st, blender=None, log=lambda *a: None, bundled_dir=src)
    yb = pipeline.get_character(st, "ybot")
    d0 = pipeline.default_character(st, {})
    d1 = pipeline.default_character(st, {"character": "alpha"})
    d2 = pipeline.default_character(st, {"character": "supprime"})
    again = pipeline.install_bundled_characters(st, blender=None, log=lambda *a: None, bundled_dir=src)
    ok("personnage fourni par défaut (Y Bot)",
       done == ["ybot"] and yb.get("builtin") and yb["name"] == "Y Bot" and d0 == "ybot" and d1 == "alpha"
       and d2 == "ybot" and again == [],
       f"installé {done}, nom « {yb['name']} », défaut {d0} / choisi {d1} / inconnu {d2}")


def test_transfer(path):
    """Retarget armature -> armature : FBX MOCAM importé -> personnage Mixamo en A-pose,
    échelle 0,01, tourné de 90°, plus petit (comme un perso téléchargé sur Mixamo)."""
    import bpy
    import mathutils
    import blender_script as mb
    src_fbx = os.path.join(OUT, "transfert_source.fbx")
    mb.capture_to_fbx(path, src_fbx)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=src_fbx)
    src = [o for o in bpy.data.objects if o.type == "ARMATURE"][0]
    sc = bpy.context.scene
    sc.frame_start, sc.frame_end = (int(round(v)) for v in src.animation_data.action.frame_range)
    sc.render.fps = FPS
    _, J = mb.load_motion(path)
    M = mathutils.Matrix.Rotation(math.radians(90), 4, "X") @ mathutils.Matrix.Scale(0.01, 4)
    dst = mb.create_mixamo_armature(bpy.context, {k: v * 0.8 for k, v in J.items()}, name="Perso",
                                    obj_matrix=M, pose="A")
    rep = mb.transfer_motion(bpy.context, src, dst)
    pairs = [("l_shoulder", "l_elbow"), ("l_elbow", "l_wrist"), ("r_elbow", "r_wrist"), ("l_hip", "l_knee"),
             ("r_knee", "r_ankle"), ("lh_5", "lh_6"), ("rh_9", "rh_10"), ("lh_0", "lh_9")]
    errs, hips = [], []
    for f in range(sc.frame_start, sc.frame_end + 1, 5):
        sc.frame_set(f)
        a = mb.virtual_joints(src, mb.find_prefix(src), posed=True)
        b = mb.virtual_joints(dst, mb.find_prefix(dst), posed=True)
        for p, q in pairs:
            u, v = a[q] - a[p], b[q] - b[p]
            errs.append(math.degrees(math.acos(np.clip(np.dot(u, v) / np.linalg.norm(u) / np.linalg.norm(v), -1, 1))))
        hips.append((a["l_hip"] + a["r_hip"], b["l_hip"] + b["r_hip"]))
    e = np.array(errs)
    H = np.array(hips) / 2
    ratio = np.linalg.norm(np.ptp(H[:, 1, :2], 0)) / max(np.linalg.norm(np.ptp(H[:, 0, :2], 0)), 1e-9)
    # la rotation de chaque os (torsion comprise) suit celle de la source image par image :
    # pas de saut de torsion ajouté par le retarget (doigts, avant-bras, jambes)
    steps = {n: ([], []) for n in ("LeftForeArm", "RightHand", "LeftHandIndex2", "RightHandRing2",
                                   "LeftHandThumb2", "LeftUpLeg", "RightFoot")}
    prev = None
    for f in range(sc.frame_start, sc.frame_end + 1):
        sc.frame_set(f)
        cur = {n: [(o.matrix_world @ o.pose.bones[mb.find_prefix(o) + n].matrix).to_quaternion()
                   for o in (src, dst)] for n in steps}
        if prev is not None:
            for n in steps:
                for i in range(2):
                    d = math.degrees(prev[n][i].rotation_difference(cur[n][i]).angle) % 360
                    steps[n][i].append(min(d, 360 - d))
        prev = cur
    tw = max(float(np.max(np.abs(np.array(a) - np.array(b)))) for a, b in steps.values())
    ok("retarget armature -> personnage Mixamo (A-pose, 0,01, 90°)",
       np.median(e) < 0.5 and np.percentile(e, 95) < 2 and abs(ratio / 0.8 - 1) < 0.05 and tw < 1.0,
       f"{rep['animated']} os, directions : médiane {np.median(e):.2f}° (95 % < {np.percentile(e, 95):.2f}°), "
       f"rotation image par image identique à la source à {tw:.2f}° près, déplacement × {ratio:.2f} (tailles × 0,80)")


def _rig_names(kind):
    """Noms d'os d'autres logiciels pour les 65 os Mixamo (pour tester la reconnaissance)."""
    F = ("Thumb", "Index", "Middle", "Ring", "Pinky")
    m = {}
    if kind == "unreal":
        m.update(Hips="pelvis", Spine="spine_01", Spine1="spine_02", Spine2="spine_03", Neck="neck_01",
                 Head="head", HeadTop_End="head_end")
        for S, s in (("Left", "l"), ("Right", "r")):
            m.update({f"{S}Shoulder": f"clavicle_{s}", f"{S}Arm": f"upperarm_{s}", f"{S}ForeArm": f"lowerarm_{s}",
                      f"{S}Hand": f"hand_{s}", f"{S}UpLeg": f"thigh_{s}", f"{S}Leg": f"calf_{s}",
                      f"{S}Foot": f"foot_{s}", f"{S}ToeBase": f"ball_{s}", f"{S}Toe_End": f"ball_end_{s}"})
            for f in F:
                for k in range(1, 5):
                    m[f"{S}Hand{f}{k}"] = f"{f.lower()}_{k:02d}_{s}"
    elif kind == "biped":
        m.update(Hips="Bip001 Pelvis", Spine="Bip001 Spine", Spine1="Bip001 Spine1", Spine2="Bip001 Spine2",
                 Neck="Bip001 Neck", Head="Bip001 Head", HeadTop_End="Bip001 HeadNub")
        for S, s in (("Left", "L"), ("Right", "R")):
            m.update({f"{S}Shoulder": f"Bip001 {s} Clavicle", f"{S}Arm": f"Bip001 {s} UpperArm",
                      f"{S}ForeArm": f"Bip001 {s} Forearm", f"{S}Hand": f"Bip001 {s} Hand",
                      f"{S}UpLeg": f"Bip001 {s} Thigh", f"{S}Leg": f"Bip001 {s} Calf", f"{S}Foot": f"Bip001 {s} Foot",
                      f"{S}ToeBase": f"Bip001 {s} Toe0", f"{S}Toe_End": f"Bip001 {s} Toe0Nub"})
            for i, f in enumerate(F):
                m.update({f"{S}Hand{f}1": f"Bip001 {s} Finger{i}", f"{S}Hand{f}2": f"Bip001 {s} Finger{i}1",
                          f"{S}Hand{f}3": f"Bip001 {s} Finger{i}2", f"{S}Hand{f}4": f"Bip001 {s} Finger{i}Nub"})
    elif kind == "cc":
        m.update(Hips="CC_Base_Hip", Spine="CC_Base_Waist", Spine1="CC_Base_Spine01", Spine2="CC_Base_Spine02",
                 Neck="CC_Base_NeckTwist01", Head="CC_Base_Head", HeadTop_End="CC_Base_HeadEnd")
        for S, s in (("Left", "L"), ("Right", "R")):
            m.update({f"{S}Shoulder": f"CC_Base_{s}_Clavicle", f"{S}Arm": f"CC_Base_{s}_Upperarm",
                      f"{S}ForeArm": f"CC_Base_{s}_Forearm", f"{S}Hand": f"CC_Base_{s}_Hand",
                      f"{S}UpLeg": f"CC_Base_{s}_Thigh", f"{S}Leg": f"CC_Base_{s}_Calf", f"{S}Foot": f"CC_Base_{s}_Foot",
                      f"{S}ToeBase": f"CC_Base_{s}_ToeBase", f"{S}Toe_End": f"CC_Base_{s}_ToeBaseEnd"})
            for f in F:
                for k in range(1, 5):
                    m[f"{S}Hand{f}{k}"] = f"CC_Base_{s}_{'Mid' if f == 'Middle' else f}{k}"
    return m


def test_rigs(path):
    """Personnages aux squelettes d'autres logiciels (Unreal, Biped 3ds Max, Character Creator) :
    os reconnus, retarget correct ; puis fichier personnage (maillage + squelette) -> FBX animé
    + aperçu GLB, comme MOCAM Studio le fait sans interface."""
    import bpy
    import mathutils
    import blender_script as mb
    src_fbx = os.path.join(OUT, "rigs_source.fbx")
    mb.capture_to_fbx(path, src_fbx)
    _, J = mb.load_motion(path)
    pairs = [("l_shoulder", "l_elbow"), ("l_elbow", "l_wrist"), ("r_elbow", "r_wrist"), ("l_hip", "l_knee"),
             ("r_knee", "r_ankle"), ("lh_5", "lh_6"), ("rh_9", "rh_10"), ("lh_0", "lh_9")]
    lines = []
    allok = True
    for kind in ("unreal", "biped", "cc"):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        src = mb.import_animation(bpy.context, src_fbx)
        sc = bpy.context.scene
        M = mathutils.Matrix.Rotation(math.radians(90), 4, "X") @ mathutils.Matrix.Scale(0.01, 4)
        dst = mb.create_mixamo_armature(bpy.context, {k: v * 0.9 for k, v in J.items()}, name="Perso",
                                        obj_matrix=M, pose="A")
        names = _rig_names(kind)
        for short, new in names.items():
            b = dst.data.bones.get("mixamorig:" + short)
            if b is not None:
                b.name = new
        bm = mb.bone_map(dst)
        want = {k: v for k, v in names.items() if not k.endswith(("_End", "4")) and k in bm or k in
                ("Hips", "Spine", "Spine1", "Spine2", "Neck", "Head", "LeftArm", "RightForeArm", "LeftHandIndex1",
                 "RightHandThumb2", "LeftUpLeg", "RightFoot", "LeftToeBase")}
        wrong = [k for k, v in want.items() if bm.get(k) != v]
        mb.transfer_motion(bpy.context, src, dst)
        errs = []
        for f in range(sc.frame_start, sc.frame_end + 1, 7):
            sc.frame_set(f)
            a = mb.virtual_joints(src, None, posed=True)
            b = mb.virtual_joints(dst, bm, posed=True)
            for p, q in pairs:
                u, v = a[q] - a[p], b[q] - b[p]
                errs.append(math.degrees(math.acos(np.clip(np.dot(u, v) / np.linalg.norm(u) / np.linalg.norm(v), -1, 1))))
        e95 = float(np.percentile(errs, 95))
        good = not wrong and e95 < 2.0 and mb.rig_kind(dst) != "Mixamo"
        allok &= good
        lines.append(f"{kind} ({mb.rig_kind(dst)}) : {len(bm)} os reconnus{', erreurs ' + str(wrong) if wrong else ''}, "
                     f"directions 95 % < {e95:.2f}°")
    # fichier personnage (squelette Unreal + maillage lié) -> FBX animé + GLB
    bpy.ops.wm.read_factory_settings(use_empty=True)
    arm = mb.create_mixamo_armature(bpy.context, J, name="Heros", pose="A")
    for short, new in _rig_names("unreal").items():
        b = arm.data.bones.get("mixamorig:" + short)
        if b is not None:
            b.name = new
    bpy.ops.mesh.primitive_cylinder_add(radius=0.15, depth=1.6, location=(0, 0, 0.9))
    body = bpy.context.active_object
    body.name = "Heros_corps"
    for bn in ("pelvis", "spine_02", "head", "upperarm_l", "thigh_r"):
        body.vertex_groups.new(name=bn)
    body.vertex_groups["pelvis"].add(list(range(len(body.data.vertices))), 1.0, "REPLACE")
    body.modifiers.new("Armature", "ARMATURE").object = arm
    body.parent = arm
    char = os.path.join(OUT, "heros.fbx")
    for o in bpy.context.view_layer.objects:
        o.select_set(True)
    bpy.ops.export_scene.fbx(filepath=char, use_selection=True, add_leaf_bones=False)
    info = mb.inspect_character(char, os.path.join(OUT, "heros_apercu.glb"))
    out = os.path.join(OUT, "heros_anime.fbx")
    glb = os.path.join(OUT, "heros_anime.glb")
    rep = mb.retarget_file(src_fbx, char, out, glb_path=glb)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=out)
    a2 = [o for o in bpy.data.objects if o.type == "ARMATURE"][0]
    meshes = [o for o in bpy.data.objects if o.type == "MESH"]
    n = int(round(a2.animation_data.action.frame_range[1] - a2.animation_data.action.frame_range[0])) + 1
    with open(path, encoding="utf-8") as f:
        nf = json.load(f)["frame_count"]
    file_ok = (info["kind"] == "Unreal" and info["meshes"] == 1 and len(meshes) == 1 and n == nf
               and os.path.getsize(glb) > 10000 and rep["animated"] > 40)
    ok("personnages d'autres logiciels (Unreal, Biped, Character Creator)", allok and file_ok,
       " | ".join(lines) + f" | fichier personnage : {info['kind']}, {info['meshes']} maillage, "
       f"FBX animé {n} images, aperçu GLB {os.path.getsize(glb) / 1e3:.0f} ko")


def test_imported_rigs(path):
    """Squelettes importés depuis d'autres logiciels, cas réels difficiles :
    - Unreal importé : pas d'os de bout (doigts, orteils), queues d'os orientées au hasard ;
    - Rigify : os DEF- rattachés à des os ORG immobiles (cuisses, bras), contrôleurs aux noms
      proches (f_index.01_master), os déformants hors de la chaîne (DEF-pelvis)."""
    import bpy
    import mathutils
    import blender_script as mb
    src_fbx = os.path.join(OUT, "rigs_source.fbx")
    if not os.path.exists(src_fbx):
        mb.capture_to_fbx(path, src_fbx)
    _, J = mb.load_motion(path)

    def nrm(v):
        return v / np.linalg.norm(v)

    def ang(a, b):
        return math.degrees(math.acos(np.clip(np.dot(nrm(a), nrm(b)), -1, 1)))

    def setup():
        bpy.ops.wm.read_factory_settings(use_empty=True)
        src = mb.import_animation(bpy.context, src_fbx)
        dst = mb.create_mixamo_armature(bpy.context, {k: v * 0.95 for k, v in J.items()}, name="Perso", pose="A")
        return src, dst

    def edit(dst, fn):
        bpy.context.view_layer.objects.active = dst
        bpy.ops.object.mode_set(mode="EDIT")
        fn(dst.data.edit_bones)
        bpy.ops.object.mode_set(mode="OBJECT")

    def measure(src, dst):
        sc = bpy.context.scene
        ms, md = mb.bone_map(src), mb.bone_map(dst)
        RD = {k: np.array(dst.matrix_world @ dst.data.bones[v].head_local) for k, v in md.items()}
        res = dict(tip=[], foot=[], attach=[])
        for f in range(sc.frame_start, sc.frame_end + 1, 9):
            sc.frame_set(f)
            HS = {k: np.array(src.matrix_world @ src.pose.bones[v].head) for k, v in ms.items()}
            HD = {k: np.array(dst.matrix_world @ dst.pose.bones[v].head) for k, v in md.items()}
            for S in ("Left", "Right"):
                for fi in ("Index", "Middle", "Ring"):
                    k2, k3, k4 = (f"{S}Hand{fi}{i}" for i in (2, 3, 4))
                    pb = dst.pose.bones[md[k3]]
                    R = np.array((dst.matrix_world @ pb.matrix).to_3x3().normalized()) @ \
                        np.array((dst.matrix_world @ pb.bone.matrix_local).to_3x3().normalized()).T
                    res["tip"].append(abs(ang(HS[k3] - HS[k2], HS[k4] - HS[k3])
                                          - ang(HD[k3] - HD[k2], R @ (RD[k3] - RD[k2]))))
                res["foot"].append(abs(ang(HS[f"{S}Foot"] - HS[f"{S}Leg"], HS[f"{S}ToeBase"] - HS[f"{S}Foot"])
                                       - ang(HD[f"{S}Foot"] - HD[f"{S}Leg"], HD[f"{S}ToeBase"] - HD[f"{S}Foot"])))
                for a_, b_ in ((f"{S}UpLeg", "Hips"), (f"{S}Arm", "Spine2")):
                    res["attach"].append(abs(np.linalg.norm(HD[a_] - HD[b_]) - np.linalg.norm(RD[a_] - RD[b_])))
        return {k: float(np.max(v)) if v else 0.0 for k, v in res.items()}, md

    lines, allok = [], True
    # 1. Unreal importé : pas d'os de bout, queues d'os au hasard (bones « Y » de l'import FBX)
    src, dst = setup()
    rng = np.random.default_rng(3)

    def unreal(eb):
        for b in list(eb):
            if b.name.endswith(("4", "_End")):
                eb.remove(b)
        for b in eb:
            if b.name.endswith(("3", "ToeBase", "Foot", "Hand")):
                # comme un FBX importé : queue perpendiculaire à l'os (axe Y local de l'export)
                v = b.tail - b.head
                d = v.cross(mathutils.Vector(rng.normal(size=3))).normalized() * b.length
                b.tail = b.head + d
    edit(dst, unreal)
    mb.transfer_motion(bpy.context, src, dst)
    r, md = measure(src, dst)
    good = r["tip"] < 3 and r["foot"] < 3 and r["attach"] < 0.005
    allok &= good
    lines.append(f"Unreal importé : bout des doigts {r['tip']:.1f}°, pied {r['foot']:.1f}° (écart max)")
    # 2. Rigify : DEF- sous des os ORG immobiles, contrôleurs, os déformant hors chaîne
    src, dst = setup()

    def rigify(eb):
        org = eb.new("ORG-spine")
        org.head, org.tail = eb["mixamorig:Hips"].head, eb["mixamorig:Hips"].tail
        orgs = eb.new("ORG-shoulder")
        orgs.head, orgs.tail = eb["mixamorig:Spine2"].head, eb["mixamorig:Spine2"].tail
        orgs.parent = org
        pel = eb.new("ORG-pelvis.L")
        pel.head = eb["mixamorig:LeftUpLeg"].head
        pel.tail = pel.head + mathutils.Vector((0, 0, 0.05))
        pel.parent = org
        dp = eb.new("DEF-pelvis.L")
        dp.head, dp.tail, dp.parent = pel.head, pel.tail, pel
        for S in ("Left", "Right"):
            eb[f"mixamorig:{S}UpLeg"].parent = org
            eb[f"mixamorig:{S}Shoulder"].parent = orgs
            for fi in ("Index", "Middle"):
                c = eb.new(f"{fi.lower()}.01_master.{S[0]}")       # contrôleur Rigify
                b1 = eb[f"mixamorig:{S}Hand{fi}1"]
                c.head, c.tail, c.parent = b1.head, b1.tail, eb[f"mixamorig:{S}Hand"]
    edit(dst, rigify)
    ren = {"Hips": "DEF-spine", "Spine": "DEF-spine.001", "Spine1": "DEF-spine.002", "Spine2": "DEF-spine.003",
           "Neck": "DEF-spine.004", "Head": "DEF-spine.006", "HeadTop_End": "DEF-spine.007"}
    for S, s in (("Left", "L"), ("Right", "R")):
        ren.update({f"{S}Shoulder": f"DEF-shoulder.{s}", f"{S}Arm": f"DEF-upper_arm.{s}",
                    f"{S}ForeArm": f"DEF-forearm.{s}", f"{S}Hand": f"DEF-hand.{s}", f"{S}UpLeg": f"DEF-thigh.{s}",
                    f"{S}Leg": f"DEF-shin.{s}", f"{S}Foot": f"DEF-foot.{s}", f"{S}ToeBase": f"DEF-toe.{s}",
                    f"{S}Toe_End": f"DEF-toe_end.{s}"})
        for fi, rn in (("Thumb", "thumb"), ("Index", "f_index"), ("Middle", "f_middle"), ("Ring", "f_ring"),
                       ("Pinky", "f_pinky")):
            for k in range(1, 5):
                ren[f"{S}Hand{fi}{k}"] = f"DEF-{rn}.{k:02d}.{s}"
    for short, new in ren.items():
        b = dst.data.bones.get("mixamorig:" + short)
        if b is not None:
            b.name = new
    for c in ("index", "middle"):          # contrôleurs aux noms proches des doigts
        for s in ("L", "R"):
            dst.data.bones[f"{c}.01_master.{s}"].name = f"f_{c}.01_master.{s}"
    bpy.ops.mesh.primitive_cube_add(size=0.1, location=tuple(dst.matrix_world @ dst.data.bones["DEF-pelvis.L"].head_local))
    cube = bpy.context.active_object
    cube.vertex_groups.new(name="DEF-pelvis.L").add(list(range(8)), 1.0, "REPLACE")
    cube.modifiers.new("Armature", "ARMATURE").object = dst
    mb.transfer_motion(bpy.context, src, dst)
    r, md = measure(src, dst)
    sc = bpy.context.scene
    drift = 0.0
    for f in range(sc.frame_start, sc.frame_end + 1, 9):
        sc.frame_set(f)
        pel = dst.matrix_world @ dst.pose.bones["DEF-pelvis.L"].head
        th = dst.matrix_world @ dst.pose.bones["DEF-thigh.L"].head
        drift = max(drift, (pel - th).length)
    fingers_def = all(md[f"{S}Hand{fi}1"].startswith("DEF-") for S in ("Left", "Right") for fi in ("Index", "Middle"))
    good = r["attach"] < 0.005 and r["tip"] < 3 and fingers_def and drift < 0.005
    allok &= good
    lines.append(f"Rigify : membres rattachés à {r['attach'] * 1000:.1f} mm près, doigts sur les os DEF- "
                 f"{'oui' if fingers_def else 'non'}, DEF-pelvis suit le bassin ({drift * 1000:.1f} mm)")
    ok("squelettes importés (Unreal sans bouts, Rigify)", allok, " | ".join(lines))


# --------------------------------------------------------------------------- 5b. boules imprécises

def test_height(path):
    """Taille de l'acteur en cm : la règle du traitement donne exactement la taille du squelette
    exporté, et une prise traitée se remet à la taille indiquée sans retraitement."""
    import shutil
    import bpy
    import blender_script as mb
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    X = pipeline._load_positions(data)
    h = pipeline.rig_height(X)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    _, J = mb.load_motion(path)
    arm = mb.create_mixamo_armature(bpy.context, J)
    top = max((arm.matrix_world @ b.tail_local).z for b in arm.data.bones)
    d = os.path.join(OUT, "prise_taille")
    os.makedirs(os.path.join(d, "mocapcam"), exist_ok=True)
    shutil.copy(path, os.path.join(d, "mocapcam", "prise_taille.mocap.json"))
    pipeline.rescale_take(d, 180, blender=False, log=lambda *a: None)
    with open(os.path.join(d, "mocapcam", "prise_taille.mocap.json"), encoding="utf-8") as f:
        d2 = json.load(f)
    h2 = pipeline.rig_height(pipeline._load_positions(d2))
    with open(os.path.join(d, "take.json"), encoding="utf-8") as f:
        meta = json.load(f)
    # le sol reste le sol : les pieds ne quittent pas z = 0
    X2 = pipeline._load_positions(d2)
    foot = lambda X: np.nanpercentile(X[:, INDEX["l_heel"], 2], 5)
    floor_ok = abs(foot(X2) - foot(X) * 1.8 / h) < 1e-3
    tgt = pipeline.target_height_m({"actor_height_cm": 175}, {"actor_height_cm": "182"})
    ok("taille de l'acteur en cm", abs(top - h) < 2e-3 and abs(h2 - 1.80) < 1e-3 and meta.get("actor_height_cm") == 180
       and floor_ok and abs(tgt - 1.82) < 1e-9,
       f"squelette exporté {top * 100:.1f} cm, règle du traitement {h * 100:.1f} cm ; prise remise à "
       f"{h2 * 100:.1f} cm (demandé 180) sans retraitement, pieds au sol")


def test_imprecise_balls(X_gt):
    """Conditions réelles : boules posées à ±4 cm près, focale inconnue (objectif nominal
    ±10 %), une caméra qui ne voit que 3 boules alignées + 1. Le corps de l'acteur doit
    corriger la première estimation."""
    from mocapcam import autocalib
    cfg = pipeline.DEFAULT_STUDIO
    rng = np.random.default_rng(7)
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in cfg["markers"]]
    phys = [dict(m, position=[m["position"][0] + rng.uniform(-0.04, 0.04),
                              m["position"][1] + rng.uniform(-0.04, 0.04), 0.01]) for m in mlist]
    views = []
    for ci, (R, t) in enumerate(CAMS_TRUE):
        shown = [m for m in phys if not (ci == 1 and m["name"] == "B")]
        img = render_floor(R, t, shown, K_TRUE[ci], DIST_TRUE[ci])
        views.append(dict(name=f"cam{ci}", bg=img, K=None, dist=None, lens="wide",
                          cands=mk.find_candidates(img, mlist)))
    ml, pz, lab = pipeline.choose_layout(views, mlist, log=lambda m: None)
    vol = mk.volume_box(mlist, 0.5, 2.3)
    cams = [dict(name=f"cam{ci}", K=p["K"], dist=np.zeros(5), R=p["R"], t=p["t"], center=p["center"],
                 marker_obs=p["marker_obs"], width=W, height=H, lens="wide",
                 f_nominal=mk.default_K(W, H, "wide")[0, 0]) for ci, p in enumerate(pz)]
    first = [np.linalg.norm(np.array(c["center"]) + R.T @ t) for c, (R, t) in zip(cams, CAMS_TRUE)]
    poses = synth_2d(X_gt)
    delays = [0.0, 0.0]
    cams, ac = autocalib.refine(cams, poses, delays, FPS, vol, cfg["reconstruction"], log=lambda *a: None)
    X, stats = triangulate.reconstruct(cams, poses, delays, FPS, vol, cfg["reconstruction"], log=lambda *a: None)
    Xs = triangulate.postprocess(X, FPS, cfg["filtering"])
    msg, worst_c, worst_f = [], 0, 0
    for ci, (R, t) in enumerate(CAMS_TRUE):
        dC = np.linalg.norm(np.array(cams[ci]["center"]) + R.T @ t)
        df = cams[ci]["K"][0, 0] / K_TRUE[ci][0, 0] - 1
        worst_c, worst_f = max(worst_c, dC), max(worst_f, abs(df))
        msg.append(f"cam{ci}: {first[ci] * 100:.0f} -> {dC * 100:.1f} cm, focale {df * 100:+.1f} %")
    # le repère (sol, origine) ne peut pas être plus juste que la pose des boules : on mesure
    # à part le décalage global et la qualité du mouvement une fois ce décalage retiré
    A = Xs[:, BODY_IDX].reshape(-1, 3)
    B = X_gt[:, BODY_IDX].reshape(-1, 3)
    m = np.isfinite(A).all(1) & np.isfinite(B).all(1)
    a0, b0 = A[m].mean(0), B[m].mean(0)
    U, _, Vt = np.linalg.svd((A[m] - a0).T @ (B[m] - b0))
    Rr = Vt.T @ np.diag([1, 1, np.sign(np.linalg.det(Vt.T @ U.T))]) @ U.T
    e_raw = np.median(np.linalg.norm(A[m] - B[m], axis=1)) * 1000
    e_al = np.median(np.linalg.norm((A[m] - a0) @ Rr.T + b0 - B[m], axis=1)) * 1000
    tilt = np.degrees(np.arccos(np.clip(Rr[2, 2], -1, 1)))
    h, h_gt = pipeline.actor_height(Xs), pipeline.actor_height(X_gt)
    ok("boules imprécises + 3 alignées : affinage par le corps",
       worst_f < 0.03 and e_al < 10 and e_raw < 60 and tilt < 2 and abs(h / h_gt - 1) < 0.03,
       "; ".join(msg) + f" ; corps {e_al:.1f} mm (repère décalé de {e_raw:.0f} mm, sol incliné de "
       f"{tilt:.1f}°) ; taille estimée {h:.2f} m (vraie {h_gt:.2f} m)")


# --------------------------------------------------------------------------- 5c. ultra grand-angle

def test_ultrawide(X_gt):
    """Poco à l'objectif ×0,5 : focale ~2 fois plus courte et forte déformation."""
    from mocapcam import autocalib
    saved = (K_TRUE[1].copy(), DIST_TRUE[1].copy())
    K_TRUE[1] = np.array([[700.0, 0, 960], [0, 700.0, 540], [0, 0, 1]])
    DIST_TRUE[1] = np.array([-0.12, 0.035, 0, 0, 0])
    try:
        mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.016]) for m in pipeline.DEFAULT_STUDIO["markers"]]
        vol = mk.volume_box(mlist)
        poses = synth_2d(X_gt)
        cams = []
        for ci, (R, t) in enumerate(CAMS_TRUE):
            lens = "ultra" if ci == 1 else "wide"
            img = render_floor(R, t, mlist, K_TRUE[ci], DIST_TRUE[ci])
            pz = mk.solve_camera_pose(img, mlist, lens=lens)
            cams.append(dict(name=f"cam{ci}", K=pz["K"], dist=np.zeros(5), R=pz["R"], t=pz["t"], lens=lens,
                             center=pz["center"], marker_obs=pz["marker_obs"], width=W, height=H))
        f_init = cams[1]["K"][0, 0]
        cams, ac = autocalib.refine(cams, poses, [0.0, 0.0], FPS, vol, pipeline.DEFAULT_STUDIO["reconstruction"], log=lambda *a: None)
        X, _ = triangulate.reconstruct(cams, poses, [0.0, 0.0], FPS, vol, pipeline.DEFAULT_STUDIO["reconstruction"], log=lambda *a: None)
        X = triangulate.postprocess(X, FPS, pipeline.DEFAULT_STUDIO["filtering"])
        valid = np.isfinite(X_gt[..., 0])
        e = np.linalg.norm(X[:, BODY_IDX] - X_gt[:, BODY_IDX], axis=-1)
        m = valid[:, BODY_IDX] & np.isfinite(e)
        c1 = cams[1]
        ok("ultra grand-angle (×0,5) sur une caméra", np.median(e[m]) * 1000 < 8,
           f"focale {f_init:.0f} -> {c1['K'][0, 0]:.0f} px (vraie 700), k1 {c1['dist'][0]:+.3f} (vrai -0.120), "
           f"k2 {c1['dist'][1]:+.3f} (vrai +0.035) ; corps : erreur médiane {np.median(e[m]) * 1000:.1f} mm")
    finally:
        K_TRUE[1], DIST_TRUE[1] = saved


# --------------------------------------------------------------------------- 5b. cadences différentes

def test_mixed_fps():
    """iPhone 60 i/s, Poco 30 i/s, décalé d'une demi-image : interpolation vs images dupliquées."""
    X120 = make_ground_truth(T=480, fps=120)       # vérité à 120 i/s (4 s)
    X60 = X120[::2]
    cams = [dict(K=K_TRUE[i], dist=DIST_TRUE[i], R=R, t=t) for i, (R, t) in enumerate(CAMS_TRUE)]
    def obs(Xs, ci):
        uv = project(np.nan_to_num(Xs), *CAMS_TRUE[ci], K_TRUE[ci], DIST_TRUE[ci]) + RNG.normal(0, 1.0, Xs.shape[:2] + (2,))
        sc = np.where(np.isfinite(Xs[..., 0]), 0.9, 0.0).astype(np.float32)
        return dict(kp=uv[:, None].astype(np.float32), sc=sc[:, None])
    p0 = obs(X60, 0)                              # 60 i/s, référence
    p1 = obs(X120[1::4], 1)                       # 30 i/s, démarre 1/120 s plus tard
    d1 = -1 / 120
    mlist = [dict(m, position=[m["position"][0], m["position"][1], 0.01]) for m in pipeline.DEFAULT_STUDIO["markers"]]
    vol = mk.volume_box(mlist)
    T = X60.shape[0]
    valid = np.isfinite(X60[..., 0])
    def err(X):
        e = np.linalg.norm(X - X60, axis=-1)
        m = valid & np.isfinite(e)
        return np.median(e[m]) * 1000, np.percentile(e[m], 95) * 1000
    # ancienne méthode : la vidéo à 30 i/s est dupliquée à 60 i/s, décalage arrondi à l'image
    dup = dict(kp=np.repeat(p1["kp"], 2, 0)[:T], sc=np.repeat(p1["sc"], 2, 0)[:T])
    Xa, _ = triangulate.reconstruct(cams, [p0, dup], [0.0, d1], 60, vol, log=lambda *a: None)
    # nouvelle méthode : interpolation temporelle
    r0 = triangulate.resample_pose(p0, 60, 60, 0.0, T)
    r1 = triangulate.resample_pose(p1, 30, 60, d1, T)
    Xb, _ = triangulate.reconstruct(cams, [r0, r1], [0.0, 0.0], 60, vol, log=lambda *a: None)
    ea, eb = err(Xa), err(Xb)
    ok("cadences mixtes 60 + 30 i/s", eb[0] < ea[0] and eb[0] < 8,
       f"images dupliquées : médiane {ea[0]:.1f} mm (95 % < {ea[1]:.0f} mm) ; "
       f"interpolation : médiane {eb[0]:.1f} mm (95 % < {eb[1]:.0f} mm)")


# --------------------------------------------------------------------------- 6. Blender : application

def test_blender(path, X_gt):
    import mathutils
    bpy = reset_blender()
    import importlib
    import blender_script as mb
    importlib.reload(mb)
    d, J = mb.load_motion(path)
    T = d["frame_count"]
    # (a) le FBX produit par le traitement, réimporté
    fbx_path = os.path.join(OUT, "prise_test.fbx")
    mb.capture_to_fbx(path, fbx_path)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    gen = mb.import_animation(bpy.context, fbx_path)
    assert gen is not None and gen.name == "prise_test"
    # (b) personnage en A-pose. Une scène à 30 i/s (personnage Mixamo importé) doit être
    # remise à la cadence de la capture, sinon l'animation est jouée au ralenti.
    apose = mb.create_mixamo_armature(bpy.context, J, name="Apose", pose="A")
    apose.location = (4, 0, 0)
    bpy.context.scene.render.fps = 30
    mb.transfer_motion(bpy.context, gen, apose)
    fps_ok = mb.scene_fps(bpy.context.scene) == d["fps"] and mb.anim_fps(apose) == d["fps"]
    # la cadence voyage dans le FBX : un import FBX standard la retrouve
    before = set(bpy.data.objects)
    bpy.ops.import_scene.fbx(filepath=fbx_path)
    plain = [o for o in bpy.data.objects if o not in before and o.type == "ARMATURE"][0]
    fps_ok = fps_ok and mb.anim_fps(plain) == d["fps"]
    bpy.data.objects.remove(plain)
    ok("Blender vitesse de l'animation conservée", fps_ok,
       f"capture à {d['fps']:g} i/s, scène après retarget à {mb.scene_fps(bpy.context.scene):g} i/s")
    # (c) façon FBX Mixamo : objet tourné de 90° sur X, échelle 0.01, autres proportions
    M = mathutils.Matrix.Translation((-3, 0, 0)) @ mathutils.Matrix.Rotation(math.radians(90), 4, "X") @ mathutils.Matrix.Scale(0.01, 4)
    Jbig = {k: v * 1.15 for k, v in J.items()}
    fbx = mb.create_mixamo_armature(bpy.context, Jbig, name="FBXlike", obj_matrix=M)
    mb.transfer_motion(bpy.context, gen, fbx)

    check = ["l_wrist", "r_wrist", "l_ankle", "r_ankle", "l_elbow", "r_knee", "nose",
             "lh_8", "lh_4", "rh_12", "rh_20", "l_big_toe"]
    dir_pairs = [("l_shoulder", "l_elbow"), ("l_elbow", "l_wrist"), ("r_elbow", "r_wrist"),
                 ("l_hip", "l_knee"), ("r_knee", "r_ankle"), ("lh_5", "lh_6"), ("lh_6", "lh_7"),
                 ("rh_9", "rh_10"), ("rh_1", "rh_2"), ("lh_0", "lh_9")]
    def angle(u, v):
        c = np.dot(u, v) / (np.linalg.norm(u) * np.linalg.norm(v))
        return math.degrees(math.acos(np.clip(c, -1, 1)))

    body_pairs = [p for p in dir_pairs if not p[0].startswith(("lh_", "rh_"))]
    finger_pairs = [p for p in dir_pairs if p[0].startswith(("lh_", "rh_"))]
    for arm, label in ((gen, "FBX importé"), (apose, "retarget vers un perso en A-pose"),
                       (fbx, "retarget vers un perso Mixamo (0,01, 90°)")):
        pos_err = []
        fid = {"corps": [], "doigts": []}      # Blender vs points capturés (fidélité de l'add-on)
        tot = {"corps": [], "doigts": []}      # Blender vs mouvement réel (bilan complet)
        for f in range(0, T, 5):
            bpy.context.scene.frame_set(1 + f)
            Jp = mb.virtual_joints(arm, mb.find_prefix(arm), posed=True)
            for key, pairs in (("corps", body_pairs), ("doigts", finger_pairs)):
                for a, b in pairs:
                    p = Jp[b] - Jp[a]
                    m = J[b][f] - J[a][f]
                    if np.isfinite(m).all():
                        fid[key].append(angle(m, p))
                    tot[key].append(angle(X_gt[f, INDEX[b]] - X_gt[f, INDEX[a]], p))
            if arm is gen:
                rel_g = X_gt[f] - (X_gt[f, INDEX["l_hip"]] + X_gt[f, INDEX["r_hip"]]) / 2
                hip_p = (Jp["l_hip"] + Jp["r_hip"]) / 2
                for n in check:
                    pos_err.append(np.linalg.norm((Jp[n] - hip_p) - rel_g[INDEX[n]]))
        fb, ff = np.array(fid["corps"]), np.array(fid["doigts"])
        tb, tf = np.array(tot["corps"]), np.array(tot["doigts"])
        msg = (f"fidélité Blender : corps {np.median(fb):.2f}° (95 % < {np.percentile(fb, 95):.1f}°), "
               f"doigts {np.median(ff):.2f}° | bilan vs réel : corps {np.median(tb):.1f}°, "
               f"doigts {np.median(tf):.1f}° (95 % < {np.percentile(tf, 95):.0f}°)")
        if pos_err:
            pe = np.array(pos_err) * 1000
            msg += f" | extrémités {np.median(pe):.0f} mm"
        ok(f"Blender {label}", np.median(fb) < 1 and np.percentile(fb, 95) < 3
           and np.median(ff) < 1.5 and np.median(tb) < 2, msg)
    out_blend = os.path.join(OUT, "resultat_test.blend")
    bpy.ops.wm.save_as_mainfile(filepath=out_blend)
    return out_blend


if __name__ == "__main__":
    print(f"Dossier de test : {OUT}")
    test_sync()
    test_sync_pc()
    test_intrinsics()
    test_markers()
    test_layout_errors()
    test_mixed_fps()
    X_gt = make_ground_truth()
    path = test_reconstruction(X_gt)
    test_ultrawide(X_gt)
    test_sync_motion(X_gt)
    test_lr_robust(X_gt)
    test_imprecise_balls(X_gt)
    test_blender(path, X_gt)
    test_height(path)
    test_fbx(path)
    test_default_character()
    test_transfer(path)
    test_rigs(path)
    test_imported_rigs(path)
    test_bone_twist()
    n_ok = sum(1 for v in RESULTS.values() if v[0])
    print(f"\n{n_ok}/{len(RESULTS)} tests réussis")
    with open(os.path.join(OUT, "resultats.json"), "w", encoding="utf-8") as f:
        json.dump({k: {"ok": v[0], "detail": v[1]} for k, v in RESULTS.items()}, f, indent=2, ensure_ascii=False)
    sys.exit(0 if n_ok == len(RESULTS) else 1)
