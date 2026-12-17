"""Affinage global du mouvement (« bundle adjustment » du mouvement).

Au lieu de trianguler chaque image séparément puis de lisser, on cherche d'un seul coup la
trajectoire 3D des articulations sur toute la prise, qui à la fois :

* se reprojette au plus près des points 2D vus par *chaque* caméra (une articulation vue par
  une seule caméra pendant un instant reste guidée, au lieu d'être perdue) ;
* garde des os de longueur constante (cuisses, tibias, bras, phalanges, bassin, tête…) ;
* bouge de façon fluide (accélérations faibles), ce qui fait disparaître le bruit sans retard ;
  la pénalité est robuste : les vrais gestes vifs ne sont pas écrasés ;
* garde fixe un pied posé au sol (pas de glissement ni de vibration des jambes et du bassin) ;
* soude le poignet de la main à celui du bras ;
* plie les genoux comme une charnière : jamais vers l'arrière, et dans la direction du pied
  quand la jambe est presque tendue (là où les points 2D ne disent plus de quel côté le
  genou plie, ce qui le faisait « claquer » d'un côté à l'autre).

Les trous sont comblés par la même occasion, en suivant la physique du mouvement.
Le corps est résolu d'abord, puis chaque main, accrochée au poignet trouvé pour le corps.
Méthode : Levenberg-Marquardt avec résolution creuse directe, pondération robuste (IRLS)
des points 2D et des accélérations.
"""
import numpy as np
from scipy.sparse import coo_matrix, diags, kron
from scipy.sparse.linalg import splu

from .skeleton import BODY_IDX, INDEX, LHAND_IDX, RHAND_IDX
from .triangulate import _thresholds, score_reference, score_weight, undistort_normalized


# ----------------------------------------------------------------------------- squelette

def _body_bones():
    """(a, b, poids) en indices globaux : os de longueur constante (poids 1 = rigide)."""
    B = []
    for s in ("l", "r"):
        B += [(f"{s}_hip", f"{s}_knee", 1.0), (f"{s}_knee", f"{s}_ankle", 1.0),
              (f"{s}_shoulder", f"{s}_elbow", 1.0), (f"{s}_elbow", f"{s}_wrist", 1.0),
              (f"{s}_ankle", f"{s}_heel", 1.0), (f"{s}_ankle", f"{s}_big_toe", 0.7),
              (f"{s}_ankle", f"{s}_small_toe", 0.7), (f"{s}_heel", f"{s}_big_toe", 0.5),
              (f"{s}_big_toe", f"{s}_small_toe", 0.5),
              (f"{s}_shoulder", f"{s}_hip", 0.08)]
    B += [("l_hip", "r_hip", 1.0), ("l_shoulder", "r_shoulder", 0.25),
          ("l_shoulder", "r_hip", 0.08), ("r_shoulder", "l_hip", 0.08),
          ("nose", "l_eye", 0.8), ("nose", "r_eye", 0.8), ("l_eye", "r_eye", 0.8),
          ("l_ear", "r_ear", 0.8), ("nose", "l_ear", 0.8), ("nose", "r_ear", 0.8),
          ("l_eye", "l_ear", 0.8), ("r_eye", "r_ear", 0.8)]
    return [(INDEX[a], INDEX[b], w) for a, b, w in B]


def _hand_bones(hidx):
    out = []
    for base in (1, 5, 9, 13, 17):              # chaînes des doigts depuis le poignet
        prev = 0
        for k in range(4):
            out.append((hidx[prev], hidx[base + k], 1.0 if prev else 0.8))
            prev = base + k
    for a, b in ((5, 9), (9, 13), (13, 17), (5, 17), (1, 5)):     # paume
        out.append((hidx[a], hidx[b], 0.8 if a != 1 else 0.3))
    return out


def _body_smooth():
    """Poids de la pénalité d'accélération, par articulation du corps."""
    k = {g: 300.0 for g in BODY_IDX}
    for n, w in (("l_hip", 1200), ("r_hip", 1200), ("l_shoulder", 800), ("r_shoulder", 800),
                 ("nose", 600), ("l_eye", 600), ("r_eye", 600), ("l_ear", 600), ("r_ear", 600),
                 ("l_knee", 500), ("r_knee", 500)):
        k[INDEX[n]] = float(w)
    return k


def _knee_res(X, legs, m_min, tan_max):
    """Résidus « charnière » des genoux, (T, n_jambes, 2), en mètres.
    legs : (hanche, genou, cheville, gros orteil, petit orteil, talon) en indices locaux.
    On mesure l'écart du genou à la droite hanche-cheville, dans le repère du pied :
    fo = vers l'avant (côté orteils), la = sur le côté.
    0 : genou en arrière, ou presque tendu (fo < m_min) -> pénalisé ;
    1 : genou qui part sur le côté au-delà de tan_max * fo -> pénalisé (près de l'extension
        la tolérance tend vers 0 : le genou reste dans le plan du pied)."""
    out = np.empty((X.shape[0], len(legs), 2))
    for i, (h, k, a, bt, st, he) in enumerate(legs):
        H, K, A = X[:, h], X[:, k], X[:, a]
        u = A - H
        u = u / np.maximum(np.linalg.norm(u, axis=1, keepdims=True), 1e-9)
        o = (K - H) - u * np.sum((K - H) * u, 1, keepdims=True)
        f = (X[:, bt] + X[:, st]) / 2 - X[:, he]
        f = f - u * np.sum(f * u, 1, keepdims=True)
        f = f / np.maximum(np.linalg.norm(f, axis=1, keepdims=True), 1e-9)
        lat = np.cross(u, f)
        fo = np.sum(o * f, 1)
        la = np.sum(o * lat, 1)
        out[:, i, 0] = np.minimum(fo - m_min, 0.0)
        tol = tan_max * np.maximum(fo, m_min)
        out[:, i, 1] = np.sign(la) * np.maximum(np.abs(la) - tol, 0.0)
    return out


# ----------------------------------------------------------------------------- observations

def _observations(cams, poses, choices, frames, thr, joints):
    """Points 2D retenus (personne + gauche/droite choisis à la triangulation), pour les
    articulations `joints` (indices globaux) ; renvoie des indices locaux."""
    t_l, j_l, v_l, x_l, w_l = [], [], [], [], []
    norm = [undistort_normalized(p["kp"], c["K"], c["dist"]) for p, c in zip(poses, cams)]
    sref = score_reference(poses)
    sel = np.array(joints)
    for ti, t in enumerate(frames):
        if t not in choices:
            continue
        picked, flips = choices[t]
        for v, pk in enumerate(picked):
            if pk is None:
                continue
            jj, p = pk
            xn, sc = norm[v][jj, p], poses[v]["sc"][jj, p]
            if flips[v] is not None:          # gauche/droite remis dans l'ordre choisi
                xn, sc = xn[flips[v]], sc[flips[v]]
            xn, sc = xn[sel], sc[sel]
            w = score_weight(sc, sref)
            k = np.where(np.isfinite(xn).all(1) & (sc >= thr[sel]) & (w > 0))[0]
            t_l.append(np.full(len(k), ti))
            j_l.append(k)
            v_l.append(np.full(len(k), v))
            x_l.append(xn[k])
            w_l.append(w[k])
    if not t_l:
        return None
    return (np.concatenate(t_l), np.concatenate(j_l), np.concatenate(v_l), np.concatenate(x_l),
            np.concatenate(w_l))


def _contacts(X, fps, U, local):
    """Images où chaque point du pied est posé : bas (près de son point le plus bas) et
    presque immobile, pendant au moins 0,1 s. Renvoie (t, j local)."""
    out = []
    for s in ("l", "r"):
        for f in ("heel", "big_toe", "small_toe", "ankle"):
            j = local[INDEX[f"{s}_{f}"]]
            x = X[:, j]
            z = x[:, 2]
            if not np.isfinite(z).any():
                continue
            z0 = np.nanpercentile(z, 5)
            v = np.linalg.norm(np.gradient(x, axis=0), axis=1) * fps
            c = (z < z0 + 0.05 * U) & (v < 0.25 * U)
            edges = np.flatnonzero(np.diff(np.concatenate([[0], c.astype(int), [0]])))
            for a, b in zip(edges[::2], edges[1::2]):
                if b - a >= max(3, int(0.1 * fps)):
                    out += [(t, j) for t in range(a + 1, b)]
    return np.array(out, int).reshape(-1, 2)


# ----------------------------------------------------------------------------- problème

class _Problem:
    """Moindres carrés creux sur les positions X (T, J, 3) d'un groupe d'articulations."""

    def __init__(self, T, J, cams, obs, bones, L, kacc, anchors=(), contacts=None, k_contact=0.0,
                 c_obs=2.5, c_acc=3.0, rel_to=None, knees=(), k_knee=0.0, knee_min=0.0, knee_tan=0.6):
        self.T, self.J = T, J
        self.R = np.stack([c["R"] for c in cams])
        self.tv = np.stack([np.asarray(c["t"], float).ravel() for c in cams])
        self.f = np.array([c["K"][0, 0] for c in cams])
        self.ot, self.oj, self.ov, self.ox, self.ow = obs
        self.ba = np.array([b[0] for b in bones], int)
        self.bb = np.array([b[1] for b in bones], int)
        self.bw = np.array([b[2] for b in bones], float)
        self.L = np.asarray(L, float)
        self.kacc = np.asarray(kacc, float)          # (J,)
        self.acc_j = np.where(self.kacc > 0)[0]
        self.anchors = list(anchors)                 # (j, cible (T,3), poids)
        self.cont = contacts if contacts is not None else np.zeros((0, 2), int)
        self.kc = k_contact
        self.c_obs, self.c_acc = c_obs, c_acc
        # accélérations mesurées par rapport à une articulation (le poignet pour la main) :
        # on lisse le mouvement des doigts dans la main, pas le déplacement de la main entière
        self.rel_to = rel_to
        if rel_to is not None:
            self.acc_j = self.acc_j[self.acc_j != rel_to]
        self.knees = [tuple(int(v) for v in leg) for leg in knees] if k_knee > 0 else []
        self.kk, self.knee_min, self.knee_tan = k_knee, knee_min, knee_tan

    def vid(self, t, j, k):
        return (t * self.J + j) * 3 + k

    def residuals(self, x):
        X = x.reshape(self.T, self.J, 3)
        P = X[self.ot, self.oj]
        Pc = np.einsum("nij,nj->ni", self.R[self.ov], P) + self.tv[self.ov]
        z = np.where(np.abs(Pc[:, 2]) < 1e-6, 1e-6, Pc[:, 2])
        rep = ((Pc[:, :2] / z[:, None] - self.ox) * (self.f[self.ov] * self.ow)[:, None]).ravel()
        d = X[:, self.ba] - X[:, self.bb]
        bone = ((np.linalg.norm(d, axis=2) - self.L[None]) * self.bw[None]).ravel()
        Y = X[:, self.acc_j] if self.rel_to is None else X[:, self.acc_j] - X[:, self.rel_to][:, None]
        a = Y[:-2] - 2 * Y[1:-1] + Y[2:]
        acc = (a * self.kacc[self.acc_j][None, :, None]).ravel()
        out = [rep, bone, acc]
        for j, target, w in self.anchors:
            out.append(((X[:, j] - target) * w).ravel())
        if len(self.cont):
            c = self.cont
            out.append(((X[c[:, 0], c[:, 1]] - X[c[:, 0] - 1, c[:, 1]]) * self.kc).ravel())
        if self.knees:
            out.append((_knee_res(X, self.knees, self.knee_min, self.knee_tan) * self.kk).ravel())
        self.n_rep, self.n_bone, self.n_acc = len(rep), len(bone), len(acc)
        return np.concatenate(out)

    def jacobian(self, x):
        X = x.reshape(self.T, self.J, 3)
        T, J = self.T, self.J
        rows, cols, vals = [], [], []
        r0 = 0
        N = len(self.ot)
        P = X[self.ot, self.oj]
        Rv = self.R[self.ov]
        Pc = np.einsum("nij,nj->ni", Rv, P) + self.tv[self.ov]
        z = np.where(np.abs(Pc[:, 2]) < 1e-6, 1e-6, Pc[:, 2])
        xx, yy = Pc[:, 0] / z, Pc[:, 1] / z
        s = self.f[self.ov] * self.ow
        dx = (Rv[:, 0] - xx[:, None] * Rv[:, 2]) / z[:, None] * s[:, None]
        dy = (Rv[:, 1] - yy[:, None] * Rv[:, 2]) / z[:, None] * s[:, None]
        base = (self.ot * J + self.oj) * 3
        ar = np.arange(N)
        for k in range(3):
            rows += [r0 + 2 * ar, r0 + 2 * ar + 1]
            cols += [base + k, base + k]
            vals += [dx[:, k], dy[:, k]]
        r0 += 2 * N
        nB = len(self.ba)
        if nB:
            d = X[:, self.ba] - X[:, self.bb]
            n = np.linalg.norm(d, axis=2, keepdims=True)
            u = (d / np.where(n < 1e-9, 1e-9, n) * self.bw[None, :, None]).reshape(-1, 3)
            rr = r0 + np.arange(T * nB)
            tt = np.repeat(np.arange(T), nB)
            aa, bb = np.tile(self.ba, T), np.tile(self.bb, T)
            for k in range(3):
                rows += [rr, rr]
                cols += [self.vid(tt, aa, k), self.vid(tt, bb, k)]
                vals += [u[:, k], -u[:, k]]
            r0 += T * nB
        na = len(self.acc_j)
        if na and T > 2:
            ta = np.repeat(np.arange(T - 2), na * 3)
            ja = np.tile(np.repeat(self.acc_j, 3), T - 2)
            ka = np.tile(np.tile(np.arange(3), na), T - 2)
            ra = r0 + np.arange((T - 2) * na * 3)
            wa = np.tile(np.repeat(self.kacc[self.acc_j], 3), T - 2)
            for off, c in ((0, 1.0), (1, -2.0), (2, 1.0)):
                rows.append(ra)
                cols.append(self.vid(ta + off, ja, ka))
                vals.append(c * wa)
                if self.rel_to is not None:
                    rows.append(ra)
                    cols.append(self.vid(ta + off, np.full_like(ja, self.rel_to), ka))
                    vals.append(-c * wa)
            r0 += (T - 2) * na * 3
        for j, _target, w in self.anchors:
            rt = r0 + np.arange(T * 3)
            rows.append(rt)
            cols.append(self.vid(np.repeat(np.arange(T), 3), j, np.tile(np.arange(3), T)))
            vals.append(np.broadcast_to(np.asarray(w, float).reshape(-1, 1), (T, 3)).ravel())
            r0 += T * 3
        if len(self.cont):
            c = self.cont
            nc = len(c)
            rc = r0 + np.arange(nc * 3)
            tc, jc, kc = np.repeat(c[:, 0], 3), np.repeat(c[:, 1], 3), np.tile(np.arange(3), nc)
            rows += [rc, rc]
            cols += [self.vid(tc, jc, kc), self.vid(tc - 1, jc, kc)]
            vals += [np.full(nc * 3, self.kc), np.full(nc * 3, -self.kc)]
            r0 += nc * 3
        if self.knees:
            # dérivées par différences centrées : chaque résidu ne dépend que des 6 points de
            # sa jambe à la même image, on perturbe donc une coordonnée sur toutes les images
            nK = len(self.knees)
            ta = np.arange(T)
            eps = 1e-5
            for i, leg in enumerate(self.knees):
                for j in leg:
                    for k in range(3):
                        Xp = X.copy()
                        Xp[:, j, k] += eps
                        rp = _knee_res(Xp[:, :, :], [leg], self.knee_min, self.knee_tan)[:, 0]
                        Xp[:, j, k] -= 2 * eps
                        rm = _knee_res(Xp[:, :, :], [leg], self.knee_min, self.knee_tan)[:, 0]
                        dv = (rp - rm) / (2 * eps) * self.kk
                        for m in range(2):
                            nz = dv[:, m] != 0
                            rows.append(r0 + (ta[nz] * nK + i) * 2 + m)
                            cols.append(self.vid(ta[nz], j, k))
                            vals.append(dv[nz, m])
            r0 += T * nK * 2
        return coo_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
                          shape=(r0, T * J * 3)).tocsc()

    def weights(self, r):
        """Pondération robuste (IRLS, perte « soft L1 ») des points 2D et des accélérations ;
        os, ancrages et appuis restent quadratiques."""
        w = np.ones(len(r))
        a, b = 0, self.n_rep
        w[a:b] = (1 + (r[a:b] / self.c_obs) ** 2) ** -0.25
        a, b = self.n_rep + self.n_bone, self.n_rep + self.n_bone + self.n_acc
        w[a:b] = (1 + (r[a:b] / self.c_acc) ** 2) ** -0.25
        return w

    def cost(self, r):
        rho = r ** 2
        a, b = 0, self.n_rep
        rho[a:b] = 2 * self.c_obs ** 2 * (np.sqrt(1 + (r[a:b] / self.c_obs) ** 2) - 1)
        a, b = self.n_rep + self.n_bone, self.n_rep + self.n_bone + self.n_acc
        rho[a:b] = 2 * self.c_acc ** 2 * (np.sqrt(1 + (r[a:b] / self.c_acc) ** 2) - 1)
        return float(rho.sum())


def _solve(prob, x0, max_iter=30, tol=1e-4):
    """Levenberg-Marquardt, systèmes normaux creux résolus directement (LU)."""
    x = x0.copy()
    r = prob.residuals(x)
    cost = prob.cost(r)
    lam = 1e-3
    it = 0
    for it in range(1, max_iter + 1):
        Jm = prob.jacobian(x)
        w = prob.weights(r)
        Jw = diags(w) @ Jm
        A = (Jw.T @ Jw).tocsc()
        g = Jw.T @ (w * r)
        dA = A.diagonal()
        improved, rel = False, 0.0
        for _ in range(8):
            M = (A + diags(lam * np.maximum(dA, 1e-9))).tocsc()
            try:
                step = -splu(M, permc_spec="COLAMD").solve(g)
            except RuntimeError:
                lam *= 10
                continue
            xn = x + step
            rn = prob.residuals(xn)
            cn = prob.cost(rn)
            if cn < cost:
                rel = (cost - cn) / max(cost, 1e-12)
                x, r, cost = xn, rn, cn
                lam = max(lam / 3, 1e-7)
                improved = True
                break
            lam *= 10
        if not improved or rel < tol:
            break
    prob.residuals(x)
    return x, it


def _hidden_arms(X0, U, fps, local, strength=12.0):
    """Bras vu par une seule caméra (ou aucune) : sa profondeur est ambiguë, l'avant-bras peut se
    replier vers l'épaule tout en restant aligné sur l'image. On le retient, doucement, près de la pose
    qu'il avait par rapport au buste avant et après. Renvoie des ancrages (articulation, cible, poids)."""
    T = len(X0)
    B, ok = _fill(X0[:, :23])
    if not ok[[5, 6, 11, 12]].all():
        return []
    F = _torso(B)
    out, t = [], np.arange(T)
    for s in ("l", "r"):
        sh = B[:, INDEX[f"{s}_shoulder"]]
        for n in ("elbow", "wrist"):
            j = INDEX[f"{s}_{n}"]
            seen = np.isfinite(X0[:, j]).all(1)
            idx = np.where(seen)[0]
            if len(idx) < 5 or seen.all():
                continue
            loc = np.einsum("tji,tj->ti", F[idx], X0[idx, j] - sh[idx])
            loc = np.stack([np.interp(t, idx, loc[:, k]) for k in range(3)], 1)
            k = np.searchsorted(idx, t)
            far = np.minimum(np.abs(t - idx[np.clip(k, 0, len(idx) - 1)]), np.abs(t - idx[np.clip(k - 1, 0, len(idx) - 1)]))
            w = np.where(seen, 0.0, strength / U * np.clip(far / (0.1 * fps), 0, 1) * (0.2 + 0.8 * np.exp(-far / (1.5 * fps))))
            out.append((local[j], sh + np.einsum("tij,tj->ti", F, loc), w[:, None]))
    return out


def _unseen_arms(Xb, obs, U, fps, local, strength=60.0):
    """Second passage : coude ou poignet qu'aucune caméra ne voit pendant un moment. Il garde, par
    rapport au buste, la pose qu'il avait juste avant et retrouve juste après (une main posée sur la
    hanche y reste pendant que le buste se penche). Renvoie des ancrages (articulation, cible, poids)."""
    T = len(Xb)
    B = np.zeros((T, 23, 3))
    for g in range(23):
        B[:, g] = Xb[:, local[g]]
    F = _torso(B)
    out, t = [], np.arange(T)
    for s in ("l", "r"):
        sh = B[:, INDEX[f"{s}_shoulder"]]
        for n in ("elbow", "wrist"):
            j = local[INDEX[f"{s}_{n}"]]
            seen = np.zeros(T)
            m = obs[1] == j
            np.maximum.at(seen, obs[0][m], obs[4][m])
            # vu nettement, et pendant plusieurs images de suite (un point isolé est souvent faux)
            h = max(1, int(0.1 * fps))
            run = np.convolve(seen > 0.5, np.ones(2 * h + 1), "same") / (2 * h + 1)
            sure = (seen > 0.5) & (run >= 0.5)
            idx = np.where(sure)[0]
            if len(idx) < 5 or len(idx) == T:
                continue
            k = np.searchsorted(idx, t)
            a, b = idx[np.clip(k - 1, 0, len(idx) - 1)], idx[np.clip(k, 0, len(idx) - 1)]
            far = np.where(sure, 0, np.minimum(np.abs(t - a), np.abs(t - b)))
            loc = np.einsum("tji,tj->ti", F[idx], Xb[idx, j] - sh[idx])
            loc = np.stack([np.interp(t, idx, loc[:, q]) for q in range(3)], 1)
            w = strength / U * np.clip(far / (0.05 * fps), 0, 1) * np.exp(-far / (2.0 * fps))
            out.append((j, sh + np.einsum("tij,tj->ti", F, loc), w[:, None]))
    return out


# ----------------------------------------------------------------------------- point d'entrée

def _fill(X):
    """Comble les trous par interpolation (valeurs du bord aux extrémités)."""
    X = X.copy()
    T = X.shape[0]
    t = np.arange(T)
    ok = np.isfinite(X[..., 0])
    for j in range(X.shape[1]):
        if ok[:, j].sum() >= 2:
            for k in range(3):
                X[:, j, k] = np.interp(t, t[ok[:, j]], X[ok[:, j], j, k])
    return X, ok.sum(0) >= 2


def _arm_frames(B, side):
    """Repère (T,3,3) lié à l'avant-bras : celui du buste, amené par la rotation la plus courte du
    bras en croix à la direction coude -> poignet. B : (T,133,3)."""
    g = lambda n: B[:, INDEX[n]]
    unit = lambda v: v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-9)
    lat = unit(g("l_shoulder") - g("r_shoulder"))
    up = (g("l_shoulder") + g("r_shoulder") - g("l_hip") - g("r_hip")) / 2
    up = unit(up - lat * np.sum(up * lat, 1, keepdims=True))
    body = np.stack([lat, up, np.cross(lat, up)], axis=2)
    a = lat if side == "l" else -lat
    f = unit(g(f"{side}_wrist") - g(f"{side}_elbow"))
    v, c = np.cross(a, f), np.sum(a * f, 1)
    K = np.zeros((len(B), 3, 3))
    K[:, 0, 1], K[:, 0, 2], K[:, 1, 2] = -v[:, 2], v[:, 1], -v[:, 0]
    K[:, 1, 0], K[:, 2, 0], K[:, 2, 1] = v[:, 2], -v[:, 1], v[:, 0]
    S = np.eye(3) + K + K @ K / np.maximum(1 + c, 0.05)[:, None, None]
    U, _, Vt = np.linalg.svd(S)
    return U @ Vt @ body


def _fill_hand(Xh, body, side):
    """Comble les images où la main est cachée : elle garde sa pose par rapport à l'avant-bras
    (et passe progressivement d'une pose connue à la suivante) au lieu de rester fixe dans l'espace
    pendant que le bras bouge. Renvoie (points, articulations utilisables)."""
    if not np.isfinite(body[:, [INDEX[f"{side}_wrist"], INDEX[f"{side}_elbow"], 5, 6, 11, 12]]).all():
        return _fill(Xh)
    F = _arm_frames(body, side)
    w = body[:, INDEX[f"{side}_wrist"]]
    root = np.where(np.isfinite(Xh[:, :1]), Xh[:, :1], w[:, None])
    loc = np.einsum("tji,tkj->tki", F, Xh - root)
    loc[:, 0] = np.where(np.isfinite(Xh[:, 0]), 0.0, np.nan)
    loc, usable = _fill(loc)
    return np.einsum("tij,tkj->tki", F, loc) + w[:, None], usable


def _torso(B):
    """Repère (T,3,3) du buste : gauche, haut, avant (colonnes)."""
    g = lambda n: B[:, INDEX[n]]
    unit = lambda v: v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-9)
    lat = unit(g("l_shoulder") - g("r_shoulder"))
    up = (g("l_shoulder") + g("r_shoulder") - g("l_hip") - g("r_hip")) / 2
    up = unit(up - lat * np.sum(up * lat, 1, keepdims=True))
    return np.stack([lat, up, np.cross(lat, up)], axis=2)


HEAD = ("nose", "l_eye", "r_eye", "l_ear", "r_ear")


def rigid_head(X, W, fps, obs, cams, torso, cutoff=4.0):
    """La tête est un objet rigide : on cherche à chaque image sa position et son orientation, au
    lieu de laisser bouger séparément nez, yeux et oreilles. Cinq points proches, souvent cachés par
    les cheveux ou une main, laissent sinon une oreille passer « en miroir » de l'autre côté du
    visage : la tête et le cou se retournent. L'ajustement se fait sur les points 2D des caméras.
    X (T,5,3) première estimation, W (T,5) confiance, obs : points 2D, torso (T,3,3) repère du buste.
    Renvoie (points rigides, images peu sûres)."""
    T = len(X)
    ok = np.isfinite(X).all((1, 2))
    W = np.where(np.isfinite(X).all(2), np.maximum(W, 0.02), 0.0)
    if ok.sum() < 30 or T < 30:
        return X, 0
    sw = np.array([0, 2, 1, 4, 3])

    def fit(P, w, M):
        """Rotation propre (sans miroir) et position qui posent le modèle M sur P, (T,...)."""
        r = np.ones_like(w)
        for _ in range(5):
            a = w * r
            s = np.maximum(a.sum(1, keepdims=True), 1e-9)
            cp = np.einsum("tk,tkj->tj", a, P) / s
            cm = np.einsum("tk,kj->tj", a, M) / s
            C = np.einsum("tk,tki,tkj->tij", a, P - cp[:, None], M[None] - cm[:, None])
            U, S, Vt = np.linalg.svd(C)
            d = np.sign(np.linalg.det(U @ Vt))
            D = np.stack([np.ones(len(P)), np.ones(len(P)), d], 1)
            R = np.einsum("tij,tj,tjk->tik", U, D, Vt)
            t = cp - np.einsum("tij,tj->ti", R, cm)
            e = np.linalg.norm(np.einsum("tij,kj->tki", R, M) + t[:, None] - P, axis=2)
            r = 1 / (1 + (e / (0.10 * size)) ** 2)
        return R, t, e

    Z = np.nan_to_num(X)
    # modèle : images où toute la tête est la mieux vue, rendu symétrique
    q = np.where(ok, W.min(1), -1)
    best = np.argsort(-q)[: max(30, int(0.3 * ok.sum()))]
    best = best[ok[best]]
    size = float(np.median(np.linalg.norm(Z[best, 3] - Z[best, 4], axis=1)))
    D2 = np.median(np.linalg.norm(Z[best][:, :, None] - Z[best][:, None], axis=3), axis=0)
    D2 = ((D2 + D2[sw][:, sw]) / 2) ** 2
    J = np.eye(5) - 0.2
    ev, E = np.linalg.eigh(-0.5 * J @ D2 @ J)
    M = E[:, -3:] * np.sqrt(np.maximum(ev[-3:], 0))
    # le modèle tiré des distances peut être en miroir : on garde le sens du plus grand nombre
    es = [np.median(fit(Z[best], W[best], m)[2].mean(1)) for m in (M, -M)]
    M = M if es[0] <= es[1] else -M
    lat = M[3] - M[4]
    lat = lat / np.linalg.norm(lat)
    fw = M[0] - (M[3] + M[4]) / 2
    fw = fw - lat * (fw @ lat)
    fw = fw / np.linalg.norm(fw)
    M = M @ np.stack([lat, np.cross(fw, lat), fw], 1)
    R, t, e = fit(Z, W, M)
    conf = W.sum(1) / 5 / (1 + (np.average(e, axis=1, weights=None) / (0.12 * size)) ** 2)
    q0 = np.where(ok, conf, 0.0)
    good = np.where(q0 >= np.percentile(q0, 30))[0]          # départ : images sûres, reliées entre elles
    from scipy.spatial.transform import Rotation, Slerp
    tt = np.clip(np.arange(T), good[0], good[-1])
    R = Slerp(good, Rotation.from_matrix(R[good]))(tt).as_matrix()
    Mc = M - M.mean(0)
    ctr = np.einsum("kij,j->ki", fit(Z[good], W[good], M)[0], M.mean(0)) + t[good]
    ctr = np.stack([np.interp(np.arange(T), good, ctr[:, k]) for k in range(3)], 1)
    ot, ok_, ov, ox, ow = obs
    Rv = np.stack([c["R"] for c in cams])[ov]
    tv = np.stack([np.asarray(c["t"], float).ravel() for c in cams])[ov]
    N, ar = len(ot), np.arange(len(ot))
    D = diags([1.0, -2.0, 1.0], [0, 1, 2], shape=(T - 2, T)).tocsr()
    lam_r, lam_t = 2.0 * (fps / (2 * np.pi * cutoff)) ** 4, 8.0 * (fps / (2 * np.pi * 6.0)) ** 4
    for it in range(40):
        # erreur en fraction de la largeur de tête ; un point incohérent avec la tête rigide
        # (oreille devinée sur le visage, yeux sous les cheveux) perd vite son influence
        c = (0.6, 0.35, 0.2)[min(it // 6, 2)]
        Y = np.einsum("nij,nj->ni", R[ot], Mc[ok_])
        Pc = np.einsum("nij,nj->ni", Rv, Y + ctr[ot]) + tv
        z = np.maximum(Pc[:, 2], 1e-6)
        s = z / size
        e = (Pc[:, :2] / z[:, None] - ox) * s[:, None]
        w = np.sqrt(ow) / (1 + np.sum(e * e, 1) / c ** 2)
        Jp = np.stack([(Rv[:, k] - (Pc[:, k] / z)[:, None] * Rv[:, 2]) / z[:, None] * s[:, None] for k in (0, 1)], 1)
        Jr = np.cross(Y[:, None], Jp)                        # d(w x Y) . j = w . (Y x j)
        Jb = np.concatenate([Jr, Jp * size], axis=2) * w[:, None, None]
        rows = np.repeat(np.stack([2 * ar, 2 * ar + 1], 1)[:, :, None], 6, 2)
        cols = np.repeat((ot[:, None] * 6 + np.arange(6))[:, None], 2, 1)
        Jm = coo_matrix((Jb.ravel(), (rows.ravel(), cols.ravel())), shape=(2 * N, 6 * T)).tocsc()
        g = Jm.T @ (e * w[:, None]).ravel()
        step = Rotation.from_matrix(R[1:] @ np.transpose(R[:-1], (0, 2, 1))).as_rotvec()
        acc = np.concatenate([(step[1:] - step[:-1]), D @ ctr / size], 1)
        S = np.array([lam_r] * 3 + [lam_t] * 3)
        rel = Rotation.from_matrix(R @ np.transpose(torso, (0, 2, 1))).as_rotvec()
        an = np.linalg.norm(rel, axis=1, keepdims=True)
        exc = rel * np.maximum(1 - np.radians(50) / np.maximum(an, 1e-6), 0)   # cou : 50 degrés libres
        grad = (D.T @ (acc * S)) + np.c_[0.6 * exc, np.zeros((T, 3))]
        A = Jm.T @ Jm + kron(D.T @ D, diags(S)) + diags(np.tile([0.1 + 0.02] * 3 + [0.05] * 3, T))
        x = -splu(A.tocsc()).solve(g + grad.ravel()).reshape(T, 6)
        n = np.linalg.norm(x[:, :3], axis=1, keepdims=True)
        x[:, :3] *= np.minimum(1, 0.35 / np.maximum(n, 1e-9))
        R = Rotation.from_rotvec(x[:, :3]).as_matrix() @ R
        ctr = ctr + x[:, 3:] * size
        if it > 18 and n.max() < 2e-3:
            break
    out = np.einsum("tij,kj->tki", R, Mc) + ctr[:, None]
    moved = np.linalg.norm(out - Z, axis=2).max(1)
    return out, int((moved > 0.35 * size).sum())


def _median_err(prob, x):
    r = prob.residuals(x)
    e = np.linalg.norm(r[:prob.n_rep].reshape(-1, 2), axis=1) / np.maximum(prob.ow, 1e-9)
    return float(np.median(e[prob.ow > 0.5]))


def optimize(X0, cams, poses, choices, fps, cfg=None, log=print, frames=None, max_iter=30):
    """X0 (T,133,3) : première estimation (triangulée, nettoyée, lissée). Retourne X affiné et
    des statistiques. frames : indices (base de temps commune) des lignes de X0."""
    cfg = cfg or {}
    T = X0.shape[0]
    frames = np.arange(T) if frames is None else np.asarray(frames)
    thr = _thresholds(cfg)
    out = X0.copy()
    stats = {}
    w_bone = cfg.get("bone_weight", 2000.0)

    # ---------------- corps
    joints = list(BODY_IDX)
    local = {g: i for i, g in enumerate(joints)}
    Xb, usable = _fill(X0[:, joints])
    if not usable[[local[INDEX[n]] for n in ("l_hip", "r_hip", "l_knee", "l_ankle", "r_knee", "r_ankle")]].all():
        log("  affinage global impossible (corps incomplet)")
        return X0, None
    legs = [np.linalg.norm(Xb[:, local[INDEX[f"{s}_hip"]]] - Xb[:, local[INDEX[f"{s}_knee"]]], axis=1)
            + np.linalg.norm(Xb[:, local[INDEX[f"{s}_knee"]]] - Xb[:, local[INDEX[f"{s}_ankle"]]], axis=1)
            for s in ("l", "r")]
    U = float(np.median(np.concatenate(legs)))          # unité : longueur de jambe
    obs = _observations(cams, poses, choices, frames, thr, joints)
    if obs is None:
        log("  affinage global impossible (pas d'observations)")
        return X0, None
    keep = usable[obs[1]]
    obs = tuple(o[keep] for o in obs)
    bones = [(local[a], local[b], w * w_bone / U) for a, b, w in _body_bones()
             if usable[local[a]] and usable[local[b]]]
    ia, ib = [b[0] for b in bones], [b[1] for b in bones]
    sm = _body_smooth()
    kacc = np.array([sm[g] * usable[local[g]] for g in joints]) * cfg.get("smooth_body", 2.0) / U
    cont = _contacts(Xb, fps, U, local)
    legs = []
    for s in ("l", "r"):
        leg = [local[INDEX[f"{s}_{n}"]] for n in ("hip", "knee", "ankle", "big_toe", "small_toe", "heel")]
        if usable[leg].all():
            legs.append(leg)
    # flexion minimale du genou : un genou tendu à `knee_min_deg` près s'écarte de la droite
    # hanche-cheville d'environ (cuisse x tibia / jambe) x angle = U/4 x angle
    k_min = U / 4 * np.radians(cfg.get("knee_min_deg", 2.0))
    knee_kw = dict(knees=legs, k_knee=cfg.get("knee_weight", 2000.0) / U, knee_min=k_min,
                   knee_tan=np.tan(np.radians(cfg.get("knee_side_deg", 30.0))))
    anchors = _hidden_arms(X0, U, fps, local) if cfg.get("hidden_arms", True) else []
    e0 = None
    for k in range(2):                         # longueurs d'os ré-estimées une fois
        L = np.median(np.linalg.norm(Xb[:, ia] - Xb[:, ib], axis=2), axis=0)
        if k == 1 and cfg.get("hidden_arms", True):
            anchors = anchors + _unseen_arms(Xb, obs, U, fps, local)
        prob = _Problem(T, len(joints), cams, obs, bones, L, kacc, contacts=cont,
                        k_contact=cfg.get("contact_weight", 2500.0) / U, anchors=anchors, **knee_kw)
        e0 = _median_err(prob, Xb.ravel()) if e0 is None else e0
        x, its = _solve(prob, Xb.ravel(), max_iter if k == 0 else max_iter // 3)
        Xb = x.reshape(T, len(joints), 3)
    e1 = _median_err(prob, Xb.ravel())
    sel = [g for g in joints if usable[local[g]]]
    out[:, sel] = Xb[:, [local[g] for g in sel]]
    lens = np.linalg.norm(Xb[:, ia] - Xb[:, ib], axis=2)
    kr = _knee_res(Xb, legs, k_min, knee_kw["knee_tan"]) if legs else np.zeros((T, 0, 2))
    hj = [INDEX[n] for n in HEAD]
    if all(usable[local[g]] for g in hj):
        Wh = np.zeros((len(cams), T, 5))
        for k, g in enumerate(hj):
            m = obs[1] == local[g]
            Wh[obs[2][m], obs[0][m], k] = obs[4][m]
        m = np.isin(obs[1], [local[g] for g in hj])
        pos = {local[g]: k for k, g in enumerate(hj)}
        ho = (obs[0][m], np.array([pos[j] for j in obs[1][m]]), obs[2][m], obs[3][m], obs[4][m])
        Wh = np.sort(Wh, axis=0)                  # un point n'est sûr que vu par deux caméras
        out[:, hj], n_head = rigid_head(out[:, hj], Wh[-2] + 0.15 * Wh[-1], fps, ho, cams, _torso(out))
        stats["head_fixed_frames"] = n_head
        if n_head:
            log(f"  tête : {n_head} image(s) mal orientée(s) corrigée(s)")
    stats["knees"] = dict(back_frames=int((kr[..., 0] < -0.002).sum()),
                          side_frames=int((np.abs(kr[..., 1]) > 0.002).sum()))
    stats["body"] = dict(observations=int(len(obs[0])), contacts=int(len(cont)), iterations=its,
                         reproj_before_px=e0, reproj_after_px=e1,
                         bone_cv=float(np.median(np.std(lens, 0) / np.mean(lens, 0))))
    log(f"  affinage global du corps : {len(obs[0])} points 2D, {len(cont)} appuis au sol ; "
        f"erreur médiane {e0:.1f} -> {e1:.1f} px")

    # ---------------- mains, accrochées aux poignets du corps
    for side, hidx in (("l", LHAND_IDX), ("r", RHAND_IDX)):
        joints = list(hidx)
        local = {g: i for i, g in enumerate(joints)}
        Xh, usable = _fill_hand(X0[:, joints], out, side)
        if usable.sum() < 10 or not usable[0]:
            continue
        obs = _observations(cams, poses, choices, frames, thr, joints)
        if obs is None:
            continue
        keep = usable[obs[1]]
        obs = tuple(o[keep] for o in obs)
        wrist = out[:, INDEX[f"{side}_wrist"]]
        Xh = Xh + (wrist - Xh[:, 0])[:, None, :]          # main posée sur le poignet du corps
        # main vue par une seule caméra : à plat, elle peut se retourner sans que l'image change ;
        # on la retient, doucement, près de la pose interpolée entre les images bien vues
        both = np.where(np.isfinite(X0[:, joints, 0]).mean(1) > 0.6)[0]
        held = []
        if len(both) >= 5 and len(both) < T:
            t = np.arange(T)
            k = np.searchsorted(both, t)
            far = np.minimum(np.abs(t - both[np.clip(k, 0, len(both) - 1)]),
                             np.abs(t - both[np.clip(k - 1, 0, len(both) - 1)]))
            wh = (cfg.get("hidden_hand", 40.0) / U * np.clip(far / (0.1 * fps), 0, 1))[:, None]
            held = [(j, Xh[:, j].copy(), wh) for j in range(1, len(joints)) if usable[j]]
        bones = [(local[a], local[b], w * w_bone / U) for a, b, w in _hand_bones(hidx)
                 if usable[local[a]] and usable[local[b]]]
        ia, ib = [b[0] for b in bones], [b[1] for b in bones]
        kacc = np.array([float(usable[local[g]]) for g in joints]) * 350.0 * cfg.get("smooth_hands", 8.0) / U
        e0 = None
        for k in range(2):
            L = np.median(np.linalg.norm(Xh[:, ia] - Xh[:, ib], axis=2), axis=0)
            prob = _Problem(T, len(joints), cams, obs, bones, L, kacc,
                            anchors=[(0, wrist, cfg.get("tie_weight", 3000.0) / U)] + held, rel_to=0)
            e0 = _median_err(prob, Xh.ravel()) if e0 is None else e0
            x, its = _solve(prob, Xh.ravel(), max_iter if k == 0 else max_iter // 3)
            Xh = x.reshape(T, len(joints), 3)
        e1 = _median_err(prob, Xh.ravel())
        sel = [g for g in joints if usable[local[g]]]
        out[:, sel] = Xh[:, [local[g] for g in sel]]
        stats[f"{side}_hand"] = dict(observations=int(len(obs[0])), iterations=its,
                                     reproj_before_px=e0, reproj_after_px=e1)
        log(f"  affinage global main {'gauche' if side == 'l' else 'droite'} : {len(obs[0])} points 2D ; "
            f"erreur médiane {e0:.1f} -> {e1:.1f} px")
    stats["unit_m"] = U
    return out, stats
