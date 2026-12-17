import { StatusBar } from 'expo-status-bar'
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ActivityIndicator,
  Image as RNImage,
  Linking,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  useWindowDimensions,
  Text,
  TextInput,
  View,
  type LayoutChangeEvent,
} from 'react-native'
import { useKeepAwake } from 'expo-keep-awake'
import * as ScreenOrientation from 'expo-screen-orientation'
import { SafeAreaProvider, useSafeAreaInsets } from 'react-native-safe-area-context'
import { createSynchronizable, scheduleOnRN } from 'react-native-worklets'
import * as Battery from 'expo-battery'
import * as Sharing from 'expo-sharing'
import { File, Paths, UploadType } from 'expo-file-system'
import {
  Camera,
  CommonDynamicRanges,
  CommonResolutions,
  isScannedCode,
  useCameraDevice,
  useCameraDevices,
  useCameraPermission,
  useMicrophonePermission,
  useFrameOutput,
  HybridFrameConverter,
  useObjectOutput,
  usePhotoOutput,
  useVideoOutput,
  type CameraRef,
  type CameraSessionConfig,
  type Constraint,
  type Recorder,
  type ScannedObject,
  type ScannedObjectType,
} from 'react-native-vision-camera'
import { PairFollower, PairMaster, pairQrValue, parsePairQr, type Follower, type FollowerState, type PairInfo, type PairMsg } from './src/pair'
import qrcode from 'qrcode-generator'
import { parseQr, StudioClient, type ConnectInfo, type ConnState, type StudioCommand } from './src/studio'
import { decodeQr } from './src/qr'
import { num, t, tStudio } from './src/i18n'
import type { Image } from 'react-native-nitro-image'
import {
  clipId,
  deleteClip,
  listClips,
  playBeep,
  prepareBeep,
  releaseBeep,
  saveClip,
  writeMeta,
  type ClipMeta,
  type LocalClip,
} from './src/standalone'
import {
  addPending,
  cleanName,
  getDeviceId,
  getPending,
  loadSettings,
  removePending,
  saveSettings,
  type Settings,
} from './src/settings'

const APP_VERSION = '1.11.0'

// Erreurs hors affichage (minuteries, callbacks natifs) : on les montre à l'écran
// au lieu de laisser l'app se fermer.
const errorListeners = new Set<(e: Error) => void>()
const g = globalThis as any
if (g.ErrorUtils?.setGlobalHandler) {
  g.ErrorUtils.setGlobalHandler((e: Error) => {
    if (errorListeners.size === 0) console.error(e)
    errorListeners.forEach((l) => l(e))
  })
}
const QR_TYPES: ScannedObjectType[] = ['qr']
/** Dernière version de MOCAM Studio.exe (page Releases du dépôt GitHub). */
const STUDIO_DOWNLOAD_URL = 'https://github.com/BaptisteTTD/MOCAM/releases/latest'

// ============================================================================ App

export default function App() {
  // corps : paysage ; le mode Visage passe en portrait (voir CaptureScreen)
  useEffect(() => {
    void ScreenOrientation.lockAsync(ScreenOrientation.OrientationLock.LANDSCAPE).catch(() => {})
  }, [])
  return (
    <SafeAreaProvider>
      <ErrorBoundary>
        <AppInner />
      </ErrorBoundary>
    </SafeAreaProvider>
  )
}

/** Affiche l'erreur à l'écran au lieu de fermer l'app (plus simple à diagnostiquer). */
class ErrorBoundary extends React.Component<{ children: React.ReactNode }, { error: Error | null }> {
  state = { error: null as Error | null }
  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  render() {
    if (this.state.error) {
      return (
        <View style={styles.center}>
          <StatusBar hidden />
          <Text style={styles.title}>{t('MOCAM a rencontré une erreur', 'MOCAM ran into an error')}</Text>
          <Text style={[styles.text, { fontSize: 13 }]} selectable>
            {String(this.state.error?.message ?? this.state.error)}
          </Text>
          <Text style={styles.small}>{t("Faites une capture d'écran de ce message pour le diagnostic.", 'Take a screenshot of this message for troubleshooting.')}</Text>
          <Btn label={t('Réessayer', 'Try again')} onPress={() => this.setState({ error: null })} />
        </View>
      )
    }
    return this.props.children
  }
}

function AppInner() {
  const [settings, setSettings] = useState<Settings>(() => loadSettings())
  const [info, setInfo] = useState<ConnectInfo | null>(null)
  // mode autonome : filmer sans MOCAM Studio, vidéos gardées sur le téléphone
  const [solo, setSolo] = useState(false)
  // QR code d'un téléphone maître scanné : ce téléphone le suit
  const [pairJoin, setPairJoin] = useState<PairInfo | null>(null)
  const cam = useCameraPermission()
  const mic = useMicrophonePermission()

  const updateSettings = useCallback((s: Settings) => {
    setSettings(s)
    // vidéos en attente et identifiant du téléphone : tenus à jour sur le disque seulement
    const disk = loadSettings()
    saveSettings({ ...s, pending: disk.pending, deviceId: disk.deviceId ?? s.deviceId })
  }, [])

  if (!cam.hasPermission || !mic.hasPermission) {
    return (
      <View style={styles.center}>
        <StatusBar hidden />
        <RNImage source={require('./assets/logo-mocam.png')} style={styles.logo} resizeMode="contain" accessibilityLabel="MOCAM" />
        <Text style={styles.text}>{t("L'app a besoin de la caméra et du micro (le son sert à synchroniser les téléphones).", 'The app needs the camera and the microphone (sound is used to sync the phones).')}</Text>
        <Btn
          label={t('Autoriser', 'Allow')}
          onPress={async () => {
            if (!cam.hasPermission) await cam.requestPermission()
            if (!mic.hasPermission) await mic.requestPermission()
          }}
        />
      </View>
    )
  }

  if (info == null && !solo) {
    return (
      <ConnectScreen
        settings={settings}
        onSettings={updateSettings}
        onConnect={(i, raw) => {
          updateSettings({ ...settings, lastQr: raw })
          setInfo(i)
        }}
        onStandalone={() => setSolo(true)}
        onPair={(p) => {
          setPairJoin(p)
          setSolo(true)
        }}
      />
    )
  }
  return (
    <CaptureScreen
      info={info}
      pairJoin={solo ? pairJoin : null}
      settings={settings}
      onSettings={updateSettings}
      onDisconnect={() => {
        setInfo(null)
        setSolo(false)
        setPairJoin(null)
      }}
    />
  )
}

// ============================================================================ Connexion

function ConnectScreen({
  settings,
  onSettings,
  onConnect,
  onStandalone,
  onPair,
}: {
  settings: Settings
  onSettings: (s: Settings) => void
  onConnect: (i: ConnectInfo, raw: string) => void
  onStandalone: () => void
  onPair: (p: PairInfo) => void
}) {
  const [scanning, setScanning] = useState(true)
  const [bad, setBad] = useState(false)
  const done = useRef(false)

  const onCode = useCallback(
    (value: string) => {
      if (done.current) return
      const p = parsePairQr(value)
      if (p) {
        // QR code d'un téléphone maître (mode autonome jumelé)
        done.current = true
        setScanning(false)
        onPair(p)
        return
      }
      const i = parseQr(value)
      if (i && i.token) {
        done.current = true
        setScanning(false)
        onConnect(i, value)
      } else {
        setBad(true)
      }
    },
    [onConnect, onPair],
  )
  const lastInfo = settings.lastQr ? parseQr(settings.lastQr) : null

  return (
    <View style={styles.row}>
      <StatusBar hidden />
      <View style={styles.scanBox}>
        {scanning ? (
          Platform.OS === 'ios' ? <IosQrScanner onCode={onCode} /> : <SnapshotQrScanner onCode={onCode} />
        ) : null}
        <View style={styles.scanFrame} pointerEvents="none" />
        <Text style={styles.scanHint}>
          {bad
            ? t("Ce n'est pas un QR code de MOCAM Studio", "This isn't a MOCAM Studio QR code")
            : t(
                'Visez le QR code de MOCAM Studio sur le PC, ou celui du téléphone maître (mode autonome)',
                'Aim at the MOCAM Studio QR code on the PC, or at the lead phone’s one (standalone mode)',
              )}
        </Text>
      </View>
      <ScrollView style={{ flex: 2 }} contentContainerStyle={styles.sideContent}>
        <RNImage source={require('./assets/logo-mocam.png')} style={styles.logo} resizeMode="contain" accessibilityLabel="MOCAM" />
        <Text style={styles.label}>{t('Nom de cette caméra', 'Name of this camera')}</Text>
        <TextInput
          style={styles.input}
          value={settings.name}
          autoCapitalize="none"
          autoCorrect={false}
          onChangeText={(t) => onSettings({ ...settings, name: t })}
          onEndEditing={() => onSettings({ ...settings, name: cleanName(settings.name) })}
        />
        <Text style={styles.small}>{t('Il donne son nom à la vidéo : iphone, poco…', 'It names the video: iphone, poco…')}</Text>
        <Pressable accessibilityRole="link" onPress={() => void Linking.openURL(STUDIO_DOWNLOAD_URL)} hitSlop={8}>
          <Text style={styles.link}>{t('Télécharger MOCAM Studio pour le PC (Windows)', 'Download MOCAM Studio for the PC (Windows)')}</Text>
        </Pressable>
        <Text style={[styles.small, { marginTop: 18, color: '#aab' }]}>
          {t(
            "Le téléphone et le PC doivent être sur le même Wi-Fi. Sans Wi-Fi, activez le partage de connexion d'un des téléphones et connectez-y le PC : ce téléphone peut filmer lui aussi.",
            "The phone and the PC must be on the same Wi-Fi. Without Wi-Fi, turn on one phone's hotspot and connect the PC to it: that phone can shoot too.",
          )}
        </Text>
        {lastInfo ? (
          <Btn
            label={t('Reprendre la dernière connexion', 'Resume the last connection')}
            onPress={() => {
              done.current = true
              onConnect(lastInfo, settings.lastQr!)
            }}
          />
        ) : null}
        <Btn
          label={t('Mode autonome (sans PC)', 'Standalone mode (no PC)')}
          onPress={() => {
            done.current = true
            setScanning(false)
            onStandalone()
          }}
        />
        <Text style={styles.small}>
          {t(
            'Chaque téléphone filme seul et garde ses vidéos ; vous les envoyez ensuite à MOCAM Studio.',
            'Each phone films on its own and keeps its videos; you send them to MOCAM Studio afterwards.',
          )}
        </Text>
      </ScrollView>
    </View>
  )
}

/** iPhone : lecteur de codes natif de VisionCamera. */
function IosQrScanner({ onCode }: { onCode: (v: string) => void }) {
  const onScanned = useCallback(
    (objects: ScannedObject[]) => {
      for (const o of objects) {
        if (isScannedCode(o) && o.value) onCode(o.value)
      }
    },
    [onCode],
  )
  const objectOutput = useObjectOutput({ types: QR_TYPES, onObjectsScanned: onScanned })
  return <Camera style={StyleSheet.absoluteFill} device="back" isActive outputs={[objectOutput]} />
}

/** Android : VisionCamera n'y a pas de lecteur de codes, on décode les images de l'aperçu. */
function SnapshotQrScanner({ onCode }: { onCode: (v: string) => void }) {
  const ref = useRef<CameraRef>(null)
  const [ready, setReady] = useState(false)
  const onCodeRef = useRef(onCode)
  onCodeRef.current = onCode
  useEffect(() => {
    if (!ready) return
    let alive = true
    const loop = async () => {
      while (alive) {
        try {
          const cam = ref.current
          if (cam) {
            let img = await cam.takeSnapshot()
            const scale = 800 / Math.max(img.width, img.height)
            if (scale < 1) img = await img.resizeAsync(Math.round(img.width * scale), Math.round(img.height * scale))
            const raw = await img.toRawPixelDataAsync()
            const value = decodeQr(raw)
            if (value && alive) onCodeRef.current(value)
          }
        } catch {
          // aperçu pas encore prêt
        }
        await new Promise((r) => setTimeout(r, 200))
      }
    }
    void loop()
    return () => {
      alive = false
    }
  }, [ready])
  return (
    <Camera
      ref={ref}
      style={StyleSheet.absoluteFill}
      device="back"
      isActive
      onPreviewStarted={() => setReady(true)}
    />
  )
}

// ============================================================================ Capture

interface CamStatus {
  fps?: number
  stabilization?: string
  binned?: boolean
}

function CaptureScreen({
  info,
  settings,
  onSettings,
  onDisconnect,
  pairJoin,
}: {
  /** null : mode autonome (pas de PC) */
  info: ConnectInfo | null
  /** mode autonome : téléphone maître à suivre (son QR code a été scanné) */
  pairJoin?: PairInfo | null
  settings: Settings
  onSettings: (s: Settings) => void
  onDisconnect: () => void
}) {
  useKeepAwake()
  const solo = info == null
  // Objectif principal (×1) seul : sur iPhone, la caméra « par défaut » peut être une
  // caméra virtuelle (LiDAR + grand-angle, double…), qu'on évite.
  const defaultBack = useCameraDevice('back')
  const allDevices = useCameraDevices()
  // champ de vision, en équivalent zoom de l'objectif principal : de ×1 (objectif principal,
  // sans zoom) à ×0,5 environ (ultra grand-angle). On ne fait qu'élargir, jamais zoomer :
  // ×1 est le plus serré. Choisi sur le téléphone ou depuis Studio.
  const [fov, setFov] = useState(1)
  // caméra avant : capture faciale (onglet Visage de MOCAM Studio)
  const [facing, setFacing] = useState<'back' | 'front'>('back')
  // mode Visage (caméra avant) : l'écran passe en portrait, la vidéo est verticale et à l'endroit
  const faceMode = facing === 'front'
  // barres du système (boutons de navigation Android, encoche) : l'interface reste au-dessus
  const insets = useSafeAreaInsets()
  const faceModeRef = useRef(faceMode)
  faceModeRef.current = faceMode
  useEffect(() => {
    const lock = faceMode ? ScreenOrientation.OrientationLock.PORTRAIT_UP : ScreenOrientation.OrientationLock.LANDSCAPE
    void ScreenOrientation.lockAsync(lock).catch(() => {})
  }, [faceMode])
  useEffect(() => () => {
    void ScreenOrientation.lockAsync(ScreenOrientation.OrientationLock.LANDSCAPE).catch(() => {})
  }, [])
  // ultra grand-angle qui a refusé de s'ouvrir (certains Android le listent sans le prêter aux apps)
  const [ultraBroken, setUltraBroken] = useState<string | null>(null)
  const lensSetup = useMemo(() => {
    if (facing === 'front') {
      const front = allDevices.find((d) => d.position === 'front' && !d.isVirtualDevice) ??
        allDevices.find((d) => d.position === 'front')
      if (front) return { device: front, zoom: 1, available: false, used: 'front' as const, fov: 1, options: [1] }
    }
    const back = allDevices.filter((d) => d.position === 'back')
    // caméras arrière, y compris les objectifs qui composent une caméra « virtuelle » (Android)
    const seen = new Set<string>()
    const backAll = [...back, ...back.flatMap((d) => d.physicalDevices ?? [])].filter((d) => {
      if (d.position !== 'back' || seen.has(d.id) || d.id === ultraBroken) return false
      seen.add(d.id)
      return true
    })
    const physical = (t: string) => backAll.find((d) => d.type === t && !d.isVirtualDevice)
    let wide = defaultBack
    if (Platform.OS === 'ios') {
      // objectif seul : la caméra « par défaut » de l'iPhone peut être virtuelle (LiDAR, double…)
      wide = physical('wide-angle') ?? back.find((d) => d.type === 'wide-angle') ?? defaultBack
    }
    // ultra grand-angle seul (iPhone, certains Android) : son champ par rapport à l'objectif
    // principal vient des focales (13 mm / 26 mm = ×0,5 ; 16 / 26 ≈ ×0,6), sinon ×0,5
    // ultra grand-angle : déclaré comme tel, sinon l'objectif à la focale nettement plus courte
    const wideF = wide?.focalLength
    const ultraDev =
      physical('ultra-wide-angle') ??
      backAll.find((d) => d.type === 'ultra-wide-angle') ??
      (wideF
        ? backAll
            .filter((d) => d.focalLength && d.focalLength < wideF * 0.8 && d.type !== 'telephoto')
            .sort((a, b) => (a.focalLength ?? 0) - (b.focalLength ?? 0))[0]
        : undefined)
    const ratio =
      ultraDev?.focalLength && wide?.focalLength && ultraDev.focalLength < wide.focalLength
        ? ultraDev.focalLength / wide.focalLength
        : 0.5
    // Android : l'ultra grand-angle peut aussi s'obtenir en zoomant sous ×1 sur la caméra principale
    const zoomOutDev = !ultraDev && Platform.OS === 'android'
      ? [defaultBack, ...backAll].find((d) => d && (d.minZoom ?? 1) < 0.95)
      : undefined
    const widest = ultraDev
      ? Math.max(0.3, Math.round(ratio * 10) / 10)
      : zoomOutDev
        ? Math.round(Math.max(0.3, zoomOutDev.minZoom) * 10) / 10
        : 1
    // de l'ultra grand-angle à ×1, par pas de 0,1 (5 choix au plus)
    let options: number[] = [widest]
    for (let v = Math.round(widest * 10) + 1; v <= 10; v++) options.push(v / 10)
    if (options.length > 5) options = options.filter((v) => v !== 0.9)
    if (options.length > 5) options = [options[0], ...options.slice(-4)]
    // le plus proche des choix possibles
    const want = options.reduce((b, v) => (Math.abs(v - fov) < Math.abs(b - fov) ? v : b), options[0])
    const available = options.length > 1
    if (want < 0.99 && ultraDev) {
      const z = Math.min(ultraDev.maxZoom ?? 4, Math.max(ultraDev.minZoom ?? 1, want / ratio))
      return { device: ultraDev, zoom: z, available, used: 'ultra' as const, fov: want, options }
    }
    if (want < 0.99 && zoomOutDev)
      return { device: zoomOutDev, zoom: Math.max(zoomOutDev.minZoom, want), available, used: 'ultra' as const, fov: want, options }
    return { device: wide, zoom: 1, available, used: 'wide' as const, fov: 1, options }
  }, [allDevices, defaultBack, fov, facing, ultraBroken])
  /** Caméras vues par l'app (diagnostic du champ de vision). */
  const lensReport = useMemo(() => {
    const seen = new Set<string>()
    return allDevices
      .flatMap((d) => [d, ...(d.physicalDevices ?? [])])
      .filter((d) => (seen.has(d.id) ? false : (seen.add(d.id), true)))
      .map((d) => `${d.position} ${d.type}${d.isVirtualDevice ? ' (virt.)' : ''} f=${d.focalLength?.toFixed(1) ?? '?'} zoom ${d.minZoom?.toFixed(2)}–${d.maxZoom?.toFixed(0)}`)
      .join('\n')
  }, [allDevices])
  const device = lensSetup.device

  // 1080p par défaut ; si le téléphone refuse 60 i/s en 1080p et que le PC demande
  // la priorité à la cadence, on essaie le 720p.
  const [res720, setRes720] = useState(false)
  const prefer60 = useRef(true)
  const tried720 = useRef(false)
  const videoOutput = useVideoOutput({
    // Android : vidéo 4:3 = tout le capteur, exactement l'image de l'aperçu (en 16:9 le
    // téléphone coupait le haut et le bas). iPhone : 16:9, identique à son aperçu.
    targetResolution: FULL_SENSOR
      ? res720 ? CommonResolutions.HD_4_3 : CommonResolutions.FHD_4_3
      : res720 ? CommonResolutions.HD_16_9 : CommonResolutions.FHD_16_9,
    enableAudio: true,
    fileType: 'mp4',
  })
  // iPhone : l'aperçu ne peut pas être capturé, on prend de petites photos silencieuses
  const photoOutput = usePhotoOutput({
    targetResolution: CommonResolutions.FHD_16_9,
    containerFormat: 'jpeg',
    quality: 0.8,
    qualityPrioritization: 'balanced',
  })
  // mode Visage : aperçu fluide (30 i/s) envoyé au PC depuis le flux de la caméra
  const stream = useMemo(() => ({ on: createSynchronizable(false), busy: createSynchronizable(false),
    last: createSynchronizable(0) }), [])
  const streamAt = useRef(0)
  const onStreamJpeg = useCallback((buf: ArrayBuffer) => {
    clientRef.current?.sendBinary(1, buf)
    streamAt.current = Date.now()
    stream.busy.setBlocking(false)
  }, [stream])
  const frameOutput = useFrameOutput({
    targetResolution: CommonResolutions.VGA_4_3,
    pixelFormat: 'rgb',
    enablePhysicalBufferRotation: true,
    dropFramesWhileBusy: true,
    onFrame(frame) {
      'worklet'
      try {
        const now = Date.now()
        if (!stream.on.getDirty() || stream.busy.getDirty() || now - stream.last.getDirty() < 30) return
        stream.busy.setBlocking(true)
        stream.last.setBlocking(now)
        try {
          const img = HybridFrameConverter.convertFrameToImage(frame)
          const enc = img.toEncodedImageData('jpg', 60)
          scheduleOnRN(onStreamJpeg, enc.buffer)
        } catch {
          stream.busy.setBlocking(false)
        }
      } finally {
        frame.dispose()
      }
    },
  })
  const liveRef = useRef({ device, videoOutput, res720, lensSetup })
  liveRef.current = { device, videoOutput, res720, lensSetup }
  const outputs = useMemo(
    () => [videoOutput, ...(Platform.OS === 'ios' ? [photoOutput] : []), ...(faceMode ? [frameOutput] : [])],
    [videoOutput, photoOutput, frameOutput, faceMode],
  )
  const constraints = useMemo<Constraint[]>(
    () => [
      { fps: 60 },
      { videoStabilizationMode: 'off' },
      { videoDynamicRange: CommonDynamicRanges.ANY_SDR },
      { resolutionBias: videoOutput },
    ],
    [videoOutput],
  )
  const cameraRef = useRef<CameraRef>(null)
  const viewSize = useRef({ width: 1, height: 1 })
  const [conn, setConn] = useState<{ state: ConnState; detail?: string }>({ state: info ? 'connecting' : 'idle' })
  const [camStatus, setCamStatus] = useState<CamStatus>({})
  const [recording, setRecording] = useState<{ take: string; since: number } | null>(null)
  const [upload, setUpload] = useState<{ take: string; pct: number } | null>(null)
  const [locked, setLocked] = useState(false)
  const [banner, setBanner] = useState<string | null>(null)
  const [identify, setIdentify] = useState(false)
  const [now, setNow] = useState(Date.now())

  const nameRef = useRef(settings.name)
  nameRef.current = settings.name
  const recorderRef = useRef<Recorder | null>(null)
  const takeRef = useRef<string>('')
  const previewFps = useRef(3)
  const busySnap = useRef(false)
  const wantFull = useRef(false)   // image pleine résolution demandée pendant l'envoi d'un aperçu
  const lastSnapSize = useRef<{ w: number; h: number } | null>(null)
  // format de l'aperçu (largeur / hauteur), connu dès la première image envoyée au PC
  const previewAspectRef = useRef(0)
  const [previewAspect, setPreviewAspect] = useState(0)
  const [layout, setLayout] = useState({ width: 0, height: 0 })
  const clientRef = useRef<StudioClient | null>(null)
  // mode autonome : métadonnées de la vidéo en cours ; vidéos gardées sur le téléphone
  const soloMetaRef = useRef<ClipMeta | null>(null)
  const [clips, setClips] = useState<LocalClip[]>(() => listClips())
  const [clipsOpen, setClipsOpen] = useState(false)
  const refreshClips = useCallback(() => setClips(listClips()), [])
  const camStatusRef = useRef<CamStatus>({})
  camStatusRef.current = camStatus
  const lockedRef = useRef(false)
  lockedRef.current = locked

  const flash = (msg: string) => {
    setBanner(msg)
    setTimeout(() => setBanner((b) => (b === msg ? null : b)), 4000)
  }

  // ---------------------------------------------------------------- envoi de la vidéo
  const uploadFile = useCallback(async (filePath: string, take: string) => {
    const client = clientRef.current
    if (!client?.baseUrl) {
      flash(t('Pas de connexion : la vidéo reste sur le téléphone', 'No connection: the video stays on the phone'))
      return
    }
    const uri = filePath.startsWith('file://') ? filePath : `file://${filePath}`
    const file = new File(uri)
    const url =
      `${client.baseUrl}/upload?token=${encodeURIComponent(client.token)}` +
      `&cam=${encodeURIComponent(nameRef.current)}&take=${encodeURIComponent(take)}&ext=mp4`
    let lastSent = 0
    const task = file.createUploadTask(url, {
      httpMethod: 'POST',
      uploadType: UploadType.BINARY_CONTENT,
      headers: { 'Content-Type': 'video/mp4' },
    })
    const sub = task.addListener('progress', (ev) => {
      const bytesSent = Number(ev.bytesSent)
      const totalBytes = Number(ev.totalBytes)
      const t = Date.now()
      if (t - lastSent > 300 || bytesSent === totalBytes) {
        lastSent = t
        setUpload({ take, pct: totalBytes ? bytesSent / totalBytes : 0 })
        client.send({ t: 'upload', take, sent: bytesSent, total: totalBytes })
      }
    })
    try {
      const res = await task.uploadAsync()
      if (res.status === 200) {
        removePending(take)
        client.send({ t: 'uploaded', take })
        try {
          file.delete()
        } catch {
          // pas grave
        }
        flash(t('Vidéo envoyée au PC', 'Video sent to the PC'))
      } else {
        client.send({ t: 'upload_error', take, message: `HTTP ${res.status}` })
        flash(t(`Erreur d'envoi (HTTP ${res.status})`, `Upload error (HTTP ${res.status})`))
      }
    } catch (e) {
      client.send({ t: 'upload_error', take, message: String(e) })
      flash(t("Erreur d'envoi : la vidéo reste sur le téléphone", 'Upload error: the video stays on the phone'))
    } finally {
      sub.remove()
      setUpload(null)
    }
  }, [])

  // ---------------------------------------------------------------- enregistrement
  const arm = useCallback(async () => {
    if (recorderRef.current && !recorderRef.current.isRecording) return recorderRef.current
    recorderRef.current = await videoOutput.createRecorder({})
    return recorderRef.current
  }, [videoOutput])

  const startAt = useCallback(
    async (take: string, at: number) => {
      const client = clientRef.current
      try {
        if (recorderRef.current?.isRecording) {
          client?.send({ t: 'error', message: 'déjà en enregistrement' })
          return
        }
        const rec = await arm()
        takeRef.current = take
        const wait = at - Date.now()
        if (wait > 0) await new Promise((r) => setTimeout(r, wait))
        const called = Date.now()
        await rec.startRecording(
          (filePath) => {
            setRecording(null)
            recorderRef.current = null
            const sm = soloMetaRef.current
            if (sm && sm.clip === take) {
              // mode autonome : la vidéo reste sur le téléphone, avec son fichier .json
              soloMetaRef.current = null
              try {
                sm.duration_s = Math.round(Number(rec.recordedDuration) * 100) / 100
                saveClip(filePath, sm)
                refreshClips()
                flash(t(`Vidéo gardée sur le téléphone : ${sm.clip}`, `Video kept on the phone: ${sm.clip}`))
              } catch (e) {
                flash(t(`Vidéo non enregistrée : ${String(e)}`, `Video not saved: ${String(e)}`))
              }
              return
            }
            addPending({ take, path: filePath, cam: nameRef.current })
            try {
              client?.send({
                t: 'recorded',
                take,
                duration: Number(rec.recordedDuration),
                size: Number(rec.recordedFileSize),
              })
            } finally {
              void uploadFile(filePath, take)
            }
          },
          (error) => {
            setRecording(null)
            recorderRef.current = null
            client?.send({ t: 'error', message: `enregistrement : ${error.message}` })
            flash(t(`Erreur d'enregistrement : ${error.message}`, `Recording error: ${error.message}`))
          },
        )
        const started = Date.now()
        if (soloMetaRef.current && soloMetaRef.current.clip === take) {
          // téléphone suiveur : heures notées sur l'horloge du maître
          const f = followerRef.current
          const shift = f && f.synced ? f.offset : 0
          soloMetaRef.current.started_at_ms = Math.round(started + shift)
          soloMetaRef.current.called_at_ms = Math.round(called + shift)
          if (f) soloMetaRef.current.clock_offset_ms = Math.round(shift)
        }
        setRecording({ take, since: started })
        client?.send({ t: 'recording', take, called_at: called, started_at: started })
      } catch (e) {
        client?.send({ t: 'error', message: `démarrage : ${String(e)}` })
        flash(t(`Impossible de démarrer : ${String(e)}`, `Couldn't start: ${String(e)}`))
      }
    },
    [arm, uploadFile, refreshClips],
  )

  // ---------------------------------------------------------------- mode autonome
  /** REC / Stop sur le téléphone, sans PC : la vidéo et son .json restent sur le téléphone. */
  // Jumelage : un téléphone maître lance et arrête l'enregistrement de tous les téléphones,
  // et joue le bip de synchro 2 s après le départ (puis juste avant l'arrêt).
  const masterRef = useRef<PairMaster | null>(null)
  const followerRef = useRef<PairFollower | null>(null)
  const [followers, setFollowers] = useState<Follower[]>([])
  const [pairInfo, setPairInfo] = useState<PairInfo | null>(null)
  const [pairOpen, setPairOpen] = useState(false)
  const [follow, setFollow] = useState<{ state: FollowerState; detail?: string }>({ state: 'connecting' })
  const beepTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const soloBusy = useRef(false)
  const role: 'alone' | 'master' | 'follower' = pairJoin ? 'follower' : pairInfo ? 'master' : 'alone'

  const newSoloMeta = (clip: string, group?: string): ClipMeta => {
    const ls = liveRef.current.lensSetup
    return {
      app: 'MOCAM',
      version: APP_VERSION,
      cam: nameRef.current,
      device: getDeviceId(),
      clip,
      group,
      platform: Platform.OS,
      model: (Platform.constants as any)?.Model ?? (Platform.constants as any)?.model ?? '',
      os: String(Platform.Version),
      started_at_ms: Date.now(),
      fps: camStatusRef.current.fps ?? null,
      resolution: liveRef.current.videoOutput.currentResolution ?? null,
      lens: ls.used,
      zoom: ls.zoom,
      fov: ls.fov,
      locked: lockedRef.current,
      beeps_ms: [],
      paired: pairJoin ? 'suiveur' : masterRef.current ? 'maître' : undefined,
      clock: pairJoin ? 'maître' : 'téléphone',
    }
  }

  const beep = async () => {
    try {
      const at = await playBeep()
      soloMetaRef.current?.beeps_ms?.push(at)
    } catch (e) {
      flash(t(`Bip impossible : ${String(e)}`, `Couldn't play the beep: ${String(e)}`))
    }
  }

  /** REC sur le maître (ou un téléphone seul) : tous les téléphones jumelés partent au même instant. */
  const soloStart = async () => {
    const m = masterRef.current
    const at = Date.now() + (m && m.followers.size ? 800 : 0)
    const d = new Date(at)
    const p = (n: number) => String(n).padStart(2, '0')
    const stamp = `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`
    const group = m ? `${getDeviceId()}_${stamp}` : undefined
    const id = clipId(nameRef.current, at)
    soloMetaRef.current = newSoloMeta(id, group)
    m?.send({ t: 'rec', at, group })
    if (beepTimer.current) clearTimeout(beepTimer.current)
    // bip de synchro automatique, 2 s après le départ, joué par ce téléphone seulement
    beepTimer.current = setTimeout(() => {
      if (recorderRef.current?.isRecording && soloMetaRef.current?.clip === id) void beep()
    }, at - Date.now() + 2000)
    await startAtRef.current(id, at)
  }

  /** Stop sur le maître : bip de fin (synchro vérifiée une 2e fois), puis arrêt de tous. */
  const soloStop = async () => {
    if (beepTimer.current) clearTimeout(beepTimer.current)
    const sm = soloMetaRef.current
    if (sm && (sm.beeps_ms?.length ?? 0) > 0) {
      await beep()
      await new Promise((r) => setTimeout(r, 700))
    }
    masterRef.current?.send({ t: 'stop' })
    await stopRef.current()
  }

  const soloToggle = useCallback(async () => {
    if (soloBusy.current) return
    soloBusy.current = true
    try {
      if (recorderRef.current?.isRecording) await soloStopRef.current()
      else await soloStartRef.current()
    } finally {
      soloBusy.current = false
    }
  }, [])
  const soloStartRef = useRef(soloStart)
  soloStartRef.current = soloStart
  const soloStopRef = useRef(soloStop)
  soloStopRef.current = soloStop

  /** Ce téléphone devient maître : serveur de jumelage et QR code à scanner par les autres. */
  const startPairing = async () => {
    if (masterRef.current) {
      setPairOpen(true)
      return
    }
    const m = new PairMaster(nameRef.current, () => setFollowers([...m.followers.values()]))
    try {
      const pi = await m.start()
      masterRef.current = m
      setPairInfo(pi)
      setPairOpen(true)
    } catch (e) {
      m.stop()
      flash(
        t(
          `Jumelage impossible : ${String(e)}. Connectez les téléphones au même Wi-Fi, ou au partage de connexion de l'un d'eux.`,
          `Pairing failed: ${String(e)}. Put the phones on the same Wi-Fi, or on one phone's hotspot.`,
        ),
      )
    }
  }
  const stopPairing = () => {
    masterRef.current?.stop()
    masterRef.current = null
    setPairInfo(null)
    setFollowers([])
    setPairOpen(false)
  }
  useEffect(() => () => masterRef.current?.stop(), [])

  // téléphone suiveur : connexion au maître, ordres reçus
  const onPairCommand = useCallback(async (m: PairMsg) => {
    const f = followerRef.current
    if (!f) return
    if (m.t === 'rec') {
      if (recorderRef.current?.isRecording || soloBusy.current) return
      soloBusy.current = true
      try {
        const at = f.toLocal(Number(m.at))
        const id = clipId(nameRef.current, at)
        soloMetaRef.current = newSoloMeta(id, m.group ? String(m.group) : undefined)
        await startAtRef.current(id, at)
      } finally {
        soloBusy.current = false
      }
    } else if (m.t === 'stop') {
      await stopRef.current()
    } else if (m.t === 'lock') {
      if (m.on) await lockRef.current(true)
      else await unlockRef.current()
    }
  }, [])
  useEffect(() => {
    if (!pairJoin) return
    const f = new PairFollower(
      pairJoin,
      () => ({
        t: 'hello',
        name: nameRef.current,
        device: getDeviceId(),
        platform: Platform.OS,
        model: (Platform.constants as any)?.Model ?? (Platform.constants as any)?.model ?? '',
      }),
      (m) => void onPairCommand(m),
      (state, detail) => setFollow({ state, detail }),
    )
    followerRef.current = f
    f.connect()
    return () => {
      f.close()
      followerRef.current = null
    }
  }, [pairJoin, onPairCommand])

  /** Envoie une vidéo du mode autonome à MOCAM Studio, qui la range dans sa prise. */
  const sendClip = useCallback(async (c: LocalClip) => {
    const client = clientRef.current
    if (!client?.baseUrl) return false
    const m = c.meta
    const ext = /\.mov$/i.test(c.video.name) ? 'mov' : 'mp4'
    const url =
      `${client.baseUrl}/import/clip?token=${encodeURIComponent(client.token)}` +
      `&cam=${encodeURIComponent(m.cam || nameRef.current)}&device=${encodeURIComponent(m.device || '')}` +
      `&clip=${encodeURIComponent(m.clip || c.id)}&started_at=${m.started_at_ms || ''}` +
      `&duration=${m.duration_s ?? ''}&ext=${ext}&meta=${encodeURIComponent(JSON.stringify({ ...m, sent: undefined }))}`
    const task = c.video.createUploadTask(url, {
      httpMethod: 'POST',
      uploadType: UploadType.BINARY_CONTENT,
      headers: { 'Content-Type': ext === 'mov' ? 'video/quicktime' : 'video/mp4' },
    })
    let last = 0
    const sub = task.addListener('progress', (ev) => {
      const sent = Number(ev.bytesSent)
      const total = Number(ev.totalBytes)
      if (Date.now() - last > 300 || sent === total) {
        last = Date.now()
        setUpload({ take: c.id, pct: total ? sent / total : 0 })
      }
    })
    try {
      const res = await task.uploadAsync()
      if (res.status !== 200) throw new Error(`HTTP ${res.status}`)
      let take = ''
      try {
        take = JSON.parse(res.body ?? '{}').take ?? ''
      } catch {
        // réponse sans détail
      }
      writeMeta({ ...m, sent: true })
      flash(take ? t(`${c.id} rangée dans ${take}`, `${c.id} filed in ${take}`) : t('Vidéo envoyée au PC', 'Video sent to the PC'))
      return true
    } catch (e) {
      flash(t(`Envoi de ${c.id} impossible : ${String(e)}`, `Couldn't send ${c.id}: ${String(e)}`))
      return false
    } finally {
      sub.remove()
      setUpload(null)
      refreshClips()
    }
  }, [refreshClips])

  const sendAllClips = useCallback(async () => {
    for (const c of listClips().filter((x) => !x.meta.sent).reverse()) {
      if (!(await sendClip(c))) break
    }
  }, [sendClip])

  const stop = useCallback(async () => {
    const rec = recorderRef.current
    if (rec?.isRecording) {
      try {
        await rec.stopRecording()
      } catch (e) {
        clientRef.current?.send({ t: 'error', message: `arrêt : ${String(e)}` })
      }
    }
  }, [])

  const startAtRef = useRef(startAt)
  startAtRef.current = startAt
  const stopRef = useRef(stop)
  stopRef.current = stop

  // bip de synchro prêt avant de filmer (le réglage du son ne change plus pendant l'enregistrement)
  useEffect(() => {
    if (!solo) return
    void prepareBeep()
    return () => releaseBeep()
  }, [solo])

  // ---------------------------------------------------------------- réglages d'image
  const lock = useCallback(async (fastShutter: boolean) => {
    const ref = cameraRef.current
    const client = clientRef.current
    if (!ref) return
    try {
      const { width, height } = viewSize.current
      await ref.focusTo(
        { x: width / 2, y: height / 2 },
        { adaptiveness: 'locked', autoResetAfter: null, responsiveness: 'snappy' },
      )
      const c = ref.controller
      if (fastShutter && Platform.OS === 'ios' && c && c.device.supportsExposureLocking) {
        // temps de pose court (1/500 s) pour éviter le flou de bougé, ISO compensé
        await new Promise((r) => setTimeout(r, 600))
        const d = c.exposureDuration
        const iso = c.iso
        const target = Math.max(c.minExposureDuration, Math.min(1 / 500, d))
        const newIso = Math.min(c.maxISO, Math.max(c.minISO, (iso * d) / target))
        await c.setExposureLocked(target, newIso)
      }
      setLocked(true)
      client?.send({ t: 'locked', ok: true })
    } catch (e) {
      client?.send({ t: 'locked', ok: false, message: String(e) })
      flash(t(`Blocage impossible : ${String(e)}`, `Couldn't lock: ${String(e)}`))
    }
  }, [])

  const unlock = useCallback(async () => {
    try {
      await cameraRef.current?.resetFocus()
    } catch {
      // ignore
    }
    setLocked(false)
    clientRef.current?.send({ t: 'locked', ok: false })
  }, [])

  const lockRef = useRef(lock)
  lockRef.current = lock
  const unlockRef = useRef(unlock)
  unlockRef.current = unlock

  // suiveur : état envoyé au maître (enregistre ou non) chaque seconde et à chaque changement
  useEffect(() => {
    if (!pairJoin) return
    const send = () => followerRef.current?.send({ t: 'status', recording: !!recording, clip: recording?.take })
    send()
    const iv = setInterval(send, 1000)
    return () => clearInterval(iv)
  }, [pairJoin, recording])

  const applyPrefer60 = useCallback(
    (v: boolean) => {
      prefer60.current = v
      if (recorderRef.current?.isRecording) return
      if (!v && res720) setRes720(false)
      if (v && !res720 && (camStatusRef.current.fps ?? 60) < 50) {
        tried720.current = true
        setRes720(true)
      }
    },
    [res720],
  )

  // ---------------------------------------------------------------- images vers le PC
  const sendSnapshot = useCallback(async (kind: 1 | 2) => {
    const ref = cameraRef.current
    const client = clientRef.current
    if (!ref || !client) return
    if (busySnap.current) {
      // un aperçu est en cours d'envoi : l'image de vérification des boules partira juste après
      if (kind === 2) wantFull.current = true
      return
    }
    busySnap.current = true
    try {
      let img: Image
      if (Platform.OS === 'ios') {
        const photo = await photoOutput.capturePhoto({ enableShutterSound: false, flashMode: 'off' }, {})
        try {
          img = await photo.toImageAsync()
        } finally {
          photo.dispose()
        }
      } else {
        img = await ref.takeSnapshot()
      }
      // le redimensionnement applique aussi l'orientation (images toujours « à l'endroit »)
      const maxSide = kind === 1 ? 640 : 1920
      const scale = Math.min(1, maxSide / Math.max(img.width, img.height))
      img = await img.resizeAsync(Math.round(img.width * scale), Math.round(img.height * scale))
      lastSnapSize.current = { w: img.width, h: img.height }
      const pa = Math.max(img.width, img.height) / Math.min(img.width, img.height)
      if (Math.abs(pa - previewAspectRef.current) > 0.01) {
        previewAspectRef.current = pa
        setPreviewAspect(pa)
      }
      // même cadrage que la vidéo enregistrée (l'aperçu peut être plus haut ou plus large)
      img = await cropToAspect(img, videoAspect(videoOutput.currentResolution))
      const enc = await img.toEncodedImageDataAsync('jpg', kind === 1 ? 55 : 92)
      client.sendBinary(kind, enc.buffer)
    } catch {
      // caméra pas prête
    } finally {
      busySnap.current = false
      if (wantFull.current) {
        wantFull.current = false
        setTimeout(() => void sendSnapshotRef.current(2), 0)
      }
    }
  }, [photoOutput, videoOutput])
  const sendSnapshotRef = useRef(sendSnapshot)
  sendSnapshotRef.current = sendSnapshot

  // ---------------------------------------------------------------- commandes du PC
  const onCommand = useCallback(
    (cmd: StudioCommand) => {
      switch (cmd.t) {
        case 'welcome':
          for (const p of getPending()) {
            try {
              const uri = p.path.startsWith('file://') ? p.path : `file://${p.path}`
              if (new File(uri).exists) void uploadFile(p.path, p.take)
              else removePending(p.take)
            } catch {
              removePending(p.take)
            }
          }
          if (cmd.name && cmd.name !== nameRef.current) onSettings({ ...settings, name: cmd.name })
          if (typeof cmd.prefer60 === 'boolean') applyPrefer60(cmd.prefer60)
          if (typeof cmd.preview === 'number') previewFps.current = cmd.preview
          if (typeof cmd.fov === 'number') setFov(cmd.fov)
          else if (cmd.lens === 'wide' || cmd.lens === 'ultra') setFov(cmd.lens === 'ultra' ? 0.5 : 1)
          break
        case 'arm':
          void arm()
          break
        case 'start':
          void startAt(cmd.take, cmd.at)
          break
        case 'stop':
          void stop()
          break
        case 'lock':
          void lock(!!cmd.fast_shutter)
          break
        case 'unlock':
          void unlock()
          break
        case 'snapshot':
          void sendSnapshot(2)
          break
        case 'preview':
          previewFps.current = cmd.fps
          break
        case 'config':
          if (!recorderRef.current?.isRecording) {
            if (cmd.facing === 'front' || cmd.facing === 'back') setFacing(cmd.facing)
            if (typeof cmd.fov === 'number') setFov(cmd.fov)
            else if (cmd.lens === 'wide' || cmd.lens === 'ultra') setFov(cmd.lens === 'ultra' ? 0.5 : 1)
          }
          if (typeof cmd.prefer60 === 'boolean') applyPrefer60(cmd.prefer60)
          if (typeof cmd.preview === 'number') previewFps.current = cmd.preview
          break
        case 'identify':
          setIdentify(true)
          setTimeout(() => setIdentify(false), 3000)
          break
        case 'rename':
          onSettings({ ...settings, name: cleanName(cmd.name) })
          break
        case 'error':
          flash(tStudio(cmd.message))
          break
      }
    },
    [arm, startAt, stop, lock, unlock, sendSnapshot, onSettings, settings, applyPrefer60, uploadFile],
  )
  const onCommandRef = useRef(onCommand)
  onCommandRef.current = onCommand

  // erreurs inattendues : bandeau + signalement au PC, sans couper la caméra ni la connexion
  useEffect(() => {
    const l = (e: Error) => {
      flash(t(`Erreur : ${e?.message ?? String(e)}`, `Error: ${e?.message ?? String(e)}`))
      clientRef.current?.send({ t: 'error', message: `app : ${e?.message ?? String(e)}` })
    }
    errorListeners.add(l)
    return () => {
      errorListeners.delete(l)
    }
  }, [])

  // ---------------------------------------------------------------- connexion
  useEffect(() => {
    if (!info) return
    const client = new StudioClient(
      info,
      () => ({
        name: nameRef.current,
        platform: Platform.OS,
        model: (Platform.constants as any)?.Model ?? (Platform.constants as any)?.model ?? '',
        os: String(Platform.Version),
        app: APP_VERSION,
      }),
      (cmd) => onCommandRef.current(cmd),
      (state, detail) => setConn({ state, detail }),
    )
    clientRef.current = client
    client.start()
    return () => {
      client.stop()
      clientRef.current = null
    }
  }, [info])

  // état envoyé chaque seconde + horloge de l'écran
  useEffect(() => {
    const id = setInterval(async () => {
      setNow(Date.now())
      const client = clientRef.current
      if (!client) return
      try {
      let battery = -1
      try {
        battery = await Battery.getBatteryLevelAsync()
      } catch {
        // indisponible
      }
      const c = cameraRef.current?.controller
      const rec = recorderRef.current
      client.send({
        t: 'status',
        name: nameRef.current,
        battery,
        storage_free: (() => {
          try {
            return Paths.availableDiskSpace
          } catch {
            return null
          }
        })(),
        fps: camStatusRef.current.fps ?? null,
        stabilization: camStatusRef.current.stabilization ?? null,
        binned: camStatusRef.current.binned ?? null,
        snapshot_size: lastSnapSize.current,
        exposure: c
          ? { duration: c.exposureDuration, iso: c.iso, mode: c.exposureMode, focus: c.focusMode }
          : null,
        locked: lockedRef.current,
        recording: !!rec?.isRecording,
        recorded_duration: rec?.isRecording ? rec.recordedDuration : 0,
        take: rec?.isRecording ? takeRef.current : null,
        device: c?.device.localizedName ?? liveRef.current.device?.localizedName ?? null,
        device_type: liveRef.current.device?.type ?? null,
        resolution: liveRef.current.videoOutput.currentResolution ?? null,
        res720: liveRef.current.res720,
        lens: liveRef.current.lensSetup.used,
        ultra_available: liveRef.current.lensSetup.available,
        zoom: liveRef.current.lensSetup.zoom,
        fov: liveRef.current.lensSetup.fov,
        fov_options: liveRef.current.lensSetup.options,
        facing: liveRef.current.lensSetup.used === 'front' ? 'front' : 'back',
        app: APP_VERSION,
        supports60: (() => {
          try {
            return liveRef.current.device ? liveRef.current.device.supportsFPS(60) : null
          } catch {
            return null
          }
        })(),
      })
      } catch (e) {
        client.send({ t: 'error', message: `état : ${String(e)}` })
      }
    }, 1000)
    return () => clearInterval(id)
  }, [])

  // aperçu envoyé au PC
  useEffect(() => {
    let alive = true
    const loop = async () => {
      while (alive) {
        const rec = !!recorderRef.current?.isRecording
        const fps = rec ? (Platform.OS === 'ios' ? 0 : Math.min(previewFps.current, 1)) : previewFps.current
        // mode Visage : le flux de la caméra envoie l'aperçu ; les photos ne servent qu'en secours
        const fluid = faceModeRef.current && fps >= 15 && !rec
        stream.on.setBlocking(fluid)
        if (fluid && Date.now() - streamAt.current > 3000) stream.busy.setBlocking(false)
        const streaming = fluid && Date.now() - streamAt.current < 1500
        if (fps > 0 && !streaming && clientRef.current?.baseUrl) await sendSnapshot(1)
        await new Promise((r) => setTimeout(r, fps > 0 && !streaming ? 1000 / Math.min(fps, 10) : streaming ? 200 : 500))
      }
    }
    void loop()
    return () => {
      alive = false
    }
  }, [sendSnapshot, stream])

  const onConfig = useCallback(
    (c: CameraSessionConfig) => {
      setCamStatus({
        fps: c.selectedFPS,
        stabilization: c.selectedVideoStabilizationMode,
        binned: c.isBinned,
      })
      if (recorderRef.current?.isRecording) return
      const fps = c.selectedFPS ?? 0
      if (fps > 0 && fps < 50 && prefer60.current && !res720 && !tried720.current) {
        tried720.current = true
        setRes720(true)
      } else if (fps > 0 && fps < 50 && res720) {
        setRes720(false) // le 720p ne donne pas mieux : retour au 1080p
      }
    },
    [res720],
  )



  const onLayout = (e: LayoutChangeEvent) => {
    viewSize.current = { width: e.nativeEvent.layout.width, height: e.nativeEvent.layout.height }
    setLayout(viewSize.current)
  }
  // Android : si l'aperçu n'a pas le format de la vidéo, on assombrit ce qui ne sera pas filmé
  const guide =
    Platform.OS === 'android'
      ? recordedArea(layout, previewAspect, videoAspect(videoOutput.currentResolution))
      : null

  const recSecs = recording ? Math.max(0, (now - recording.since) / 1000) : 0
  const connColor = solo
    ? role === 'follower' && follow.state !== 'connected' ? '#ffb300' : '#5aa9ff'
    : conn.state === 'connected' ? '#3ddc84' : conn.state === 'error' ? '#ff5252' : '#ffb300'

  return (
    <View style={styles.full} onLayout={onLayout}>
      <StatusBar hidden />
      {device ? (
        <Camera
          ref={cameraRef}
          style={StyleSheet.absoluteFill}
          device={device}
          isActive
          outputs={outputs}
          constraints={constraints}
          zoom={lensSetup.zoom}
          resizeMode="contain"
          enableDistortionCorrection={device.supportsDistortionCorrection ? true : undefined}
          orientationSource="interface"
          mirrorMode="off"
          allowBackgroundAudioPlayback={solo}
          onSessionConfigSelected={onConfig}
          onError={(e) => {
            const msg = String(e?.message ?? e)
            // passager : la caméra n'a pas encore démarré (connexion, changement d'objectif)
            if (/not active|not (yet )?(started|initialized|ready)/i.test(msg)) return
            // pendant un changement d'objectif, l'iPhone signale souvent une erreur passagère
            // alors que l'ultra grand-angle démarre bien : on ne l'écarte jamais sur iPhone
            if (/interrupt|reconfigur|in progress|already|busy|recoverable/i.test(msg)) return
            // Android seulement : certains téléphones listent un objectif sans le prêter aux apps.
            // On ne l'écarte que s'il refuse vraiment de s'ouvrir (pas pour une erreur de réglage).
            if (Platform.OS === 'android' && lensSetup.used === 'ultra' && device.id !== defaultBack?.id &&
                /no.?device|invalid.?device|not.?(found|available|supported)|disconnect|denied|camera.?(in.?use|error)/i.test(msg)) {
              setUltraBroken(device.id)
              flash(t(`Cet objectif n'est pas accessible aux apps sur ce téléphone : retour à ×1 (${msg.split('\n')[0]})`,
                      `This lens isn't available to apps on this phone: back to ×1 (${msg.split('\n')[0]})`))
              return
            }
            flash(t(`Caméra : ${msg.split('\n')[0]}`, `Camera: ${msg.split('\n')[0]}`))
          }}
        />
      ) : (
        <View style={styles.center}>
          <ActivityIndicator color="#fff" />
        </View>
      )}

      {guide
        ? guide.masks.map((m, i) => <View key={i} pointerEvents="none" style={[styles.mask, m]} />)
        : null}
      {guide ? <View pointerEvents="none" style={[styles.frameGuide, guide.frame]} /> : null}

      <View style={[styles.topBar, { paddingTop: 8 + (faceMode ? Math.max(insets.top, 28) : insets.top), paddingLeft: 16 + insets.left, paddingRight: 16 + insets.right }]}>
        <View style={[styles.dot, { backgroundColor: connColor }]} />
        <Text style={styles.camName}>{settings.name}</Text>
        <Text style={styles.small}>
          {solo
            ? role === 'follower'
              ? follow.state === 'connected'
                ? t(`suit ${follow.detail || pairJoin?.name || 'le maître'} · horloge calée à ${Math.round((followerRef.current?.rtt ?? 0) / 2)} ms près`,
                    `following ${follow.detail || pairJoin?.name || 'the lead'} · clock matched within ${Math.round((followerRef.current?.rtt ?? 0) / 2)} ms`)
                : t(`recherche du maître ${pairJoin?.name ?? ''}… (${follow.detail ?? ''})`, `looking for the lead ${pairJoin?.name ?? ''}… (${follow.detail ?? ''})`)
              : role === 'master'
                ? t(`maître · ${followers.length} téléphone(s) jumelé(s) : ${followers.map((f) => f.name + (f.recording ? ' ●' : '')).join(', ') || 'aucun'}`,
                    `lead · ${followers.length} paired phone(s): ${followers.map((f) => f.name + (f.recording ? ' ●' : '')).join(', ') || 'none'}`)
                : t('mode autonome : les vidéos restent sur ce téléphone', 'standalone mode: videos stay on this phone')
            : conn.state === 'connected' ? t('connecté à MOCAM Studio', 'connected to MOCAM Studio') : conn.detail ?? t('connexion…', 'connecting…')}
        </Text>
        <View style={{ flex: 1 }} />
        {recording ? (
          <View style={styles.rec}>
            <View style={styles.recDot} />
            <Text style={styles.recText}>REC {recSecs.toFixed(0)} s</Text>
          </View>
        ) : null}
      </View>

      <View
        style={[
          styles.bottomBar,
          { paddingBottom: 6 + insets.bottom, paddingLeft: 16 + insets.left, paddingRight: 16 + insets.right },
          faceMode ? styles.bottomBarFace : null,
        ]}
      >
        {lensSetup.options.length < 2 && !faceMode ? (
          <Pressable
            onPress={() => {
              if (lensSetup.used === 'front') return
              setBanner(lensReport)
              setTimeout(() => setBanner((x) => (x === lensReport ? null : x)), 15000)
            }}
            hitSlop={8}
          >
            <Text style={styles.small}>{lensSetup.used === 'front' ? t('Caméra avant : capture du visage', 'Front camera: face capture') : t("×1 : ce téléphone ne laisse pas l'app élargir le champ", "×1: this phone doesn't let the app widen the field")}</Text>
          </Pressable>
        ) : null}
        <View style={[styles.seg, lensSetup.options.length < 2 ? { display: 'none' } : null]}>
          {lensSetup.options.map((v) => {
            const on = Math.abs(v - lensSetup.fov) < 0.01
            return (
              <Pressable
                key={v}
                disabled={!!recording}
                onPress={() => setFov(v)}
                style={[styles.segBtn, on && styles.segOn, recording ? { opacity: 0.4 } : null]}
              >
                <Text style={[styles.segText, on && styles.segTextOn]}>{`×${num(v)}`}</Text>
              </Pressable>
            )
          })}
        </View>
        <Text style={styles.small}>
          {camStatus.fps ? `${camStatus.fps} ${t('i/s', 'fps')}` : `… ${t('i/s', 'fps')}`}
          {locked ? t('   exposition bloquée', '   exposure locked') : ''}
        </Text>
        {faceMode ? null : <View style={{ flex: 1 }} />}
        {upload ? <Text style={styles.small}>{t('Envoi', 'Sending')} {Math.round(upload.pct * 100)} %</Text> : null}
        {solo || clips.length ? (
          <Pressable
            disabled={!!recording}
            onPress={() => {
              refreshClips()
              setClipsOpen(true)
            }}
            style={[styles.smallBtn, recording ? { opacity: 0.4 } : null]}
          >
            <Text style={styles.smallBtnText}>
              {solo
                ? t(`Vidéos (${clips.length})`, `Videos (${clips.length})`)
                : t(`Vidéos autonomes (${clips.filter((c) => !c.meta.sent).length})`, `Standalone videos (${clips.filter((c) => !c.meta.sent).length})`)}
            </Text>
          </Pressable>
        ) : null}
        {solo ? null : (
          <Pressable
            disabled={!!recording}
            onPress={() => setFacing(faceMode ? 'back' : 'front')}
            style={[styles.smallBtn, faceMode ? styles.faceOn : null, recording ? { opacity: 0.4 } : null]}
          >
            <Text style={styles.smallBtnText}>{faceMode ? t('Visage : oui', 'Face: on') : t('Visage', 'Face')}</Text>
          </Pressable>
        )}
        <Pressable
          style={[styles.smallBtn, solo && recording ? { opacity: 0.4 } : null]}
          disabled={solo && !!recording}
          onPress={() => {
            void stop()
            stopPairing()
            onDisconnect()
          }}
        >
          <Text style={styles.smallBtnText}>{solo ? t('Quitter', 'Exit') : t('Déconnecter', 'Disconnect')}</Text>
        </Pressable>
      </View>

      {faceMode ? (
        <View style={[styles.faceRecWrap, { bottom: 120 + insets.bottom }]} pointerEvents="box-none">
          <Pressable
            accessibilityLabel={recording ? t("Arrêter l'enregistrement du visage", 'Stop recording the face') : t('Enregistrer le visage', 'Record the face')}
            disabled={conn.state !== 'connected' || (!recording && !!upload)}
            onPress={() => clientRef.current?.send({ t: 'face_record' })}
            style={[styles.faceRec, conn.state !== 'connected' ? { opacity: 0.4 } : null,
            ]}
          >
            <View style={recording ? styles.faceRecStop : styles.faceRecDot} />
          </Pressable>
          <Text style={styles.small}>
            {conn.state !== 'connected' ? t('Non connecté', 'Not connected') : recording ? t('Arrêter', 'Stop') : upload ? t('Envoi…', 'Sending…') : t('REC visage', 'REC face')}
          </Text>
        </View>
      ) : null}
      {solo && !faceMode ? (
        <View style={[styles.soloSide, { right: 16 + insets.right }]} pointerEvents="box-none">
          {role === 'follower' && follow.state === 'connected' ? (
            // suiveur : c'est le maître qui lance et arrête
            <View style={[styles.faceRec, { borderColor: recording ? '#ff3b30' : '#5aa9ff' }]}>
              <Text style={styles.beepText}>{recording ? 'REC' : t('Prêt', 'Ready')}</Text>
            </View>
          ) : (
            <Pressable
              accessibilityLabel={recording ? t("Arrêter l'enregistrement", 'Stop recording') : t('Enregistrer', 'Record')}
              onPress={() => void soloToggle()}
              style={styles.faceRec}
            >
              <View style={recording ? styles.faceRecStop : styles.faceRecDot} />
            </Pressable>
          )}
          {role !== 'follower' ? (
            <Pressable
              disabled={!!recording}
              onPress={() => void startPairing()}
              style={[styles.smallBtn, role === 'master' ? styles.faceOn : null, { backgroundColor: '#0008' }, recording ? { opacity: 0.4 } : null]}
            >
              <Text style={styles.smallBtnText}>
                {role === 'master'
                  ? t(`Jumelés : ${followers.length}`, `Paired: ${followers.length}`)
                  : t('Jumeler', 'Pair')}
              </Text>
            </Pressable>
          ) : null}
          {role !== 'follower' ? (
            <Pressable
              onPress={() => {
                masterRef.current?.send({ t: 'lock', on: !locked })
                void (locked ? unlock() : lock(true))
              }}
              style={[styles.smallBtn, locked ? styles.faceOn : null, { backgroundColor: '#0008' }]}
            >
              <Text style={styles.smallBtnText}>{locked ? t('Expo bloquée', 'Exposure locked') : t("Bloquer l'expo", 'Lock exposure')}</Text>
            </Pressable>
          ) : null}
        </View>
      ) : null}
      {solo && !recording && !clipsOpen && !pairOpen && clips.length === 0 ? (
        <View style={[styles.soloHelp, { left: 16 + insets.left }]} pointerEvents="none">
          <Text style={styles.soloHelpTitle}>{t('Filmer sans PC', 'Filming without a PC')}</Text>
          <Text style={styles.small}>
            {role === 'follower'
              ? t(
                  "Ce téléphone suit le maître : il filme quand le maître lance REC et s'arrête avec lui. Placez-le, puis ne touchez plus à rien.",
                  'This phone follows the lead phone: it films when the lead starts REC and stops with it. Place it, then leave it alone.',
                )
              : t(
                  "1. Touchez Jumeler : ce téléphone devient le maître et affiche un QR code.\n2. Sur chaque autre téléphone : écran de connexion de MOCAM, scannez ce QR code (même Wi-Fi, ou partage de connexion du maître).\n3. REC ici : tous les téléphones filment ensemble. Le bip de synchro part tout seul 2 s après, et juste avant l'arrêt.\n4. Plus tard, connectez chaque téléphone à MOCAM Studio et envoyez ses vidéos : celles filmées ensemble forment une prise.",
                  '1. Tap Pair: this phone becomes the lead and shows a QR code.\n2. On each other phone: MOCAM connection screen, scan that QR code (same Wi-Fi, or the lead phone’s hotspot).\n3. REC here: every phone films together. The sync beep plays by itself 2 s later, and just before the stop.\n4. Later, connect each phone to MOCAM Studio and send its videos: those filmed together make one take.',
                )}
          </Text>
        </View>
      ) : null}
      {pairOpen && pairInfo ? (
        <PairPanel
          info={pairInfo}
          followers={followers}
          insets={insets}
          onClose={() => setPairOpen(false)}
          onStop={stopPairing}
        />
      ) : null}
      {clipsOpen ? (
        <ClipsPanel
          clips={clips}
          solo={solo}
          connected={!solo && conn.state === 'connected'}
          busy={!!upload}
          insets={insets}
          onClose={() => setClipsOpen(false)}
          onSend={(c) => void sendClip(c)}
          onSendAll={() => void sendAllClips()}
          onDelete={(c) => {
            deleteClip(c)
            refreshClips()
          }}
          onShare={async (c) => {
            try {
              if (!(await Sharing.isAvailableAsync())) throw new Error(t('partage indisponible', 'sharing unavailable'))
              await Sharing.shareAsync(c.video.uri, {
                mimeType: 'video/mp4',
                UTI: 'public.mpeg-4',
                dialogTitle: c.id,
              })
            } catch (e) {
              flash(t(`Partage impossible : ${String(e)}`, `Couldn't share: ${String(e)}`))
            }
          }}
        />
      ) : null}
      {banner ? (
        <View style={styles.banner}>
          <Text style={styles.text}>{banner}</Text>
        </View>
      ) : null}
      {identify ? (
        <View style={styles.identify}>
          <Text style={styles.identifyText}>{settings.name}</Text>
        </View>
      ) : null}
    </View>
  )
}

// ============================================================================ cadrage

/** Android : vidéo en 4:3 (tout le capteur, comme l'aperçu). */
const FULL_SENSOR = Platform.OS === 'android'

/** Format (grand côté / petit côté) de la vidéo ; 16:9 ou 4:3 par défaut. */
function videoAspect(res?: { width: number; height: number } | null): number {
  if (res && res.width > 0 && res.height > 0) return Math.max(res.width, res.height) / Math.min(res.width, res.height)
  return FULL_SENSOR ? 4 / 3 : 16 / 9
}

/** Recadre une image (déjà à l'endroit) au format de la vidéo, au centre. */
async function cropToAspect(img: Image, aspect: number): Promise<Image> {
  const landscape = img.width >= img.height
  const long = landscape ? img.width : img.height
  const short = landscape ? img.height : img.width
  const ia = long / short
  if (Math.abs(ia - aspect) / aspect < 0.02) return img
  let w = img.width
  let h = img.height
  if (ia < aspect) {
    // image plus « carrée » que la vidéo : on retire des bandes sur le petit côté
    if (landscape) h = Math.round(img.width / aspect)
    else w = Math.round(img.height / aspect)
  } else if (landscape) w = Math.round(img.height * aspect)
  else h = Math.round(img.width * aspect)
  const x = Math.round((img.width - w) / 2)
  const y = Math.round((img.height - h) / 2)
  return img.cropAsync(x, y, x + w, y + h)
}

type Rect = { left: number; top: number; width: number; height: number }

/** Zone réellement filmée dans l'aperçu affiché en « contain », et bandes à assombrir. */
function recordedArea(
  view: { width: number; height: number },
  previewAspect: number,
  vAspect: number,
): { frame: Rect; masks: Rect[] } | null {
  if (!view.width || !view.height || !previewAspect || Math.abs(previewAspect - vAspect) / vAspect < 0.02) return null
  const landscape = view.width >= view.height
  // aperçu affiché en entier, centré
  const pa = landscape ? previewAspect : 1 / previewAspect
  let pw = view.width
  let ph = pw / pa
  if (ph > view.height) {
    ph = view.height
    pw = ph * pa
  }
  const px = (view.width - pw) / 2
  const py = (view.height - ph) / 2
  const va = landscape ? vAspect : 1 / vAspect
  let fw = pw
  let fh = fw / va
  if (fh > ph) {
    fh = ph
    fw = fh * va
  }
  const frame = { left: px + (pw - fw) / 2, top: py + (ph - fh) / 2, width: fw, height: fh }
  const masks: Rect[] =
    fw < pw - 1
      ? [
          { left: px, top: py, width: frame.left - px, height: ph },
          { left: frame.left + fw, top: py, width: px + pw - frame.left - fw, height: ph },
        ]
      : [
          { left: px, top: py, width: pw, height: frame.top - py },
          { left: px, top: frame.top + fh, width: pw, height: py + ph - frame.top - fh },
        ]
  return { frame, masks }
}

// ============================================================================ UI

// ============================================================================ jumelage (maître)

function QrCode({ value, size }: { value: string; size: number }) {
  const rows = useMemo(() => {
    const q = qrcode(0, 'M')
    q.addData(value)
    q.make()
    const n = q.getModuleCount()
    const out: [number, number][][] = []
    for (let r = 0; r < n; r++) {
      // modules noirs regroupés par segments, pour dessiner peu de vues
      const segs: [number, number][] = []
      let c = 0
      while (c < n) {
        if (q.isDark(r, c)) {
          const c0 = c
          while (c < n && q.isDark(r, c)) c++
          segs.push([c0, c - c0])
        } else c++
      }
      out.push(segs)
    }
    return { n, out }
  }, [value])
  const cell = Math.floor(size / (rows.n + 8))
  const pad = cell * 4
  return (
    <View style={{ width: cell * rows.n + pad * 2, height: cell * rows.n + pad * 2, backgroundColor: '#fff', padding: pad }}>
      {rows.out.map((segs, r) =>
        segs.map(([c0, len]) => (
          <View key={`${r}-${c0}`} style={{ position: 'absolute', left: pad + c0 * cell, top: pad + r * cell, width: len * cell, height: cell, backgroundColor: '#000' }} />
        )),
      )}
    </View>
  )
}

function PairPanel({
  info,
  followers,
  insets,
  onClose,
  onStop,
}: {
  info: PairInfo
  followers: Follower[]
  insets: { left: number; right: number; top: number; bottom: number }
  onClose: () => void
  onStop: () => void
}) {
  const { height } = useWindowDimensions()
  return (
    <View style={[styles.panel, styles.row, { paddingTop: 12 + insets.top, paddingLeft: 16 + insets.left, paddingRight: 16 + insets.right, paddingBottom: 12 + insets.bottom, gap: 20, alignItems: 'center' }]}>
      <QrCode value={pairQrValue(info)} size={Math.min(height - 40 - insets.top - insets.bottom, 340)} />
      <View style={{ flex: 1, gap: 8 }}>
        <Text style={styles.panelTitle}>{t('Ce téléphone est le maître', 'This phone is the lead')}</Text>
        <Text style={styles.small}>
          {t(
            "Sur chaque autre téléphone (iPhone ou Android) : ouvrez MOCAM et scannez ce QR code depuis l'écran de connexion. Les téléphones doivent être sur le même Wi-Fi, ou sur le partage de connexion de ce téléphone.",
            'On each other phone (iPhone or Android): open MOCAM and scan this QR code from the connection screen. The phones must be on the same Wi-Fi, or on this phone’s hotspot.',
          )}
        </Text>
        <Text style={styles.small}>{`${info.hosts.join(', ')} : ${info.port}`}</Text>
        <Text style={[styles.clipName, { marginTop: 6 }]}>
          {followers.length
            ? t(`Jumelés (${followers.length})`, `Paired (${followers.length})`)
            : t('En attente des autres téléphones…', 'Waiting for the other phones…')}
        </Text>
        {followers.map((f) => (
          <Text key={f.id} style={styles.small}>
            {`• ${f.name}  (${f.platform === 'ios' ? 'iPhone' : f.platform === 'android' ? 'Android' : f.platform}${f.model ? ' ' + f.model : ''})${f.recording ? '  ● REC' : ''}`}
          </Text>
        ))}
        <View style={{ flexDirection: 'row', gap: 10, marginTop: 10 }}>
          <Pressable onPress={onClose} style={[styles.smallBtn, styles.faceOn]}>
            <Text style={styles.smallBtnText}>{t('Fermer', 'Close')}</Text>
          </Pressable>
          <Pressable onPress={onStop} style={styles.smallBtn}>
            <Text style={styles.smallBtnText}>{t('Arrêter le jumelage', 'Stop pairing')}</Text>
          </Pressable>
        </View>
      </View>
    </View>
  )
}

// ============================================================================ vidéos du mode autonome

function fmtSize(b?: number) {
  if (!b) return ''
  return b > 1e9 ? `${num(Math.round(b / 1e8) / 10)} ${t('Go', 'GB')}` : `${Math.round(b / 1e6)} ${t('Mo', 'MB')}`
}

function fmtDate(ms: number) {
  if (!ms) return ''
  const d = new Date(ms)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getDate())}/${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

function ClipsPanel({
  clips,
  solo,
  connected,
  busy,
  insets,
  onClose,
  onSend,
  onSendAll,
  onDelete,
  onShare,
}: {
  clips: LocalClip[]
  solo: boolean
  connected: boolean
  busy: boolean
  insets: { left: number; right: number; top: number; bottom: number }
  onClose: () => void
  onSend: (c: LocalClip) => void
  onSendAll: () => void
  onDelete: (c: LocalClip) => void
  onShare: (c: LocalClip) => void
}) {
  const [confirm, setConfirm] = useState<string | null>(null)
  const unsent = clips.filter((c) => !c.meta.sent).length
  let free = ''
  try {
    free = fmtSize(Paths.availableDiskSpace)
  } catch {
    free = ''
  }
  return (
    <View style={[styles.panel, { paddingTop: 12 + insets.top, paddingLeft: 16 + insets.left, paddingRight: 16 + insets.right, paddingBottom: 12 + insets.bottom }]}>
      <View style={styles.panelHead}>
        <Text style={styles.panelTitle}>{t('Vidéos sur ce téléphone', 'Videos on this phone')}</Text>
        <View style={{ flex: 1 }} />
        {connected && unsent ? (
          <Pressable disabled={busy} onPress={onSendAll} style={[styles.smallBtn, styles.faceOn, busy ? { opacity: 0.4 } : null]}>
            <Text style={styles.smallBtnText}>{t(`Tout envoyer à MOCAM Studio (${unsent})`, `Send all to MOCAM Studio (${unsent})`)}</Text>
          </Pressable>
        ) : null}
        <Pressable onPress={onClose} style={styles.smallBtn} hitSlop={8}>
          <Text style={styles.smallBtnText}>{t('Fermer', 'Close')}</Text>
        </Pressable>
      </View>
      <Text style={styles.small}>
        {solo
          ? t(
              "Pour les traiter : connectez ce téléphone à MOCAM Studio (scannez le QR code), ouvrez Vidéos autonomes et envoyez-les. Ou partagez-les vers le PC, puis Prises › Importer des vidéos dans le Studio.",
              'To process them: connect this phone to MOCAM Studio (scan the QR code), open Standalone videos and send them. Or share them to the PC, then Takes › Import videos in the Studio.',
            )
          : t(
              'Le Studio range chaque vidéo dans la prise filmée au même moment par les autres téléphones.',
              'The Studio files each video in the take filmed at the same time by the other phones.',
            )}
        {free ? t(`  Espace libre : ${free}.`, `  Free space: ${free}.`) : ''}
      </Text>
      <ScrollView style={{ flex: 1, marginTop: 8 }}>
        {clips.length === 0 ? (
          <Text style={[styles.text, { marginTop: 20 }]}>{t('Aucune vidéo pour l\'instant.', 'No videos yet.')}</Text>
        ) : null}
        {clips.map((c) => (
          <View key={c.id} style={styles.clipRow}>
            <View style={{ flex: 1 }}>
              <Text style={styles.clipName}>{c.id}</Text>
              <Text style={styles.small}>
                {[fmtDate(c.meta.started_at_ms), c.meta.duration_s ? `${num(Math.round(c.meta.duration_s))} s` : '',
                  fmtSize(c.meta.size), c.meta.sent ? t('envoyée au Studio', 'sent to the Studio') : ''].filter(Boolean).join(' · ')}
              </Text>
            </View>
            {connected ? (
              <Pressable disabled={busy} onPress={() => onSend(c)} style={[styles.smallBtn, busy ? { opacity: 0.4 } : null]}>
                <Text style={styles.smallBtnText}>{c.meta.sent ? t('Renvoyer', 'Send again') : t('Envoyer', 'Send')}</Text>
              </Pressable>
            ) : null}
            <Pressable onPress={() => onShare(c)} style={styles.smallBtn}>
              <Text style={styles.smallBtnText}>{t('Partager', 'Share')}</Text>
            </Pressable>
            {confirm === c.id ? (
              <Pressable onPress={() => { setConfirm(null); onDelete(c) }} style={[styles.smallBtn, { borderColor: '#ff5252', backgroundColor: '#ff525233' }]}>
                <Text style={styles.smallBtnText}>{t('Confirmer', 'Confirm')}</Text>
              </Pressable>
            ) : (
              <Pressable onPress={() => setConfirm(c.id)} style={styles.smallBtn}>
                <Text style={styles.smallBtnText}>{t('Supprimer', 'Delete')}</Text>
              </Pressable>
            )}
          </View>
        ))}
      </ScrollView>
    </View>
  )
}

function Btn({ label, onPress }: { label: string; onPress: () => void }) {
  return (
    <Pressable style={({ pressed }) => [styles.btn, pressed && { opacity: 0.7 }]} onPress={onPress}>
      <Text style={styles.btnText}>{label}</Text>
    </Pressable>
  )
}

const styles = StyleSheet.create({
  full: { flex: 1, backgroundColor: '#000' },
  row: { flex: 1, flexDirection: 'row', backgroundColor: '#111' },
  center: { flex: 1, alignItems: 'center', justifyContent: 'center', backgroundColor: '#111', padding: 24 },
  scanBox: { flex: 3, backgroundColor: '#000', alignItems: 'center', justifyContent: 'center' },
  scanFrame: { width: 220, height: 220, borderWidth: 3, borderColor: '#fff', borderRadius: 16, opacity: 0.8 },
  scanHint: { position: 'absolute', bottom: 16, color: '#fff', fontSize: 15, backgroundColor: '#0008', padding: 6 },
  side: { flex: 2, padding: 20, justifyContent: 'center' },
  sideContent: { flexGrow: 1, padding: 20, justifyContent: 'center' },
  title: { color: '#fff', fontSize: 28, fontWeight: '700', marginBottom: 12 },
  logo: { width: 124, height: 64, marginBottom: 14 },
  label: { color: '#bbb', fontSize: 14, marginBottom: 4 },
  input: {
    color: '#fff',
    fontSize: 18,
    borderWidth: 1,
    borderColor: '#555',
    borderRadius: 8,
    paddingHorizontal: 10,
    paddingVertical: 8,
    marginBottom: 6,
  },
  text: { color: '#fff', fontSize: 16, textAlign: 'center', marginBottom: 16 },
  small: { color: '#ddd', fontSize: 13 },
  btn: { backgroundColor: '#2f6fed', borderRadius: 10, paddingVertical: 12, paddingHorizontal: 18, marginTop: 10, alignItems: 'center' },
  btnText: { color: '#fff', fontSize: 16, fontWeight: '600' },
  topBar: {
    position: 'absolute', top: 0, left: 0, right: 0, flexDirection: 'row', alignItems: 'center',
    paddingHorizontal: 16, paddingVertical: 8, backgroundColor: '#0009', gap: 10,
  },
  bottomBar: {
    position: 'absolute', bottom: 0, left: 0, right: 0, flexDirection: 'row', alignItems: 'center',
    paddingHorizontal: 16, paddingVertical: 6, backgroundColor: '#0009', gap: 12,
  },
  dot: { width: 12, height: 12, borderRadius: 6 },
  camName: { color: '#fff', fontSize: 20, fontWeight: '700' },
  rec: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  recDot: { width: 14, height: 14, borderRadius: 7, backgroundColor: '#ff3b30' },
  link: { color: '#5aa9ff', fontSize: 13, marginTop: 12, textDecorationLine: 'underline' },
  faceOn: { borderColor: '#3ddc84', backgroundColor: '#3ddc8433' },
  faceRecWrap: { position: 'absolute', left: 0, right: 0, alignItems: 'center', gap: 8 },
  bottomBarFace: { flexWrap: 'wrap', justifyContent: 'center', rowGap: 8, paddingTop: 10 },
  faceRec: {
    width: 76, height: 76, borderRadius: 38, borderWidth: 4, borderColor: '#fff',
    alignItems: 'center', justifyContent: 'center', backgroundColor: '#0006',
  },
  faceRecDot: { width: 56, height: 56, borderRadius: 28, backgroundColor: '#ff3b30' },
  faceRecStop: { width: 30, height: 30, borderRadius: 6, backgroundColor: '#ff3b30' },
  soloSide: { position: 'absolute', top: 0, bottom: 0, justifyContent: 'center', alignItems: 'center', gap: 14 },
  beepBtn: {
    width: 64, height: 64, borderRadius: 32, borderWidth: 3, borderColor: '#5aa9ff',
    alignItems: 'center', justifyContent: 'center', backgroundColor: '#0008',
  },
  beepText: { color: '#fff', fontSize: 16, fontWeight: '700' },
  soloHelp: { position: 'absolute', top: 56, maxWidth: 420, backgroundColor: '#000b', borderRadius: 10, padding: 12, gap: 6 },
  soloHelpTitle: { color: '#fff', fontSize: 15, fontWeight: '700' },
  panel: { position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, backgroundColor: '#11141bf2' },
  panelTitle: { color: '#fff', fontSize: 18, fontWeight: '700' },
  panelHead: { flexDirection: 'row', alignItems: 'center', gap: 10, marginBottom: 6 },
  clipRow: { flexDirection: 'row', alignItems: 'center', gap: 8, paddingVertical: 10, borderBottomWidth: 1, borderBottomColor: '#ffffff1a' },
  clipName: { color: '#fff', fontSize: 15, fontWeight: '600' },
  recText: { color: '#ff3b30', fontSize: 18, fontWeight: '700' },
  smallBtn: { borderWidth: 1, borderColor: '#aaa', borderRadius: 6, paddingHorizontal: 10, paddingVertical: 4 },
  smallBtnText: { color: '#fff', fontSize: 13 },
  banner: { position: 'absolute', top: 60, alignSelf: 'center', backgroundColor: '#000c', borderRadius: 8, padding: 10 },
  identify: { position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, backgroundColor: '#2f6fedcc', alignItems: 'center', justifyContent: 'center' },
  identifyText: { color: '#fff', fontSize: 96, fontWeight: '800' },
  mask: { position: 'absolute', backgroundColor: '#000a' },
  seg: { flexDirection: 'row', backgroundColor: '#000a', borderRadius: 18, padding: 3, gap: 2 },
  segBtn: { paddingHorizontal: 12, paddingVertical: 6, borderRadius: 15 },
  segOn: { backgroundColor: '#ffd54f' },
  segText: { color: '#fff', fontSize: 15, fontWeight: '600' },
  segTextOn: { color: '#111' },
  frameGuide: { position: 'absolute', borderWidth: 2, borderColor: '#ffd54f' },
})
