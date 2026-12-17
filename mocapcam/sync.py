"""Synchronisation des caméras par l'audio (clap de mains au début de la prise)."""
import numpy as np


def _onset_envelope(audio, sr, env_sr=1000):
    """Enveloppe d'attaque : met en évidence les sons brefs (clap)."""
    hop = sr // env_sr
    n = len(audio) // hop
    if n < 10:
        return np.zeros(1)
    frames = np.abs(audio[: n * hop]).reshape(n, hop).max(axis=1)
    loud = np.log1p(frames * 100.0)
    onset = np.maximum(np.diff(loud, prepend=loud[0]), 0.0)
    return onset - onset.mean()


def audio_delay(audio_ref, audio_other, sr=16000, max_lag_s=20.0, env_sr=1000):
    """Retourne (d, confiance) tel qu'un son au temps t dans la vidéo de
    référence apparaisse au temps t + d dans l'autre vidéo."""
    a = _onset_envelope(audio_ref, sr, env_sr)
    b = _onset_envelope(audio_other, sr, env_sr)
    if a.size < 10 or b.size < 10:
        return 0.0, 0.0
    n = 1 << int(np.ceil(np.log2(a.size + b.size)))
    corr = np.fft.irfft(np.conj(np.fft.rfft(a, n)) * np.fft.rfft(b, n), n)
    max_lag = min(int(max_lag_s * env_sr), n // 2 - 1, max(a.size, b.size))
    lags = np.concatenate([np.arange(0, max_lag + 1), np.arange(-max_lag, 0)])
    vals = np.concatenate([corr[: max_lag + 1], corr[n - max_lag:]])
    k = int(np.argmax(vals))
    best = vals[k]
    # confiance : pic principal vs second pic éloigné de plus de 50 ms
    mask = np.abs(lags - lags[k]) > 0.05 * env_sr
    second = vals[mask].max() if mask.any() else 0.0
    conf = float(best / (second + 1e-9)) if best > 0 else 0.0
    # affinage sous-échantillon (parabole)
    d = float(lags[k])
    if 0 < k < len(vals) - 1:
        y0, y1, y2 = vals[k - 1], vals[k], vals[k + 1]
        den = (y0 - 2 * y1 + y2)
        if abs(den) > 1e-12:
            d += 0.5 * (y0 - y2) / den
    return float(d / env_sr), float(conf)


def ambient_delay(audio_ref, audio_other, prior=0.0, window=0.5, sr=16000):
    """Décalage d'après tout le son de la pièce (voix, pas, chocs) entendu par deux téléphones,
    cherché seulement à +/- window s du décalage donné par leurs horloges (prior).
    Corrélation à phase seule (GCC-PHAT) : insensible au volume et au timbre des micros.
    Retourne (d, fiable) ; fiable si le pic est net, ou confirmé par les attaques sonores."""
    if min(audio_ref.size, audio_other.size) < sr or not (np.any(audio_ref) and np.any(audio_other)):
        return float(prior), False

    def peak(a, b, rate, phat):
        n = 1 << int(np.ceil(np.log2(a.size + b.size + window * rate * 2)))
        S = np.conj(np.fft.rfft(a, n)) * np.fft.rfft(b, n)
        if phat:
            f = np.fft.rfftfreq(n, 1.0 / rate)
            S = np.where((f > 200) & (f < 6000), S / (np.abs(S) + 1e-9), 0.0)
        c = np.fft.irfft(S, n)
        lags = np.arange(int((prior - window) * rate), int((prior + window) * rate) + 1)
        v = c[lags % n]
        k = int(np.argmax(v))
        far = v[np.abs(lags - lags[k]) > 0.03 * rate]
        return lags[k] / rate, float(v[k] / (far.max() + 1e-12)), float(v[k] / (v.std() + 1e-12))

    d, ratio, sigma = peak(audio_ref, audio_other, sr, True)
    d_onset, _, _ = peak(_onset_envelope(audio_ref, sr), _onset_envelope(audio_other, sr), 1000, False)
    # au bord de la zone de recherche : ce n'est pas un vrai maximum
    inside = abs(d - prior) < window - 0.02
    ok = inside and ((sigma >= 7.0 and ratio >= 1.5) or abs(d - d_onset) <= 0.03)
    return float(d), bool(ok)


# ----------------------------------------------------------------------------- chirp
# Signal sonore joué par MOCAM Studio (haut-parleurs du PC) juste après le départ
# de l'enregistrement. Le même signal est généré dans l'interface (Web Audio).
CHIRP = dict(f0=1500.0, f1=6000.0, dur=0.30)


def chirp_signal(sr, f0=CHIRP["f0"], f1=CHIRP["f1"], dur=CHIRP["dur"]):
    t = np.arange(int(dur * sr)) / sr
    k = (f1 - f0) / dur
    s = np.sin(2 * np.pi * (f0 * t + 0.5 * k * t * t))
    return (s * np.hanning(len(t))).astype(np.float32)


def find_chirp(audio, sr=16000, search=None):
    """Position (s) du début du chirp dans la piste audio, et confiance
    (pic / bruit de corrélation). search = (début, fin) en secondes pour limiter la recherche."""
    if audio.size < sr // 2:
        return None, 0.0
    off = 0
    if search is not None:
        a, b = max(0, int(search[0] * sr)), min(audio.size, int(search[1] * sr))
        if b - a < sr // 2:
            return None, 0.0
        audio, off = audio[a:b], a
    tpl = chirp_signal(sr)
    n = 1 << int(np.ceil(np.log2(audio.size + tpl.size)))
    corr = np.fft.irfft(np.fft.rfft(audio, n) * np.conj(np.fft.rfft(tpl, n)), n)[: audio.size - tpl.size + 1]
    # normalisation par l'énergie locale (insensible au volume)
    e2 = np.convolve(audio.astype(np.float64) ** 2, np.ones(tpl.size), "valid")
    # plancher d'énergie : un passage de silence numérique (début de fichier sur certains
    # téléphones) ne doit pas créer de faux pic par division par ~0
    floor = 0.05 * np.median(e2[e2 > 0]) if np.any(e2 > 0) else 1.0
    e = np.sqrt(np.maximum(e2, floor)) + 1e-9
    c = np.abs(corr) / e / np.sqrt(np.sum(tpl.astype(np.float64) ** 2))
    k = int(np.argmax(c))
    noise = np.median(c) + 1e-9
    conf = float(c[k] / noise)
    t = float(k)
    if 0 < k < c.size - 1:
        y0, y1, y2 = c[k - 1], c[k], c[k + 1]
        den = y0 - 2 * y1 + y2
        if abs(den) > 1e-12:
            t += 0.5 * (y0 - y2) / den
    return (t + off) / sr, conf


def find_chirps(audio, sr=16000, max_n=4, min_conf=12.0, min_sep=1.0):
    """Tous les bips de la piste (plusieurs par prise : départ et arrêt), triés par temps."""
    if audio.size < sr // 2:
        return []
    tpl = chirp_signal(sr)
    n = 1 << int(np.ceil(np.log2(audio.size + tpl.size)))
    corr = np.fft.irfft(np.fft.rfft(audio, n) * np.conj(np.fft.rfft(tpl, n)), n)[: audio.size - tpl.size + 1]
    e2 = np.convolve(audio.astype(np.float64) ** 2, np.ones(tpl.size), "valid")
    floor = 0.05 * np.median(e2[e2 > 0]) if np.any(e2 > 0) else 1.0
    c = np.abs(corr) / (np.sqrt(np.maximum(e2, floor)) + 1e-9) / np.sqrt(np.sum(tpl.astype(np.float64) ** 2))
    noise = np.median(c) + 1e-9
    out = []
    c2 = c.copy()
    for _ in range(max_n):
        k = int(np.argmax(c2))
        conf = float(c2[k] / noise)
        if conf < min_conf:
            break
        t = float(k)
        if 0 < k < c.size - 1:
            y0, y1, y2 = c[k - 1], c[k], c[k + 1]
            den = y0 - 2 * y1 + y2
            if abs(den) > 1e-12:
                t += 0.5 * (y0 - y2) / den
        out.append((t / sr, conf))
        a, b = max(0, k - int(min_sep * sr)), min(c2.size, k + int(min_sep * sr))
        c2[a:b] = 0
    return sorted(out)


def match_chirps(peaks, offsets_s, tol=0.08):
    """Associe les bips trouvés dans une piste aux bips joués par le PC (écarts connus
    offsets_s, en s, par rapport au premier). Renvoie {indice du bip: temps dans la piste}."""
    best = {}
    best_score = -1.0
    for t, _ in peaks:
        for k0, d0 in enumerate(offsets_s):
            o = t - d0                       # instant du 1er bip dans cette piste
            m, score = {}, 0.0
            for k, dk in enumerate(offsets_s):
                cand = [(abs(pt - (o + dk)), pt, pc) for pt, pc in peaks if abs(pt - (o + dk)) < tol]
                if cand:
                    _, pt, pc = min(cand)
                    m[k] = pt
                    score += 1000 + pc
            if score > best_score:
                best, best_score = m, score
    return best


def find_expected_chirps(audio, expected_s, window=0.6, tol=0.03, min_conf=12.0, sure_conf=60.0):
    """Bips du PC cherchés seulement autour de l'instant attendu (expected_s, d'après les
    horloges). Le détecteur réagit aussi aux voix et aux chocs (confiance 15 à 100) : un bip
    n'est cru que si un autre bip tombe au bon écart, ou s'il est très net à lui seul.
    Renvoie {indice du bip: temps dans la piste}."""
    hits = {}
    for k, e in enumerate(expected_s):
        t, conf = find_chirp(audio, search=(e - window, e + window + CHIRP["dur"]))
        if t is not None and conf >= min_conf and abs(t - e) <= window:
            hits[k] = (t, conf)
    good = {}
    for k, (t, conf) in hits.items():
        paired = any(j != k and abs((t - u) - (expected_s[k] - expected_s[j])) <= tol
                     for j, (u, _) in hits.items())
        if paired or conf >= sure_conf:
            good[k] = t
    return good


def align_chirp_sets(ref, other, prior=None, window=None, tol=0.03):
    """Mode autonome : bips joués par un téléphone, à des instants inconnus. Les écarts entre
    bips sont les mêmes dans toutes les pistes : on cherche le décalage d qui superpose le plus
    de bips (un son à t dans ref est à t + d dans other). prior/window : décalage approximatif
    donné par les horloges des téléphones, pour écarter les faux appariements.
    Renvoie (d, nombre de bips appariés, dérive en s entre le premier et le dernier) ou None."""
    if not ref or not other:
        return None
    best, best_score = None, -1.0
    for a, _ in ref:
        for b, _ in other:
            d0 = b - a
            if prior is not None and window is not None and abs(d0 - prior) > window:
                continue
            pairs, score = [], 0.0
            for ta, ca in ref:
                cand = [(abs(tb - ta - d0), tb, cb) for tb, cb in other if abs(tb - ta - d0) < tol]
                if cand:
                    _, tb, cb = min(cand)
                    pairs.append((ta, tb))
                    score += 1000 + min(ca, cb)
            if score > best_score:
                best, best_score = pairs, score
    if not best:
        return None
    diffs = [tb - ta for ta, tb in best]
    drift = diffs[-1] - diffs[0] if len(diffs) > 1 else None
    return float(np.mean(diffs)), len(best), drift
