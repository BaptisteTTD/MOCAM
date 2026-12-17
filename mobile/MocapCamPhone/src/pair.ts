// Jumelage des téléphones en mode autonome (sans PC).
// Un téléphone « maître » ouvre un petit serveur TCP sur le Wi-Fi (ou son partage de connexion)
// et affiche un QR code ; les autres le scannent et deviennent ses « suiveurs ». Le maître décide
// de tout : REC, Stop, bip de synchro, blocage de l'exposition. Même protocole sur iPhone et
// Android : des messages JSON, un par ligne.
//
//   suiveur → maître : hello {token, name, device, platform, model}, ping {c}, status {recording, clip, battery}
//   maître → suiveur : welcome {name}, pong {c, s}, rec {take, at}, stop {}, lock {on}
//
// Horloges : le suiveur mesure l'écart entre son horloge et celle du maître (ping/pong, on garde
// l'aller-retour le plus court). « rec » donne l'heure de départ sur l'horloge du maître : chaque
// téléphone démarre à ce même instant, et les heures enregistrées dans les .json sont celles du
// maître, que MOCAM Studio compare directement.
import TcpSocket from 'react-native-tcp-socket'
import * as Network from 'expo-network'

export const PAIR_PORT = 47820
/** adresse du téléphone qui partage sa connexion : iPhone, puis Android */
const HOTSPOT_HOSTS = ['172.20.10.1', '192.168.43.1']

export interface PairInfo {
  hosts: string[]
  port: number
  token: string
  name: string
}

export type PairMsg = { t: string; [k: string]: any }

/** QR code affiché par un téléphone maître. */
export function parsePairQr(value: string): PairInfo | null {
  try {
    const d = JSON.parse(value)
    if (d && d.mocamPair && Array.isArray(d.hosts) && d.hosts.length && d.port && d.token) {
      return { hosts: d.hosts.map(String), port: Number(d.port), token: String(d.token), name: String(d.name ?? '') }
    }
  } catch {
    // pas un QR code de jumelage
  }
  return null
}

export function pairQrValue(p: PairInfo): string {
  return JSON.stringify({ mocamPair: 1, hosts: p.hosts, port: p.port, token: p.token, name: p.name })
}

type Sock = ReturnType<typeof TcpSocket.createConnection>

/** Découpe le flux TCP en messages JSON (un par ligne). */
function lineReader(onMsg: (m: PairMsg) => void) {
  let buf = ''
  return (data: unknown) => {
    buf += typeof data === 'string' ? data : (data as { toString(enc: string): string }).toString('utf8')
    let i: number
    while ((i = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, i).trim()
      buf = buf.slice(i + 1)
      if (!line) continue
      try {
        onMsg(JSON.parse(line))
      } catch {
        // ligne illisible : ignorée
      }
    }
    if (buf.length > 1e6) buf = ''
  }
}

function write(s: Sock, m: PairMsg) {
  try {
    s.write(JSON.stringify(m) + '\n', 'utf8')
  } catch {
    // connexion fermée
  }
}

export interface Follower {
  id: number
  name: string
  device: string
  platform: string
  model: string
  recording: boolean
  clip?: string
  battery?: number | null
  lastSeen: number
}

/** Téléphone maître : accepte les suiveurs et leur envoie les ordres. */
export class PairMaster {
  private server: ReturnType<typeof TcpSocket.createServer> | null = null
  private socks = new Map<number, Sock>()
  followers = new Map<number, Follower>()
  info: PairInfo | null = null
  private nextId = 1
  private timer: ReturnType<typeof setInterval> | null = null

  constructor(
    private name: string,
    private onChange: () => void,
  ) {}

  async start(): Promise<PairInfo> {
    const token = Array.from({ length: 10 }, () => Math.floor(Math.random() * 36).toString(36)).join('')
    let ip = ''
    try {
      ip = await Network.getIpAddressAsync()
    } catch {
      ip = ''
    }
    // téléphone maître qui partage sa connexion : son adresse sur ce réseau est souvent
    // inconnue de l'app ; les adresses habituelles d'un partage iPhone et Android sont ajoutées
    const hosts = [...new Set([ip, ...HOTSPOT_HOSTS].filter((h) => h && h !== '0.0.0.0' && h !== '127.0.0.1'))]
    const port = await new Promise<number>((resolve, reject) => {
      const tryPort = (p: number, left: number) => {
        const srv = TcpSocket.createServer({ noDelay: true, keepAlive: true }, (s) => this.accept(s, token))
        srv.once('error', (e) => {
          try {
            srv.close()
          } catch {
            // déjà fermé
          }
          if (left > 0) tryPort(p + 1, left - 1)
          else reject(e)
        })
        srv.listen({ port: p, host: '0.0.0.0' }, () => {
          this.server = srv
          resolve(p)
        })
      }
      tryPort(PAIR_PORT, 5)
    })
    this.info = { hosts, port, token, name: this.name }
    // suiveur silencieux depuis 8 s : considéré comme parti
    this.timer = setInterval(() => {
      const now = Date.now()
      for (const [id, f] of this.followers) {
        if (now - f.lastSeen > 8000) this.drop(id)
      }
    }, 2000)
    return this.info
  }

  private accept(s: Sock, token: string) {
    const id = this.nextId++
    let ok = false
    s.on(
      'data',
      lineReader((m) => {
        if (!ok) {
          if (m.t !== 'hello' || m.token !== token) {
            write(s, { t: 'refused' })
            s.destroy()
            return
          }
          ok = true
          this.socks.set(id, s)
          this.followers.set(id, {
            id,
            name: String(m.name ?? 'camera'),
            device: String(m.device ?? ''),
            platform: String(m.platform ?? ''),
            model: String(m.model ?? ''),
            recording: false,
            lastSeen: Date.now(),
          })
          write(s, { t: 'welcome', name: this.name })
          this.onChange()
          return
        }
        const f = this.followers.get(id)
        if (f) f.lastSeen = Date.now()
        if (m.t === 'ping') write(s, { t: 'pong', c: m.c, s: Date.now() })
        else if (m.t === 'status' && f) {
          f.recording = !!m.recording
          f.clip = m.clip
          f.battery = m.battery ?? null
          this.onChange()
        }
      }),
    )
    s.on('error', () => this.drop(id))
    s.on('close', () => this.drop(id))
  }

  private drop(id: number) {
    const s = this.socks.get(id)
    this.socks.delete(id)
    const had = this.followers.delete(id)
    try {
      s?.destroy()
    } catch {
      // déjà fermé
    }
    if (had) this.onChange()
  }

  send(m: PairMsg) {
    for (const s of this.socks.values()) write(s, m)
  }

  stop() {
    if (this.timer) clearInterval(this.timer)
    this.timer = null
    for (const id of [...this.socks.keys()]) this.drop(id)
    try {
      this.server?.close()
    } catch {
      // déjà fermé
    }
    this.server = null
  }
}

export type FollowerState = 'connecting' | 'connected' | 'error'

/** Téléphone suiveur : se connecte au maître, suit son horloge et ses ordres. */
export class PairFollower {
  private sock: Sock | null = null
  private closed = false
  private retry: ReturnType<typeof setTimeout> | null = null
  private pinger: ReturnType<typeof setInterval> | null = null
  private hostIdx = 0
  /** horloge du maître − horloge de ce téléphone (ms) */
  offset = 0
  private bestRtt = Infinity
  private samples: { rtt: number; off: number; at: number }[] = []
  synced = false

  constructor(
    private info: PairInfo,
    private hello: () => PairMsg,
    private onCommand: (m: PairMsg) => void,
    private onState: (s: FollowerState, detail?: string) => void,
  ) {}

  /** Heure du maître (ms) à partir de l'heure de ce téléphone, et l'inverse. */
  toMaster(local: number) {
    return local + this.offset
  }
  toLocal(master: number) {
    return master - this.offset
  }

  connect() {
    if (this.closed) return
    const host = this.info.hosts[this.hostIdx % this.info.hosts.length]
    this.onState('connecting', host)
    let opened = false
    const s = TcpSocket.createConnection({ host, port: this.info.port }, () => {
      opened = true
      clearTimeout(slow)
      s.setNoDelay(true)
      write(s, { ...this.hello(), t: 'hello', token: this.info.token })
    })
    this.sock = s
    // adresse injoignable : on passe à la suivante sans attendre le délai du système
    const slow = setTimeout(() => {
      if (!opened) lost('adresse injoignable')
    }, 3000)
    s.on(
      'data',
      lineReader((m) => {
        if (m.t === 'welcome') {
          this.onState('connected', String(m.name ?? ''))
          this.samples = []
          this.bestRtt = Infinity
          // rafale de mesures pour caler l'horloge tout de suite, puis une toutes les 2 s
          for (let i = 0; i < 8; i++) setTimeout(() => this.ping(), i * 120)
          if (this.pinger) clearInterval(this.pinger)
          this.pinger = setInterval(() => this.ping(), 2000)
        } else if (m.t === 'pong') {
          this.onPong(Number(m.c), Number(m.s))
        } else if (m.t === 'refused') {
          this.onState('error', 'refusé')
        } else {
          this.onCommand(m)
        }
      }),
    )
    const lost = (detail: string) => {
      if (this.sock !== s) return
      this.sock = null
      clearTimeout(slow)
      try {
        s.destroy()
      } catch {
        // déjà fermé
      }
      if (this.pinger) clearInterval(this.pinger)
      this.pinger = null
      if (this.closed) return
      if (!opened) this.hostIdx++
      this.onState('error', detail)
      this.retry = setTimeout(() => this.connect(), opened ? 2000 : 300)
    }
    s.on('error', (e: any) => lost(String(e?.message ?? e)))
    s.on('close', () => lost('connexion perdue'))
  }

  private ping() {
    if (this.sock) write(this.sock, { t: 'ping', c: Date.now() })
  }

  private onPong(c: number, srv: number) {
    const now = Date.now()
    const rtt = now - c
    if (!(rtt >= 0) || rtt > 2000) return
    const off = srv - (c + rtt / 2)
    this.samples.push({ rtt, off, at: now })
    // les 30 dernières mesures ; on garde celle à l'aller-retour le plus court (la plus juste)
    this.samples = this.samples.filter((x) => now - x.at < 60000).slice(-30)
    const best = this.samples.reduce((a, b) => (b.rtt < a.rtt ? b : a))
    this.bestRtt = best.rtt
    this.offset = best.off
    this.synced = this.samples.length >= 3
  }

  get rtt() {
    return this.bestRtt
  }

  send(m: PairMsg) {
    if (this.sock) write(this.sock, m)
  }

  close() {
    this.closed = true
    if (this.retry) clearTimeout(this.retry)
    if (this.pinger) clearInterval(this.pinger)
    try {
      this.sock?.destroy()
    } catch {
      // déjà fermé
    }
    this.sock = null
  }
}
