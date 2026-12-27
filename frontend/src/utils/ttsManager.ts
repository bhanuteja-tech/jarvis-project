/**
 * Unified TTS Playback Manager for JARVIS.
 *
 * Enforces the exact deterministic fallback chain (at most ONE attempt per
 * provider per `speak()` call — zero infinite fallback loops):
 *   1. Kokoro Local TTS  (`POST /api/voice/tts` with `provider: 'kokoro'`)
 *   2. Browser SpeechSynthesis (reuses `frontend/src/utils/speech.ts`)
 *   3. ElevenLabs TTS    (`POST /api/voice/tts` with `provider: 'elevenlabs'`)
 *
 * Guarantees:
 *  - Prevents overlapping playback (every new `speak()` cancels the previous one).
 *  - Cancels immediately on `stop()` / barge-in (aborts fetch, pauses audio,
 *    revokes object URL, cancels browser SpeechSynthesis).
 *  - Handles both HTTP errors AND audio decode/playback errors cleanly.
 */

import { cleanTextForSpeech, speakText, stopSpeaking } from './speech'

export type TtsProviderName = 'kokoro' | 'browser' | 'elevenlabs'

export interface TtsSpeakCallbacks {
  onStart?: (provider: TtsProviderName) => void
  onEnd?: (provider: TtsProviderName | null) => void
  onError?: (error: string) => void
  /** Optional override for Kokoro voice id. */
  voice?: string
  /** Optional override for Kokoro speed (0.5 - 2.0). */
  speed?: number
  /** Disable fallback chain for this call. */
  allowFallback?: boolean
}

export interface AudioLike {
  src: string
  onended: (() => void) | null
  onerror: ((ev: unknown) => void) | null
  play: () => Promise<void>
  pause: () => void
  load?: () => void
}

export interface TtsCapabilities {
  tts_provider?: TtsProviderName
  tts_fallback_enabled?: boolean
  kokoro_available?: boolean
  elevenlabs_tts_available?: boolean
}

export interface TtsManagerDeps {
  fetchImpl?: typeof fetch
  audioFactory?: (src: string) => AudioLike
  createObjectUrl?: (blob: Blob) => string
  revokeObjectUrl?: (url: string) => void
  browserSpeak?: typeof speakText
  browserStop?: typeof stopSpeaking
  endpoint?: string
  capabilitiesEndpoint?: string
}

const DEFAULT_CHAIN: readonly TtsProviderName[] = ['kokoro', 'browser', 'elevenlabs']

export class UnifiedTtsManager {
  private readonly fetchImpl: typeof fetch
  private readonly audioFactory: (src: string) => AudioLike
  private readonly createObjectUrl: (blob: Blob) => string
  private readonly revokeObjectUrl: (url: string) => void
  private readonly browserSpeak: typeof speakText
  private readonly browserStop: typeof stopSpeaking
  private readonly endpoint: string
  private readonly capabilitiesEndpoint: string

  private playbackId = 0
  private activeAbort: AbortController | null = null
  private activeAudio: AudioLike | null = null
  private activeObjectUrl: string | null = null
  private activeCancel: (() => void) | null = null
  private activeProvider: TtsProviderName | null = null
  private speaking = false
  private cachedCapabilities: TtsCapabilities | null = null
  private capabilitiesFetchedAt = 0

  constructor(deps: TtsManagerDeps = {}) {
    this.fetchImpl = deps.fetchImpl ?? ((input, init) => fetch(input, init))
    this.audioFactory =
      deps.audioFactory ?? ((src: string) => new Audio(src) as unknown as AudioLike)
    this.createObjectUrl =
      deps.createObjectUrl ?? ((blob: Blob) => URL.createObjectURL(blob))
    this.revokeObjectUrl =
      deps.revokeObjectUrl ?? ((url: string) => URL.revokeObjectURL(url))
    this.browserSpeak = deps.browserSpeak ?? speakText
    this.browserStop = deps.browserStop ?? stopSpeaking
    this.endpoint = deps.endpoint ?? '/api/voice/tts'
    this.capabilitiesEndpoint = deps.capabilitiesEndpoint ?? '/api/voice/capabilities'
  }

  public isSpeaking(): boolean {
    return this.speaking
  }

  public getActiveProvider(): TtsProviderName | null {
    return this.activeProvider
  }

  public clearCapabilitiesCache(): void {
    this.cachedCapabilities = null
    this.capabilitiesFetchedAt = 0
  }

  /** Immediately stop all active playback and abort any in-flight TTS request. */
  public stop(): void {
    this.playbackId += 1
    this.cleanupActiveResources()
    this.browserStop()
    this.activeProvider = null
    this.speaking = false
  }

  private cleanupActiveResources(): void {
    if (this.activeAbort) {
      try {
        this.activeAbort.abort()
      } catch {
        // ignore
      }
      this.activeAbort = null
    }
    if (this.activeAudio) {
      try {
        this.activeAudio.onended = null
        this.activeAudio.onerror = null
        this.activeAudio.pause()
        this.activeAudio.src = ''
      } catch {
        // ignore
      }
      this.activeAudio = null
    }
    if (this.activeObjectUrl) {
      try {
        this.revokeObjectUrl(this.activeObjectUrl)
      } catch {
        // ignore
      }
      this.activeObjectUrl = null
    }
    if (this.activeCancel) {
      const cancelFn = this.activeCancel
      this.activeCancel = null
      try {
        cancelFn()
      } catch {
        // ignore
      }
    }
  }

  private async getCapabilities(): Promise<TtsCapabilities> {
    const now = Date.now()
    if (this.cachedCapabilities && now - this.capabilitiesFetchedAt < 30_000) {
      return this.cachedCapabilities
    }
    try {
      const resp = await this.fetchImpl(this.capabilitiesEndpoint, { cache: 'no-store' })
      if (resp.ok) {
        const data = (await resp.json()) as TtsCapabilities
        this.cachedCapabilities = data
        this.capabilitiesFetchedAt = now
        return data
      }
    } catch {
      // Proceed with default chain even if capabilities probe fails
    }
    return {}
  }

  private buildProviderOrder(
    caps: TtsCapabilities,
    allowFallback: boolean
  ): TtsProviderName[] {
    const primary = caps.tts_provider && DEFAULT_CHAIN.includes(caps.tts_provider)
      ? caps.tts_provider
      : 'kokoro'
    const fallbackAllowed = allowFallback && caps.tts_fallback_enabled !== false
    if (!fallbackAllowed) {
      return [primary]
    }
    if (primary === 'kokoro') return ['kokoro', 'browser', 'elevenlabs']
    if (primary === 'browser') return ['browser', 'kokoro', 'elevenlabs']
    return ['elevenlabs', 'kokoro', 'browser']
  }

  /**
   * Speak `text` using Kokoro -> Browser SpeechSynthesis -> ElevenLabs.
   * Returns `true` if a provider successfully started playback, `false` if
   * empty/cancelled/all providers failed.
   */
  public async speak(rawText: string, callbacks: TtsSpeakCallbacks = {}): Promise<boolean> {
    const clean = cleanTextForSpeech(rawText)
    this.stop()
    if (!clean) {
      callbacks.onEnd?.(null)
      return false
    }

    const myId = this.playbackId
    const caps = await this.getCapabilities()
    if (myId !== this.playbackId) return false

    const order = this.buildProviderOrder(caps, callbacks.allowFallback !== false)
    const attempted = new Set<TtsProviderName>()
    const errors: string[] = []

    for (const provider of order) {
      if (myId !== this.playbackId) return false
      if (attempted.has(provider)) continue
      attempted.add(provider)

      // Fast-skip server providers explicitly known unavailable from capabilities
      if (provider === 'kokoro' && caps.kokoro_available === false && order.length > 1) {
        errors.push('kokoro: unavailable')
        continue
      }
      if (
        provider === 'elevenlabs' &&
        caps.elevenlabs_tts_available === false &&
        order.length > 1
      ) {
        errors.push('elevenlabs: unavailable')
        continue
      }

      if (provider === 'browser') {
        const result = await this.playBrowser(clean, myId, callbacks)
        if (result === 'cancelled') return false
        if (result === 'completed') return true
        errors.push('browser: playback_failed')
        continue
      }

      const result = await this.playServerProvider(
        provider,
        clean,
        myId,
        callbacks
      )
      if (result === 'cancelled') return false
      if (result === 'completed') return true
      errors.push(`${provider}: ${result}`)
    }

    if (myId === this.playbackId) {
      this.activeProvider = null
      this.speaking = false
      callbacks.onError?.(
        errors.length > 0
          ? `All TTS providers failed (${errors.join('; ')})`
          : 'No TTS provider available'
      )
      callbacks.onEnd?.(null)
    }
    return false
  }

  private playBrowser(
    text: string,
    myId: number,
    callbacks: TtsSpeakCallbacks
  ): Promise<'completed' | 'cancelled' | 'failed'> {
    return new Promise((resolve) => {
      if (myId !== this.playbackId) {
        resolve('cancelled')
        return
      }
      let started = false
      let settled = false
      const settle = (outcome: 'completed' | 'cancelled' | 'failed') => {
        if (settled) return
        settled = true
        if (this.activeCancel === cancelBrowser) this.activeCancel = null
        if (myId === this.playbackId) {
          this.activeProvider = null
          this.speaking = false
          if (outcome === 'completed') {
            callbacks.onEnd?.('browser')
          }
        }
        resolve(outcome)
      }
      const cancelBrowser = () => settle('cancelled')
      this.activeCancel = cancelBrowser

      const ok = this.browserSpeak(
        text,
        () => {
          if (myId !== this.playbackId) {
            this.browserStop()
            settle('cancelled')
            return
          }
          started = true
          this.activeProvider = 'browser'
          this.speaking = true
          callbacks.onStart?.('browser')
        },
        () => {
          if (myId !== this.playbackId) {
            settle('cancelled')
            return
          }
          settle(started ? 'completed' : 'failed')
        }
      )

      if (!ok) {
        settle('failed')
      }
    })
  }

  private async playServerProvider(
    provider: 'kokoro' | 'elevenlabs',
    text: string,
    myId: number,
    callbacks: TtsSpeakCallbacks
  ): Promise<'completed' | 'cancelled' | string> {
    if (myId !== this.playbackId) return 'cancelled'

    const abort = new AbortController()
    this.activeAbort = abort

    let resp: Response
    try {
      const body: Record<string, unknown> = { text, provider }
      if (provider === 'kokoro') {
        if (callbacks.voice) body.voice = callbacks.voice
        if (callbacks.speed !== undefined) body.speed = callbacks.speed
      }
      resp = await this.fetchImpl(this.endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: abort.signal,
      })
    } catch (err: any) {
      if (myId !== this.playbackId || err?.name === 'AbortError') return 'cancelled'
      return err?.message || 'network_error'
    } finally {
      if (this.activeAbort === abort) this.activeAbort = null
    }

    if (myId !== this.playbackId) return 'cancelled'
    if (!resp.ok) {
      return `http_${resp.status}`
    }

    let blob: Blob
    try {
      blob = await resp.blob()
    } catch {
      return myId !== this.playbackId ? 'cancelled' : 'invalid_audio_body'
    }
    if (myId !== this.playbackId) return 'cancelled'
    if (!blob || blob.size === 0) return 'empty_audio'

    let objectUrl: string
    try {
      objectUrl = this.createObjectUrl(blob)
    } catch {
      return 'object_url_failed'
    }

    return new Promise<'completed' | 'cancelled' | string>((resolve) => {
      if (myId !== this.playbackId) {
        try {
          this.revokeObjectUrl(objectUrl)
        } catch {
          // ignore
        }
        resolve('cancelled')
        return
      }

      const audio = this.audioFactory(objectUrl)
      this.activeObjectUrl = objectUrl
      this.activeAudio = audio
      let settled = false

      const finish = (outcome: 'completed' | 'cancelled' | string, notifyEnd: boolean) => {
        if (settled) return
        settled = true
        if (this.activeCancel === cancelAudio) this.activeCancel = null
        if (myId === this.playbackId) {
          this.cleanupActiveResources()
          this.activeProvider = null
          this.speaking = false
          if (notifyEnd) callbacks.onEnd?.(provider)
        }
        resolve(outcome)
      }
      const cancelAudio = () => finish('cancelled', false)
      this.activeCancel = cancelAudio

      audio.onended = () => {
        if (myId !== this.playbackId) {
          finish('cancelled', false)
          return
        }
        finish('completed', true)
      }

      audio.onerror = () => {
        if (myId !== this.playbackId) {
          finish('cancelled', false)
          return
        }
        finish('audio_playback_error', false)
      }

      this.activeProvider = provider
      this.speaking = true
      callbacks.onStart?.(provider)

      try {
        const playPromise = audio.play()
        if (playPromise && typeof playPromise.then === 'function') {
          playPromise.catch((err: any) => {
            if (myId !== this.playbackId || err?.name === 'AbortError') {
              finish('cancelled', false)
              return
            }
            finish(err?.message || 'play_rejected', false)
          })
        }
      } catch (err: any) {
        finish(err?.message || 'play_threw', false)
      }
    })
  }
}

export const ttsManager = new UnifiedTtsManager()
