/**
 * ContinuousVoiceController
 *
 * Single authoritative voice loop for JARVIS:
 *  - Mode 1 (PRIMARY — Server STT via `/api/voice/stt` / ElevenLabs Scribe v2):
 *      Opens ONE single microphone stream, runs a lightweight Web Audio RMS
 *      Voice Activity Detector (VAD), records utterances with MediaRecorder,
 *      auto-submits after ~950ms of silence (or 12s max), transcribes in
 *      ~300–800ms, dispatches `voice_turn`, speaks reply via SpeechSynthesis,
 *      and automatically returns to LISTENING. Works reliably across Chrome,
 *      Edge, Brave, Firefox, and automated Chrome without Google Web Speech quirks!
 *  - Mode 2 (FALLBACK — Browser SpeechRecognition):
 *      Used automatically when `/api/voice/capabilities` reports no server STT key.
 *  - Exposes `getAudioLevel()` so NeuralOrb visualizes the REAL shared mic
 *    stream WITHOUT opening a second conflicting `getUserMedia` handle!
 */

import { ttsManager } from './ttsManager'

export type VoiceSessionState =
  | 'IDLE'
  | 'LISTENING'
  | 'TRANSCRIBING'
  | 'ROUTING'
  | 'EXECUTING'
  | 'OBSERVING'
  | 'SPEAKING'
  | 'INTERRUPTED'
  | 'ENDING'
  | 'ENDED'
  | 'ERROR'

export interface VoiceEventRecord {
  id: string
  time: number
  event: string
  detail?: string
}

export interface VoiceLatencies {
  speechEndToFinalMs: number | null
  finalToRouterMs: number | null
  responseToTtsStartMs: number | null
}

export interface VoiceDebugData {
  state: VoiceSessionState
  isActive: boolean
  recognitionRunning: boolean
  generation: number
  currentTranscript: string
  interimTranscript: string
  normalizedTranscript: string
  routerType: string
  intent: string
  entity: string
  confidence: number
  execution: string
  verification: string
  activeApplication: string
  currentDirectory: string
  taskId: string
  currentStep: string
  currentTask: string
  ttsStatus: 'IDLE' | 'SPEAKING' | 'ERROR'
  errorMessage: string | null
  recentEvents: VoiceEventRecord[]
  latencies: VoiceLatencies
}

const TERMINATION_PHRASES = new Set([
  'bye jarvis',
  'goodbye jarvis',
  'bye',
  'goodbye',
  'stop listening',
  'end session',
  'terminate session',
  'stop voice',
  'turn off voice',
  'disable voice',
  'exit voice',
  'quit voice',
  'see you later',
  'that is all',
  'thats all',
])

export function cleanVoiceText(raw: string): string {
  if (!raw) return ''
  return raw
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/https?:\/\/\S+/g, ' ')
    .replace(/[#*_~|>]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 600)
}

export class ContinuousVoiceController {
  private state: VoiceSessionState = 'IDLE'
  private isActive = false
  private recognitionRunning = false
  private userExplicitlyStopped = false
  private isCurrentlyEnding = false
  private generation = 0

  private sttMode: 'server' | 'browser' = 'browser'
  private currentAudioLevel = 0

  // Shared single-mic MediaRecorder + VAD state (Mode 1)
  private micStream: MediaStream | null = null
  private audioCtx: AudioContext | null = null
  private analyser: AnalyserNode | null = null
  private silentSink: GainNode | null = null
  private vadFreqData: Uint8Array<ArrayBuffer> | null = null
  private selectedDeviceId = ''
  private activeMicLabel = ''
  private activeMicMuted = false
  private lastRms = 0
  private vadTimer: any = null
  private mediaRecorder: MediaRecorder | null = null
  private recordedChunks: Blob[] = []
  private isCapturingUtterance = false
  private isUploadingUtterance = false
  private utteranceStartedAt = 0
  private lastSpeechAt = 0
  private consecutiveSpeechFrames = 0
  private bargeInFrames = 0
  private speakingStartedAt = 0
  private noiseFloor = 0.015

  // Fallback SpeechRecognition state (Mode 2)
  private recognition: any = null
  private restartTimeout: any = null
  private keepAliveInterval: any = null
  private networkRetryCount = 0

  // Diagnostics
  private currentTranscript = ''
  private interimTranscript = ''
  private normalizedTranscript = ''
  private routerType = 'NONE'
  private intent = 'none'
  private entity = ''
  private confidence = 0
  private execution = ''
  private verification = ''
  private activeApplication = ''
  private currentDirectory = ''
  private taskId = ''
  private currentStep = ''
  private currentTask = 'none'
  private ttsStatus: 'IDLE' | 'SPEAKING' | 'ERROR' = 'IDLE'
  private errorMessage: string | null = null
  private recentEvents: VoiceEventRecord[] = []
  private latencies: VoiceLatencies = {
    speechEndToFinalMs: null,
    finalToRouterMs: null,
    responseToTtsStartMs: null,
  }
  private speechEndTimestamp: number | null = null
  private finalTranscriptTimestamp: number | null = null
  private responseTimestamp: number | null = null
  private ttsStartTimestamp: number | null = null

  private sendVoiceTurnFn: ((text: string, generation: number) => void) | null = null
  private sendVoiceBargeInFn: ((generation: number) => void) | null = null

  private stateSubscribers: Set<(state: VoiceSessionState) => void> = new Set()
  private debugSubscribers: Set<(debugData: VoiceDebugData) => void> = new Set()

  constructor() {
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      window.speechSynthesis.onvoiceschanged = () => window.speechSynthesis.getVoices()
      window.speechSynthesis.getVoices()
    }
  }

  /** Live smoothed mic RMS [0..1] for NeuralOrb visualization (zero extra mic handles). */
  public getAudioLevel(): number {
    return this.currentAudioLevel
  }

  public getMicDiagnostics(): {
    deviceId: string
    label: string
    muted: boolean
    rms: number
    ctxState: string
    capturing: boolean
    mode: 'server' | 'browser'
  } {
    return {
      deviceId: this.selectedDeviceId,
      label: this.activeMicLabel,
      muted: this.activeMicMuted,
      rms: this.lastRms,
      ctxState: this.audioCtx?.state || 'none',
      capturing: this.isCapturingUtterance,
      mode: this.sttMode,
    }
  }

  /** Switch live microphone input (e.g. Realtek Array vs External Mic). */
  public async setMicDevice(deviceId: string): Promise<void> {
    this.selectedDeviceId = deviceId
    if (this.isActive && this.sttMode === 'server') {
      await this.startServerVadLoop()
    }
  }

  /** Manual push-to-talk / force-send bypassing auto-VAD if a mic is very quiet. */
  public toggleManualCapture(): void {
    if (!this.isActive || this.sttMode !== 'server') return
    if (this.isCapturingUtterance) {
      this.finishUtteranceRecording()
    } else if (!this.isUploadingUtterance) {
      this.beginUtteranceRecording(Date.now())
    }
  }

  /** Manually flush the current utterance (or force-start/stop capture). */
  public sendNow(): void {
    if (!this.isActive || this.sttMode !== 'server') return
    if (this.isCapturingUtterance) {
      this.finishUtteranceRecording()
    }
  }

  public updateDiagnosticData(data: Partial<VoiceDebugData>): void {
    Object.assign(this, data)
    this.notifySubscribers()
  }

  public setSendFunctions(
    sendVoiceTurn: (text: string, generation: number) => void,
    sendVoiceBargeIn: (generation: number) => void
  ): void {
    this.sendVoiceTurnFn = sendVoiceTurn
    this.sendVoiceBargeInFn = sendVoiceBargeIn
  }

  public subscribe(fn: (state: VoiceSessionState) => void): () => void {
    this.stateSubscribers.add(fn)
    fn(this.state)
    return () => this.stateSubscribers.delete(fn)
  }

  public subscribeDebug(fn: (debugData: VoiceDebugData) => void): () => void {
    this.debugSubscribers.add(fn)
    fn(this.getDebugData())
    return () => this.debugSubscribers.delete(fn)
  }

  public getState(): VoiceSessionState {
    return this.state
  }

  public getGeneration(): number {
    return this.generation
  }

  public getDebugData(): VoiceDebugData {
    return {
      state: this.state,
      isActive: this.isActive,
      recognitionRunning: this.recognitionRunning,
      generation: this.generation,
      currentTranscript: this.currentTranscript,
      interimTranscript: this.interimTranscript,
      normalizedTranscript: this.normalizedTranscript,
      routerType: this.routerType,
      intent: this.intent,
      entity: this.entity,
      confidence: this.confidence,
      execution: this.execution,
      verification: this.verification,
      activeApplication: this.activeApplication,
      currentDirectory: this.currentDirectory,
      taskId: this.taskId,
      currentStep: this.currentStep,
      currentTask: this.currentTask,
      ttsStatus: this.ttsStatus,
      errorMessage: this.errorMessage,
      recentEvents: [...this.recentEvents],
      latencies: { ...this.latencies },
    }
  }

  private setState(newState: VoiceSessionState): void {
    this.state = newState
    this.notifySubscribers()
  }

  private notifySubscribers(): void {
    const data = this.getDebugData()
    this.stateSubscribers.forEach((fn) => {
      try {
        fn(this.state)
      } catch (err) {
        console.error('Error in state subscriber:', err)
      }
    })
    this.debugSubscribers.forEach((fn) => {
      try {
        fn(data)
      } catch (err) {
        console.error('Error in debug subscriber:', err)
      }
    })
  }

  private addEvent(name: string, detail?: string): void {
    this.recentEvents.unshift({
      id: `ev-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      time: Date.now(),
      event: name,
      detail,
    })
    if (this.recentEvents.length > 25) this.recentEvents.pop()
    this.notifySubscribers()
  }

  // --------------------------------------------------------------------------
  // Session Start / Stop
  // --------------------------------------------------------------------------

  private async detectSttMode(): Promise<'server' | 'browser'> {
    try {
      const resp = await fetch('/api/voice/capabilities', { cache: 'no-store' })
      if (resp.ok) {
        const data = await resp.json()
        if (data?.stt_available && typeof MediaRecorder !== 'undefined') {
          return 'server'
        }
      }
    } catch {
      // Fallback cleanly to browser SpeechRecognition
    }
    return 'browser'
  }

  public async startSession(): Promise<boolean> {
    if (typeof window === 'undefined') return false

    this.userExplicitlyStopped = false
    this.isCurrentlyEnding = false
    this.errorMessage = null
    this.networkRetryCount = 0
    this.currentTranscript = ''
    this.interimTranscript = ''

    this.sttMode = await this.detectSttMode()
    this.addEvent('STT_MODE', this.sttMode === 'server' ? 'server_stt' : 'browser')

    if (this.sttMode === 'server') {
      return this.startServerVadLoop()
    }

    // Fallback: Browser SpeechRecognition
    const SpeechRecognition =
      (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition
    if (!SpeechRecognition) {
      this.abortForError('Voice STT is unavailable in this browser. Configure ElevenLabs or use Chrome/Edge.')
      return false
    }

    this.isActive = true
    this.generation = 1
    this.addEvent('SESSION_START', 'browser')
    return this.initAndStartRecognition()
  }

  public reportError(message: string): void {
    this.errorMessage = message
    this.isActive = false
    this.setState('ERROR')
    this.addEvent('ERROR', message)
  }

  private abortForError(message: string): void {
    this.userExplicitlyStopped = true
    this.isActive = false
    this.isCurrentlyEnding = false
    this.teardownServerVad()
    this.stopRecognitionCleanly()
    if (this.restartTimeout) {
      clearTimeout(this.restartTimeout)
      this.restartTimeout = null
    }
    this.errorMessage = message
    this.setState('ERROR')
    this.addEvent('ERROR', message)
  }

  public stopSession(): void {
    this.userExplicitlyStopped = true
    this.isActive = false
    this.isCurrentlyEnding = false

    if (this.restartTimeout) {
      clearTimeout(this.restartTimeout)
      this.restartTimeout = null
    }
    if (this.keepAliveInterval) {
      clearInterval(this.keepAliveInterval)
      this.keepAliveInterval = null
    }

    this.teardownServerVad()
    this.stopRecognitionCleanly()
    ttsManager.stop()
    this.ttsStatus = 'IDLE'
    this.currentAudioLevel = 0
    this.setState('ENDED')
    this.addEvent('SESSION_END')
  }

  // --------------------------------------------------------------------------
  // Mode 1: Single-Mic MediaRecorder + RMS VAD -> POST /api/voice/stt
  // --------------------------------------------------------------------------

  private pickMimeType(): string {
    if (typeof MediaRecorder === 'undefined') return 'audio/webm'
    for (const candidate of [
      'audio/webm;codecs=opus',
      'audio/webm',
      'audio/ogg;codecs=opus',
      'audio/mp4',
    ]) {
      if (MediaRecorder.isTypeSupported?.(candidate)) return candidate
    }
    return ''
  }

  private async startServerVadLoop(): Promise<boolean> {
    this.teardownServerVad()
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        this.abortForError('Microphone API is not available in this browser.')
        return false
      }
      const baseConstraints: MediaTrackConstraints = {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      }
      const audioConstraint: MediaTrackConstraints = this.selectedDeviceId
        ? { deviceId: { exact: this.selectedDeviceId }, ...baseConstraints }
        : baseConstraints
      try {
        this.micStream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraint })
      } catch (constraintErr) {
        if (this.selectedDeviceId) {
          this.micStream = await navigator.mediaDevices.getUserMedia({
            audio: { deviceId: { exact: this.selectedDeviceId } },
          })
        } else {
          throw constraintErr
        }
      }
      const track = this.micStream.getAudioTracks()[0]
      this.activeMicLabel = track?.label || 'Default microphone'
      this.activeMicMuted = Boolean(track?.muted)
      if (track) {
        track.onmute = () => {
          this.activeMicMuted = true
          this.addEvent('MIC_MUTED', track.label || 'mic')
        }
        track.onunmute = () => {
          this.activeMicMuted = false
          this.addEvent('MIC_UNMUTED', track.label || 'mic')
        }
      }
      const AudioCtx = window.AudioContext || (window as any).webkitAudioContext
      this.audioCtx = new AudioCtx()
      if (this.audioCtx.state === 'suspended') {
        await this.audioCtx.resume().catch(() => {})
      }
      const source = this.audioCtx.createMediaStreamSource(this.micStream)
      this.analyser = this.audioCtx.createAnalyser()
      this.analyser.fftSize = 512
      // Connect through a zero-gain sink to destination so Chromium/Comet
      // ALWAYS pulls frames through the Web Audio graph without feedback!
      this.silentSink = this.audioCtx.createGain()
      this.silentSink.gain.value = 0
      source.connect(this.analyser)
      this.analyser.connect(this.silentSink)
      this.silentSink.connect(this.audioCtx.destination)
      this.vadFreqData = new Uint8Array(new ArrayBuffer(this.analyser.fftSize))
    } catch (err: any) {
      if (err?.name === 'NotAllowedError' || err?.name === 'PermissionDeniedError') {
        this.abortForError('Microphone permission is blocked. Allow mic access in browser settings.')
      } else if (err?.name === 'NotFoundError' || err?.name === 'DevicesNotFoundError') {
        this.abortForError('No microphone was detected on this device.')
      } else {
        this.abortForError(`Microphone error: ${err?.message || 'unable to start'}`)
      }
      return false
    }

    this.isActive = true
    this.recognitionRunning = true
    this.generation = 1
    this.noiseFloor = 0.005
    this.interimTranscript = 'Speak now...'
    this.setState('LISTENING')
    this.addEvent('SESSION_START', 'local_whisper_rms_vad')

    // 40ms time-domain RMS VAD polling loop
    this.vadTimer = setInterval(() => this.pollVadFrame(), 40)
    return true
  }

  private teardownServerVad(): void {
    if (this.vadTimer) {
      clearInterval(this.vadTimer)
      this.vadTimer = null
    }
    if (this.mediaRecorder && this.mediaRecorder.state !== 'inactive') {
      try {
        this.mediaRecorder.ondataavailable = null
        this.mediaRecorder.onstop = null
        this.mediaRecorder.stop()
      } catch {
        // ignore
      }
    }
    this.mediaRecorder = null
    this.recordedChunks = []
    this.isCapturingUtterance = false
    this.isUploadingUtterance = false
    this.consecutiveSpeechFrames = 0
    this.bargeInFrames = 0
    this.speakingStartedAt = 0
    if (this.micStream) {
      this.micStream.getTracks().forEach((t) => t.stop())
      this.micStream = null
    }
    if (this.silentSink) {
      try {
        this.silentSink.disconnect()
      } catch {
        // ignore
      }
      this.silentSink = null
    }
    if (this.audioCtx) {
      this.audioCtx.close().catch(() => {})
      this.audioCtx = null
    }
    this.analyser = null
    this.vadFreqData = null
    this.lastRms = 0
    this.activeMicMuted = false
    this.recognitionRunning = false
    this.currentAudioLevel = 0
  }

  private pollVadFrame(): void {
    if (!this.isActive || this.userExplicitlyStopped || !this.analyser || !this.vadFreqData) {
      return
    }
    if (this.audioCtx && this.audioCtx.state === 'suspended') {
      void this.audioCtx.resume().catch(() => {})
    }
    // TRUE time-domain RMS (fixes full-spectrum FFT average missing 300-3400Hz speech!)
    this.analyser.getByteTimeDomainData(this.vadFreqData)
    let sumSq = 0
    for (let i = 0; i < this.vadFreqData.length; i++) {
      const sample = (this.vadFreqData[i] - 128) / 128
      sumSq += sample * sample
    }
    const rms = Math.sqrt(sumSq / this.vadFreqData.length)
    this.lastRms = rms
    // Scale for orb & UI mic bar visibility (normal speech ~0.02-0.2 -> 0.16-1.0)
    this.currentAudioLevel = Math.min(1, rms * 10.0)

    const now = Date.now()
    const speechThreshold = Math.max(0.014, Math.min(0.06, this.noiseFloor * 2.5))

    // Gemini-Live / ChatGPT-Voice style real-time barge-in:
    // Keep monitoring the mic while Jarvis is speaking or working so the user
    // can interrupt naturally and have their new sentence captured from word 1!
    if (this.state === 'SPEAKING' || this.ttsStatus === 'SPEAKING') {
      // Grace period avoids self-triggering on initial speaker-open pop.
      if (this.speakingStartedAt && now - this.speakingStartedAt < 280) {
        this.bargeInFrames = 0
        return
      }
      const bargeThreshold = Math.max(0.032, speechThreshold * 2.1)
      if (rms >= bargeThreshold) {
        this.bargeInFrames += 1
        if (this.bargeInFrames >= 4 && !this.isUploadingUtterance) {
          this.bargeInFrames = 0
          this.interruptAndListen(now)
        }
      } else {
        this.bargeInFrames = 0
      }
      return
    }

    if (this.state === 'EXECUTING' || this.state === 'ROUTING' || this.state === 'OBSERVING') {
      if (this.isUploadingUtterance) {
        this.bargeInFrames = 0
        return
      }
      const interruptThreshold = Math.max(0.024, speechThreshold * 1.5)
      if (rms >= interruptThreshold) {
        this.bargeInFrames += 1
        if (this.bargeInFrames >= 3) {
          this.bargeInFrames = 0
          this.interruptAndListen(now)
        }
      } else {
        this.bargeInFrames = 0
      }
      return
    }

    if (this.state !== 'LISTENING' && this.state !== 'TRANSCRIBING') {
      return
    }
    if (this.isUploadingUtterance) return

    this.bargeInFrames = 0

    if (!this.isCapturingUtterance) {
      if (rms < speechThreshold) {
        this.consecutiveSpeechFrames = 0
        this.noiseFloor = Math.max(0.002, this.noiseFloor * 0.96 + rms * 0.04)
        return
      }
      this.consecutiveSpeechFrames += 1
      // Require 2 consecutive frames (~80ms) so clicks/fan pops don't trigger recording.
      if (this.consecutiveSpeechFrames < 2) {
        return
      }
      this.consecutiveSpeechFrames = 0
      this.beginUtteranceRecording(now)
      return
    }

    if (rms >= speechThreshold * 0.85) {
      this.lastSpeechAt = now
    }

    const silenceMs = now - this.lastSpeechAt
    const durationMs = now - this.utteranceStartedAt
    // Auto-submit after 750ms silence (if utterance >= 350ms) or 10s max cap
    if ((silenceMs >= 750 && durationMs >= 350) || durationMs >= 10000) {
      this.finishUtteranceRecording()
    }
  }

  private beginUtteranceRecording(now: number): void {
    if (!this.micStream || typeof MediaRecorder === 'undefined') return
    try {
      const mimeType = this.pickMimeType()
      const opts = mimeType ? { mimeType } : undefined
      const rec = new MediaRecorder(this.micStream, opts)
      this.recordedChunks = []
      rec.ondataavailable = (ev: BlobEvent) => {
        if (ev.data && ev.data.size > 0) this.recordedChunks.push(ev.data)
      }
      rec.onstop = () => {
        const blobType = mimeType || 'audio/webm'
        const blob = new Blob(this.recordedChunks, { type: blobType })
        this.recordedChunks = []
        this.isCapturingUtterance = false
        void this.uploadAndTranscribe(blob)
      }
      this.mediaRecorder = rec
      this.isCapturingUtterance = true
      this.utteranceStartedAt = now
      this.lastSpeechAt = now
      this.setState('TRANSCRIBING')
      this.interimTranscript = 'Listening...'
      this.addEvent('SPEECHSTART')
      rec.start(100)
    } catch (err) {
      console.error('MediaRecorder start failed:', err)
      this.abortForError('Could not start microphone recorder.')
    }
  }

  private finishUtteranceRecording(): void {
    this.speechEndTimestamp = Date.now()
    this.addEvent('SPEECHEND')
    if (this.mediaRecorder && this.mediaRecorder.state !== 'inactive') {
      try {
        this.mediaRecorder.stop()
      } catch {
        this.isCapturingUtterance = false
      }
    }
  }

  private async uploadAndTranscribe(blob: Blob): Promise<void> {
    if (!this.isActive || this.userExplicitlyStopped) return
    if (blob.size < 400) {
      // Ignore tiny accidental pops
      this.interimTranscript = ''
      if (this.state === 'TRANSCRIBING') this.setState('LISTENING')
      return
    }
    this.isUploadingUtterance = true
    this.interimTranscript = 'Transcribing...'
    this.addEvent('STT_UPLOAD', `${Math.round(blob.size / 1024)}KB`)
    try {
      const fd = new FormData()
      const ext = blob.type.includes('mp4') ? 'm4a' : blob.type.includes('ogg') ? 'ogg' : 'webm'
      fd.append('file', blob, `utterance.${ext}`)
      const resp = await fetch('/api/voice/stt', { method: 'POST', body: fd })
      if (!resp.ok) {
        this.addEvent('STT_ERROR', `HTTP ${resp.status}`)
        this.interimTranscript = ''
        if (this.isActive && !this.userExplicitlyStopped) this.setState('LISTENING')
        return
      }
      const data = await resp.json()
      const text = String(data?.text || '').trim()
      this.interimTranscript = ''
      if (!text || !this.isActive || this.userExplicitlyStopped) {
        if (this.isActive && !this.userExplicitlyStopped && this.state === 'TRANSCRIBING') {
          this.setState('LISTENING')
        }
        return
      }
      const now = Date.now()
      if (this.speechEndTimestamp) {
        this.latencies.speechEndToFinalMs = Math.max(0, now - this.speechEndTimestamp)
      }
      this.finalTranscriptTimestamp = now
      this.currentTranscript = text
      this.handleFinalTranscript(text)
    } catch (err: any) {
      this.addEvent('STT_ERROR', err?.message || 'network')
      this.interimTranscript = ''
      if (this.isActive && !this.userExplicitlyStopped) this.setState('LISTENING')
    } finally {
      this.isUploadingUtterance = false
    }
  }

  // --------------------------------------------------------------------------
  // Mode 2 Fallback: Browser SpeechRecognition
  // --------------------------------------------------------------------------

  private initAndStartRecognition(): boolean {
    if (this.recognition) {
      try {
        this.recognition.onstart = null
        this.recognition.onresult = null
        this.recognition.onerror = null
        this.recognition.onend = null
        this.recognition.abort()
      } catch {
        // ignore
      }
      this.recognition = null
      this.recognitionRunning = false
    }
    const SpeechRecognition =
      (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition
    if (!SpeechRecognition) return false

    try {
      const rec = new SpeechRecognition()
      rec.continuous = true
      rec.interimResults = true
      rec.lang = 'en-US'
      rec.maxAlternatives = 1

      rec.onstart = () => {
        this.recognitionRunning = true
        this.networkRetryCount = 0
        this.errorMessage = null
        this.addEvent('START')
        this.setState('LISTENING')
      }
      rec.onspeechstart = () => {
        this.addEvent('SPEECHSTART')
        if (this.state === 'SPEAKING' || this.ttsStatus === 'SPEAKING') this.bargeIn()
      }
      rec.onresult = (event: any) => {
        let finalChunk = ''
        let interimChunk = ''
        for (let i = event.resultIndex; i < event.results.length; ++i) {
          const item = event.results[i]
          if (item.isFinal) finalChunk += item[0].transcript
          else interimChunk += item[0].transcript
        }
        if (interimChunk) {
          this.interimTranscript = interimChunk
          if (this.state === 'LISTENING') this.setState('TRANSCRIBING')
        }
        if (finalChunk.trim()) {
          const trimmed = finalChunk.trim()
          this.currentTranscript = trimmed
          this.interimTranscript = ''
          this.finalTranscriptTimestamp = Date.now()
          this.handleFinalTranscript(trimmed)
        }
      }
      rec.onerror = (event: any) => {
        this.addEvent('ERROR', event.error)
        if (event.error === 'no-speech') {
          if (this.isActive && !this.userExplicitlyStopped && this.state !== 'SPEAKING') {
            this.scheduleRestart(100)
          }
        } else if (event.error === 'not-allowed' || event.error === 'service-not-allowed') {
          this.abortForError('Microphone permission is blocked. Allow mic access in browser settings.')
        } else if (event.error === 'audio-capture') {
          this.abortForError('No microphone was detected on this device.')
        } else if (event.error === 'network') {
          this.networkRetryCount += 1
          if (this.networkRetryCount >= 3) {
            this.abortForError('Browser speech recognition network error. Check internet or try Chrome/Edge.')
          } else if (this.isActive && !this.userExplicitlyStopped) {
            this.scheduleRestart(400)
          }
        } else if (event.error !== 'aborted') {
          this.abortForError(`Voice error: ${event.error}`)
        }
      }
      rec.onend = () => {
        this.recognitionRunning = false
        if (
          this.isActive &&
          !this.userExplicitlyStopped &&
          !this.isCurrentlyEnding &&
          this.state !== 'SPEAKING'
        ) {
          this.scheduleRestart(150)
        }
      }
      this.recognition = rec
      this.recognition.start()
      return true
    } catch {
      this.abortForError('Failed to initialize microphone.')
      return false
    }
  }

  private scheduleRestart(delayMs: number): void {
    if (this.restartTimeout) clearTimeout(this.restartTimeout)
    this.restartTimeout = setTimeout(() => {
      this.restartTimeout = null
      if (
        this.isActive &&
        !this.userExplicitlyStopped &&
        !this.isCurrentlyEnding &&
        this.state !== 'SPEAKING'
      ) {
        this.initAndStartRecognition()
      }
    }, delayMs)
  }

  private stopRecognitionCleanly(): void {
    if (this.recognition) {
      try {
        this.recognition.onend = null
        this.recognition.stop()
      } catch {
        // ignore
      }
      this.recognitionRunning = false
    }
  }

  private resumeListening(): void {
    if (!this.isActive || this.userExplicitlyStopped || this.isCurrentlyEnding) return
    this.setState('LISTENING')
    if (this.sttMode === 'browser') {
      this.initAndStartRecognition()
    }
  }

  // --------------------------------------------------------------------------
  // Voice Turn Dispatch, Assistant TTS & Barge-In
  // --------------------------------------------------------------------------

  private handleFinalTranscript(transcript: string): void {
    const cleanedLower = transcript.toLowerCase().replace(/[^\w\s]/g, '').trim()
    if (TERMINATION_PHRASES.has(cleanedLower)) {
      this.routerType = 'SESSION_TERMINATION'
      this.intent = 'end_session'
      this.currentTask = 'session.terminate'
      this.isCurrentlyEnding = true
      this.setState('ENDING')
    } else {
      this.routerType = 'AUTONOMOUS_AGENT'
      this.intent = 'evaluating'
      this.currentTask = 'agent.reasoning'
      this.setState('ROUTING')
    }
    const now = Date.now()
    if (this.finalTranscriptTimestamp) {
      this.latencies.finalToRouterMs = Math.max(0, now - this.finalTranscriptTimestamp)
    }
    if (this.sendVoiceTurnFn) {
      this.generation += 1
      this.addEvent('VOICE_TURN_SENT', `${transcript} (gen ${this.generation})`)
      this.sendVoiceTurnFn(transcript, this.generation)
      if (this.isActive) this.setState('EXECUTING')
    }
  }

  public setObserving(): void {
    if (this.isActive) {
      this.setState('OBSERVING')
      this.addEvent('OBSERVING', 'Inspecting environment state')
    }
  }

  public handleAgentCompleted(): void {
    if (
      this.isActive &&
      (this.state === 'EXECUTING' || this.state === 'OBSERVING' || this.state === 'ROUTING') &&
      this.ttsStatus === 'IDLE'
    ) {
      this.resumeListening()
    }
  }

  public handleAssistantResponse(payload: {
    text: string
    generation?: number
    isAcknowledgment?: boolean
    isTermination?: boolean
  }): void {
    if (payload.generation !== undefined && payload.generation < this.generation) {
      this.addEvent('STALE_RESPONSE_DROPPED', `gen ${payload.generation} < ${this.generation}`)
      return
    }
    if (payload.generation !== undefined && payload.generation > this.generation) {
      // Keep client generation aligned when backend auto-advanced past a cancelled run.
      this.generation = payload.generation
    }
    this.responseTimestamp = Date.now()
    const cleanedText = cleanVoiceText(payload.text || '')
    if (!cleanedText) {
      this.resumeListening()
      return
    }

    this.ttsStatus = 'SPEAKING'
    this.speakingStartedAt = Date.now()
    this.bargeInFrames = 0
    this.setState('SPEAKING')
    this.addEvent('TTS_START', cleanedText.slice(0, 30))
    if (this.sttMode === 'browser') this.stopRecognitionCleanly()

    const activeGen = this.generation
    void ttsManager.speak(cleanedText, {
      onStart: (provider) => {
        if (activeGen !== this.generation || !this.isActive) {
          ttsManager.stop()
          return
        }
        this.ttsStartTimestamp = Date.now()
        if (this.responseTimestamp) {
          this.latencies.responseToTtsStartMs = Math.max(
            0,
            this.ttsStartTimestamp - this.responseTimestamp
          )
        }
        this.addEvent('TTS_PLAYING', provider)
      },
      onEnd: () => {
        if (activeGen !== this.generation) return
        if (this.keepAliveInterval) {
          clearInterval(this.keepAliveInterval)
          this.keepAliveInterval = null
        }
        this.ttsStatus = 'IDLE'
        this.addEvent('TTS_FINISHED')
        if (payload.isTermination) {
          this.stopSession()
        } else {
          this.resumeListening()
        }
      },
      onError: (errMsg) => {
        if (activeGen !== this.generation) return
        this.ttsStatus = 'ERROR'
        this.addEvent('TTS_ERROR', errMsg)
      },
    })
  }

  /** Immediately cut off Jarvis speech/work and start recording the user's interruption. */
  private interruptAndListen(now: number): void {
    this.addEvent('BARGE_IN_VOICE', `gen ${this.generation}`)
    ttsManager.stop()
    if (this.keepAliveInterval) {
      clearInterval(this.keepAliveInterval)
      this.keepAliveInterval = null
    }
    this.ttsStatus = 'IDLE'
    this.speakingStartedAt = 0
    this.interimTranscript = 'Listening...'
    if (this.sendVoiceBargeInFn) this.sendVoiceBargeInFn(this.generation)
    this.generation += 1
    if (this.sttMode === 'server' && this.micStream) {
      this.beginUtteranceRecording(now)
    } else {
      this.setState('INTERRUPTED')
      setTimeout(() => {
        if (this.isActive && !this.userExplicitlyStopped) this.resumeListening()
      }, 100)
    }
  }

  public bargeIn(): void {
    this.addEvent('BARGE_IN', `gen ${this.generation}`)
    ttsManager.stop()
    if (this.keepAliveInterval) {
      clearInterval(this.keepAliveInterval)
      this.keepAliveInterval = null
    }
    this.ttsStatus = 'IDLE'
    this.speakingStartedAt = 0
    if (this.sendVoiceBargeInFn) this.sendVoiceBargeInFn(this.generation)
    this.generation += 1
    this.setState('INTERRUPTED')
    setTimeout(() => {
      if (this.isActive && !this.userExplicitlyStopped) this.resumeListening()
    }, 150)
  }
}

export const continuousVoiceController = new ContinuousVoiceController()
