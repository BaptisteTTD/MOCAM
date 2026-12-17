// Mode autonome : le téléphone filme sans MOCAM Studio et garde ses vidéos.
// Chaque vidéo est rangée dans Documents/MOCAM/ avec un fichier .json (caméra, heure de
// départ, objectif…). MOCAM Studio les reçoit ensuite par le Wi-Fi (bouton « Envoyer » une fois
// connecté) ou les importe depuis des fichiers (onglet Prises), et regroupe en une prise les
// vidéos filmées en même temps par plusieurs téléphones.
// La synchro se fait au son : un téléphone joue le bip de synchro (le même signal que le PC),
// que tous les autres entendent et enregistrent.
import { Directory, File, Paths } from 'expo-file-system'
import { createAudioPlayer, setAudioModeAsync, type AudioPlayer } from 'expo-audio'

export interface LocalClip {
  /** nom du fichier sans extension : <caméra>_AAAAMMJJ-HHMMSS */
  id: string
  video: File
  meta: ClipMeta
}

export interface ClipMeta {
  app: 'MOCAM'
  version: string
  cam: string
  device: string
  clip: string
  platform: string
  model: string
  os: string
  /** début de l'enregistrement, horloge du téléphone (ms depuis 1970) */
  started_at_ms: number
  called_at_ms?: number
  duration_s?: number
  size?: number
  fps?: number | null
  resolution?: { width: number; height: number } | null
  lens?: string
  zoom?: number
  fov?: number
  locked?: boolean
  /** instants (ms, horloge du téléphone) où CE téléphone a joué le bip */
  beeps_ms?: number[]
  /** déjà envoyée à MOCAM Studio */
  sent?: boolean
  /** même valeur pour les vidéos d'une même prise filmée par des téléphones jumelés */
  group?: string
  /** rôle dans le jumelage : 'maître' ou 'suiveur' */
  paired?: string
  /** horloge des heures notées : 'maître' (suiveur jumelé) ou 'téléphone' */
  clock?: string
  /** suiveur : horloge du maître − horloge de ce téléphone, au départ (ms) */
  clock_offset_ms?: number
}

export function clipsDir(): Directory {
  const d = new Directory(Paths.document, 'MOCAM')
  if (!d.exists) d.create({ intermediates: true, idempotent: true })
  return d
}

function pad(n: number, w = 2) {
  return String(n).padStart(w, '0')
}

/** <caméra>_AAAAMMJJ-HHMMSS (heure locale du téléphone) */
export function clipId(cam: string, at: number): string {
  const d = new Date(at)
  const base = `${cam}_${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`
  let id = base
  for (let n = 2; new File(clipsDir(), `${id}.mp4`).exists; n++) id = `${base}_${n}`
  return id
}

/** Range la vidéo enregistrée (fichier temporaire de la caméra) et écrit son .json. */
export function saveClip(tmpPath: string, meta: ClipMeta): LocalClip {
  const dir = clipsDir()
  const src = new File(tmpPath.startsWith('file://') ? tmpPath : `file://${tmpPath}`)
  const video = new File(dir, `${meta.clip}.mp4`)
  try {
    src.moveSync(video)
  } catch {
    src.copySync(video)
    try {
      src.delete()
    } catch {
      // pas grave
    }
  }
  try {
    meta.size = video.size
  } catch {
    // inconnue
  }
  writeMeta(meta)
  return { id: meta.clip, video, meta }
}

export function writeMeta(meta: ClipMeta) {
  const f = new File(clipsDir(), `${meta.clip}.json`)
  if (!f.exists) f.create()
  f.writeSync(JSON.stringify(meta, null, 2))
}

/** Vidéos gardées sur le téléphone, les plus récentes d'abord. */
export function listClips(): LocalClip[] {
  const out: LocalClip[] = []
  let items: (Directory | File)[] = []
  try {
    items = clipsDir().list()
  } catch {
    return out
  }
  for (const it of items) {
    if (!(it instanceof File) || !/\.(mp4|mov)$/i.test(it.name)) continue
    const id = it.name.replace(/\.(mp4|mov)$/i, '')
    let meta: ClipMeta | null = null
    try {
      const j = new File(clipsDir(), `${id}.json`)
      if (j.exists) meta = JSON.parse(j.textSync())
    } catch {
      meta = null
    }
    if (!meta) {
      meta = {
        app: 'MOCAM', version: '', cam: id.replace(/_\d{8}-\d{6}(_\d+)?$/, ''), device: '', clip: id,
        platform: '', model: '', os: '', started_at_ms: it.modificationTime ?? 0,
      }
    }
    out.push({ id, video: it, meta })
  }
  return out.sort((a, b) => b.meta.started_at_ms - a.meta.started_at_ms)
}

export function deleteClip(c: LocalClip) {
  for (const f of [c.video, new File(clipsDir(), `${c.id}.json`)]) {
    try {
      if (f.exists) f.delete()
    } catch {
      // déjà supprimé
    }
  }
}

// ---------------------------------------------------------------------------- bip de synchro

/** Même signal que MOCAM Studio (mocapcam/sync.py, CHIRP) : balayage 1500 → 6000 Hz en 0,3 s,
 *  fenêtre de Hann. Le Studio le retrouve dans le son de chaque vidéo, à la milliseconde près. */
export const CHIRP = { f0: 1500, f1: 6000, dur: 0.3 }

function chirpWav(sr = 48000): Uint8Array {
  const pre = Math.round(0.05 * sr)
  const n = Math.round(CHIRP.dur * sr)
  const total = pre + n + pre
  const buf = new ArrayBuffer(44 + total * 2)
  const v = new DataView(buf)
  const str = (o: number, s: string) => {
    for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i))
  }
  str(0, 'RIFF')
  v.setUint32(4, 36 + total * 2, true)
  str(8, 'WAVE')
  str(12, 'fmt ')
  v.setUint32(16, 16, true)
  v.setUint16(20, 1, true)
  v.setUint16(22, 1, true)
  v.setUint32(24, sr, true)
  v.setUint32(28, sr * 2, true)
  v.setUint16(32, 2, true)
  v.setUint16(34, 16, true)
  str(36, 'data')
  v.setUint32(40, total * 2, true)
  const k = (CHIRP.f1 - CHIRP.f0) / CHIRP.dur
  for (let i = 0; i < n; i++) {
    const t = i / sr
    // même phase que scipy/numpy : sin(2π (f0 t + k t² / 2)) × Hann
    const s = Math.sin(2 * Math.PI * (CHIRP.f0 * t + 0.5 * k * t * t)) * (0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (n - 1)))
    v.setInt16(44 + (pre + i) * 2, Math.round(s * 0.95 * 32767), true)
  }
  return new Uint8Array(buf)
}

let player: AudioPlayer | null = null

/** Prépare le bip (à appeler à l'ouverture du mode autonome, avant de filmer). */
export async function prepareBeep() {
  try {
    await setAudioModeAsync({
      playsInSilentMode: true,
      allowsRecording: true,
      interruptionMode: 'mixWithOthers',
      shouldPlayInBackground: false,
      shouldRouteThroughEarpiece: false,
    })
  } catch {
    // réglage du son refusé : le bip peut quand même sortir
  }
  if (player) return
  const f = new File(Paths.cache, 'mocam_bip.wav')
  if (!f.exists) {
    f.create()
    f.writeSync(chirpWav())
  }
  player = createAudioPlayer({ uri: f.uri })
  player.volume = 1
}

/** Joue le bip ; renvoie l'heure (ms) du téléphone. */
export async function playBeep(): Promise<number> {
  if (!player) await prepareBeep()
  const p = player!
  try {
    await p.seekTo(0)
  } catch {
    // premier bip
  }
  p.play()
  return Date.now()
}

export function releaseBeep() {
  try {
    player?.remove()
  } catch {
    // déjà libéré
  }
  player = null
}
