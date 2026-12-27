import { useEffect, useState, useCallback } from 'react'
import { Mic, MicOff, ShieldCheck, Square } from 'lucide-react'
import { useStore } from '../store/useStore'
import { continuousVoiceController, VoiceSessionState } from '../utils/ContinuousVoiceController'
import { NeuralOrb, type OrbMode } from './NeuralOrb'

const STATE_CONFIG: Record<string, { label: string; note: string; orb: OrbMode; pill: string }> = {
  idle: {
    label: 'Ready',
    note: 'Tap the orb to start talking, or type a command.',
    orb: 'idle',
    pill: 'text-sky-300 bg-sky-500/10 border-sky-500/25',
  },
  listening: {
    label: 'Listening',
    note: 'I hear you — speak naturally.',
    orb: 'listening',
    pill: 'text-cyan-300 bg-cyan-500/10 border-cyan-500/30',
  },
  transcribing: {
    label: 'Hearing you...',
    note: 'Converting your voice into a command.',
    orb: 'listening',
    pill: 'text-cyan-300 bg-cyan-500/10 border-cyan-500/30',
  },
  routing: {
    label: 'Planning',
    note: 'Choosing the safest way to complete this.',
    orb: 'thinking',
    pill: 'text-indigo-300 bg-indigo-500/10 border-indigo-500/30',
  },
  thinking: {
    label: 'Thinking',
    note: 'Checking context and safety boundaries.',
    orb: 'thinking',
    pill: 'text-indigo-300 bg-indigo-500/10 border-indigo-500/30',
  },
  observing: {
    label: 'Observing',
    note: 'Reading your screen and active window.',
    orb: 'thinking',
    pill: 'text-violet-300 bg-violet-500/10 border-violet-500/30',
  },
  executing: {
    label: 'Working',
    note: 'Running the verified action on your device.',
    orb: 'executing',
    pill: 'text-amber-300 bg-amber-500/10 border-amber-500/30',
  },
  searching: {
    label: 'Searching',
    note: 'Scanning folders and matching results.',
    orb: 'executing',
    pill: 'text-amber-300 bg-amber-500/10 border-amber-500/30',
  },
  analyzing: {
    label: 'Verifying',
    note: 'Confirming the result matches your goal.',
    orb: 'thinking',
    pill: 'text-indigo-300 bg-indigo-500/10 border-indigo-500/30',
  },
  speaking: {
    label: 'Speaking',
    note: 'Tap the orb anytime to interrupt.',
    orb: 'speaking',
    pill: 'text-emerald-300 bg-emerald-500/10 border-emerald-500/30',
  },
  interrupted: {
    label: 'Paused',
    note: 'Stopped immediately at your request.',
    orb: 'error',
    pill: 'text-rose-300 bg-rose-500/10 border-rose-500/30',
  },
  error: {
    label: 'Needs attention',
    note: 'Action halted or connection dropped.',
    orb: 'error',
    pill: 'text-rose-300 bg-rose-500/10 border-rose-500/30',
  },
  ending: {
    label: 'Closing',
    note: 'Wrapping up voice session.',
    orb: 'idle',
    pill: 'text-slate-300 bg-slate-500/10 border-slate-500/25',
  },
  ended: {
    label: 'Ready',
    note: 'Voice session ended. Tap anytime to resume.',
    orb: 'idle',
    pill: 'text-sky-300 bg-sky-500/10 border-sky-500/25',
  },
}

export function AICore() {
  const { aiCoreState: storeState, computerState, appMode } = useStore()
  const [voiceState, setVoiceState] = useState<VoiceSessionState>('IDLE')
  const [isVoiceActive, setIsVoiceActive] = useState<boolean>(false)
  const [voiceError, setVoiceError] = useState<string | null>(null)
  const [liveTranscript, setLiveTranscript] = useState<string>('')
  const [micLevel, setMicLevel] = useState<number>(0)
  const [micDevices, setMicDevices] = useState<MediaDeviceInfo[]>([])
  const [selectedMicId, setSelectedMicId] = useState<string>('')
  const [micInfo, setMicInfo] = useState<{ label: string; muted: boolean; capturing: boolean; rms: number; ctxState: string; mode: string }>({
    label: '',
    muted: false,
    capturing: false,
    rms: 0,
    ctxState: 'none',
    mode: 'server',
  })

  useEffect(() => {
    const unsub = continuousVoiceController.subscribeDebug((debug) => {
      setVoiceState(debug.state)
      // ONLY treat voice as active when the controller session is genuinely running;
      // previously `state !== 'IDLE'` froze the button on "Stop Voice" after ERROR/ENDED!
      setIsVoiceActive(debug.isActive)
      setVoiceError(debug.errorMessage || null)
      setLiveTranscript(debug.interimTranscript || debug.currentTranscript || '')
    })
    return unsub
  }, [])

  // Poll shared mic RMS + enumerate available microphones while active
  useEffect(() => {
    if (!isVoiceActive) {
      setMicLevel(0)
      return
    }
    navigator.mediaDevices?.enumerateDevices?.()
      .then((list) => setMicDevices(list.filter((d) => d.kind === 'audioinput')))
      .catch(() => {})
    const timer = setInterval(() => {
      setMicLevel(continuousVoiceController.getAudioLevel())
      const diag = continuousVoiceController.getMicDiagnostics()
      setMicInfo({
        label: diag.label,
        muted: diag.muted,
        capturing: diag.capturing,
        rms: diag.rms,
        ctxState: diag.ctxState,
        mode: diag.mode,
      })
    }, 60)
    return () => clearInterval(timer)
  }, [isVoiceActive])

  const rawState = isVoiceActive
    ? voiceState.toLowerCase()
    : computerState.sensitiveBlockedReason && appMode === 'computer'
      ? 'sensitive_blocked'
      : computerState.pausedByUser && appMode === 'computer'
        ? 'paused_by_user'
        : computerState.needsConfirm && appMode === 'computer'
          ? 'awaiting_approval'
          : computerState.controlMode === 'teach' && computerState.isRunning && appMode === 'computer'
            ? 'teaching'
            : computerState.isRunning && appMode === 'computer'
              ? 'executing'
              : storeState
  const cfg =
    rawState === 'awaiting_approval'
      ? {
          label: 'Awaiting approval',
          note: 'Review the action details and approve or decline before I run it.',
          orb: 'thinking' as OrbMode,
          pill: 'text-amber-300 bg-amber-500/10 border-amber-500/30',
        }
      : rawState === 'paused_by_user'
        ? {
            label: 'Paused by you',
            note: 'You have full control. Resume or send a new instruction anytime.',
            orb: 'idle' as OrbMode,
            pill: 'text-amber-200 bg-amber-500/10 border-amber-500/25',
          }
        : rawState === 'sensitive_blocked'
          ? {
              label: 'Sensitive screen',
              note: 'Visual capture paused automatically to protect private data.',
              orb: 'error' as OrbMode,
              pill: 'text-rose-300 bg-rose-500/10 border-rose-500/30',
            }
          : rawState === 'teaching'
            ? {
                label: 'Teaching',
                note: 'Highlighting steps visually without clicking anything.',
                orb: 'listening' as OrbMode,
                pill: 'text-cyan-300 bg-cyan-500/10 border-cyan-500/30',
              }
            : STATE_CONFIG[rawState] || STATE_CONFIG.idle

  const handleOrbClick = useCallback(() => {
    if (isVoiceActive) {
      if (voiceState === 'SPEAKING') {
        continuousVoiceController.bargeIn()
      } else {
        continuousVoiceController.stopSession()
      }
    } else {
      continuousVoiceController.startSession()
    }
  }, [isVoiceActive, voiceState])

  return (
    <div className="w-full max-w-xs mx-auto flex flex-col items-center text-center gap-4 px-2 py-4 select-none">
      {/* Status Badge */}
      <span
        className={`inline-flex items-center gap-2 px-3 py-1 rounded-full border text-[11px] font-medium tracking-wide transition-colors ${cfg.pill}`}
      >
        <span
          className={`w-1.5 h-1.5 rounded-full bg-current ${
            cfg.orb !== 'idle' ? 'animate-pulse' : ''
          }`}
        />
        <span>{cfg.label}</span>
      </span>

      {/* Interactive Reactive Neural Orb */}
      <NeuralOrb
        mode={cfg.orb}
        size={208}
        onClick={handleOrbClick}
        ariaLabel={
          isVoiceActive
            ? voiceState === 'SPEAKING'
              ? 'Interrupt JARVIS'
              : 'Stop voice session'
            : 'Start voice session with JARVIS'
        }
      />

      {/* Friendly Live Prompt / Helper Copy (never truncated) */}
      <div className="space-y-2 max-w-[260px] w-full">
        <p className="text-xs text-jarvis-light/90 leading-relaxed">{cfg.note}</p>
        {isVoiceActive && (
          <div className="space-y-1.5">
            <div className="w-full h-1.5 rounded-full bg-white/10 overflow-hidden">
              <div
                className="h-full rounded-full bg-gradient-to-r from-cyan-400 to-emerald-400 transition-[width] duration-75"
                style={{ width: `${Math.max(4, Math.round(micLevel * 100))}%` }}
              />
            </div>
            <div className="flex items-center justify-between text-[10px] text-jarvis-muted font-mono">
              <span>{micInfo.muted ? 'MIC MUTED' : `RMS ${micInfo.rms.toFixed(3)}`}</span>
              <span>{micInfo.ctxState}</span>
            </div>
            {micDevices.length > 1 && (
              <select
                aria-label="Select microphone input"
                value={selectedMicId}
                onChange={(e) => {
                  const id = e.target.value
                  setSelectedMicId(id)
                  void continuousVoiceController.setMicDevice(id)
                }}
                className="w-full bg-jarvis-surface/70 border border-jarvis-border/50 rounded-lg px-2 py-1 text-[10px] text-jarvis-light focus:outline-none focus:border-cyan-400/50"
              >
                <option value="">Default microphone</option>
                {micDevices.map((d, idx) => (
                  <option key={d.deviceId || idx} value={d.deviceId}>
                    {d.label || `Microphone ${idx + 1}`}
                  </option>
                ))}
              </select>
            )}
            {liveTranscript && (
              <p className="text-[11px] text-cyan-200/90 font-mono truncate" title={liveTranscript}>
                {liveTranscript}
              </p>
            )}
          </div>
        )}
        {voiceError && (
          <p className="text-[11px] text-rose-300 bg-rose-500/10 border border-rose-500/25 rounded-lg px-2.5 py-1.5 leading-snug">
            {voiceError}
          </p>
        )}
      </div>

      {/* Tactile Voice Controls */}
      <div className="flex flex-wrap items-center justify-center gap-2">
        <button
          type="button"
          onClick={() => {
            if (isVoiceActive) continuousVoiceController.stopSession()
            else continuousVoiceController.startSession()
          }}
          className={`inline-flex items-center gap-1.5 px-3.5 py-2 rounded-full text-xs font-medium border transition-all cursor-pointer ${
            isVoiceActive
              ? 'bg-rose-500/15 text-rose-300 border-rose-500/35 hover:bg-rose-500/25'
              : 'bg-cyan-500/15 text-cyan-200 border-cyan-400/35 hover:bg-cyan-500/25'
          }`}
        >
          {isVoiceActive ? <MicOff size={13} /> : <Mic size={13} />}
          <span>{isVoiceActive ? 'Stop Voice' : 'Talk to JARVIS'}</span>
        </button>

        {isVoiceActive && micInfo.mode === 'server' && (
          <button
            type="button"
            onClick={() => continuousVoiceController.toggleManualCapture()}
            className={`px-3 py-2 rounded-full text-xs font-medium border transition-all cursor-pointer ${
              micInfo.capturing
                ? 'bg-emerald-500/20 text-emerald-300 border-emerald-400/40 hover:bg-emerald-500/30'
                : 'bg-sky-500/15 text-sky-300 border-sky-400/35 hover:bg-sky-500/25'
            }`}
          >
            <span>{micInfo.capturing ? 'Send Speech' : 'Record Now'}</span>
          </button>
        )}

        {voiceState === 'SPEAKING' && (
          <button
            type="button"
            onClick={() => continuousVoiceController.bargeIn()}
            className="inline-flex items-center gap-1 px-3 py-2 rounded-full text-xs font-medium bg-amber-500/15 text-amber-300 border border-amber-400/35 hover:bg-amber-500/25 transition-all cursor-pointer"
          >
            <Square size={11} />
            <span>Interrupt</span>
          </button>
        )}
      </div>

      {/* Subtle Safety Footnote */}
      <div className="inline-flex items-center gap-1.5 text-[10px] text-jarvis-muted font-mono">
        <ShieldCheck
          size={12}
          className={computerState.needsConfirm ? 'text-amber-400' : 'text-emerald-400/80'}
        />
        <span>
          {computerState.needsConfirm
            ? 'Awaiting your approval'
            : appMode === 'computer'
              ? 'Safe mode · Confirms risky actions'
              : 'Zero-fabrication truth guard active'}
        </span>
      </div>
    </div>
  )
}
