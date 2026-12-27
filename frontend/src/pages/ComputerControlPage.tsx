import { useState, useRef, useEffect, useCallback, useMemo } from 'react'
import {
  ShieldCheck,
  CheckCircle2,
  XCircle,
  Clock,
  Terminal,
  Send,
  AppWindow,
  Check,
  FolderOpen,
  Globe,
  FileSearch,
  Laptop,
  Square,
  Sparkles,
  RotateCcw,
  Pause,
  Play,
} from 'lucide-react'
import { useStore } from '../store/useStore'
import { ConfirmationInterlock, type ConfirmationRequest } from '../components/ConfirmationInterlock'
import { LiveScreenPreview } from '../components/LiveScreenPreview'

interface ComputerControlPageProps {
  sendMessage: (text: string) => void
  sendConfirmation?: (actionId: string, approved: boolean) => void
  sendControlCommand?: (type: string, payload?: Record<string, any>) => void
}

const QUICK_CARDS = [
  {
    title: 'Open Apps',
    hint: 'Launch Chrome, VS Code, or Explorer',
    command: 'Open Chrome and search GitHub',
    icon: AppWindow,
    accent: 'text-sky-400 bg-sky-500/10 border-sky-500/20',
  },
  {
    title: 'Explore Folders',
    hint: 'Jump straight to Desktop or Music',
    command: 'Open File Explorer to Desktop',
    icon: FolderOpen,
    accent: 'text-amber-400 bg-amber-500/10 border-amber-500/20',
  },
  {
    title: 'Browse & Search',
    hint: 'Navigate pages and tabs automatically',
    command: 'Open YouTube',
    icon: Globe,
    accent: 'text-emerald-400 bg-emerald-500/10 border-emerald-500/20',
  },
  {
    title: 'Find Recent Files',
    hint: 'Scan Downloads for PDFs or docs',
    command: 'Find all recent PDF downloads',
    icon: FileSearch,
    accent: 'text-violet-400 bg-violet-500/10 border-violet-500/20',
  },
]

const PIPELINE_STAGES = ['Plan', 'Act', 'Observe', 'Verify'] as const

function StatusIndicator({
  verified,
  isRunning,
  needsConfirm,
}: {
  verified: boolean | null
  isRunning: boolean
  needsConfirm: boolean
}) {
  if (needsConfirm) {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-medium text-amber-300 bg-amber-500/10 border border-amber-500/30 whitespace-nowrap">
        <Clock size={11} className="animate-pulse" />
        <span>Awaiting approval</span>
      </span>
    )
  }
  if (isRunning) {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-medium text-cyan-200 bg-cyan-500/10 border border-cyan-500/30 whitespace-nowrap">
        <Clock size={11} className="animate-spin" />
        <span>Running</span>
      </span>
    )
  }
  if (verified === true) {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-medium text-emerald-300 bg-emerald-500/10 border border-emerald-500/30 whitespace-nowrap">
        <CheckCircle2 size={12} />
        <span>Verified</span>
      </span>
    )
  }
  if (verified === false) {
    return (
      <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-medium text-rose-300 bg-rose-500/10 border border-rose-500/30 whitespace-nowrap">
        <XCircle size={12} />
        <span>Unverified</span>
      </span>
    )
  }
  return (
    <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-medium text-jarvis-muted bg-jarvis-surface/50 border border-jarvis-border/50 whitespace-nowrap">
      <Clock size={11} />
      <span>Ready</span>
    </span>
  )
}

export function ComputerControlPage({
  sendMessage,
  sendConfirmation,
  sendControlCommand,
}: ComputerControlPageProps) {
  const { computerState, computerContext, setComputerState } = useStore()
  const [debugOpen, setDebugOpen] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)
  const scrollRef = useRef<HTMLDivElement>(null)

  const controlMode = computerState.controlMode || 'do'
  const controlSpeed = computerState.controlSpeed || 'normal'
  const privacyMode = computerState.privacyMode || 'hybrid'
  const previewEnabled = Boolean(computerState.previewEnabled)

  const updatePrefs = useCallback(
    (patch: Record<string, any>) => {
      const curr = useStore.getState().computerState
      const merged = {
        mode: patch.mode ?? curr.controlMode ?? 'do',
        speed: patch.speed ?? curr.controlSpeed ?? 'normal',
        privacy_mode: patch.privacy_mode ?? curr.privacyMode ?? 'hybrid',
        preview_enabled:
          patch.preview_enabled !== undefined
            ? Boolean(patch.preview_enabled)
            : Boolean(curr.previewEnabled),
      }
      setComputerState({
        controlMode: merged.mode,
        controlSpeed: merged.speed,
        privacyMode: merged.privacy_mode,
        previewEnabled: merged.preview_enabled,
      })
      sendControlCommand?.('set_control_prefs', { prefs: merged })
    },
    [sendControlCommand, setComputerState],
  )

  const handleApproveConfirm = useCallback(
    (actionId: string) => {
      if (sendConfirmation) {
        sendConfirmation(actionId, true)
      } else {
        sendMessage('yes, confirm and send')
      }
    },
    [sendConfirmation, sendMessage],
  )

  const handleDeclineConfirm = useCallback(
    (actionId: string) => {
      if (sendConfirmation) {
        sendConfirmation(actionId, false)
      } else {
        sendMessage('cancel action')
      }
    },
    [sendConfirmation, sendMessage],
  )

  const confirmRequest = useMemo<ConfirmationRequest | null>(() => {
    if (!computerState.needsConfirm) return null
    return {
      actionId: computerState.confirmActionId || computerState.taskId || 'pending-action',
      tool: computerState.confirmTool || 'computer_action',
      target: computerState.target || 'requested target',
      params: computerState.confirmParams || undefined,
      blastRadius: computerState.blastRadius || undefined,
      dangerLevel: computerState.dangerLevel || 'high',
      confirmationTimeoutSeconds: computerState.confirmationTimeoutSeconds ?? 120,
      timeoutSeconds: computerState.timeoutSeconds ?? 30,
      onApprove: handleApproveConfirm,
      onDecline: handleDeclineConfirm,
    }
  }, [
    computerState.needsConfirm,
    computerState.confirmActionId,
    computerState.taskId,
    computerState.confirmTool,
    computerState.target,
    computerState.confirmParams,
    computerState.blastRadius,
    computerState.dangerLevel,
    computerState.confirmationTimeoutSeconds,
    computerState.timeoutSeconds,
    handleApproveConfirm,
    handleDeclineConfirm,
  ])

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
  }, [computerState.stepResults.length, computerState.lastResponse])

  const handleSend = () => {
    const val = inputRef.current?.value.trim()
    if (val) {
      sendMessage(val)
      if (inputRef.current) inputRef.current.value = ''
    }
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSend()
    }
  }

  // OS-agnostic path and application display
  const rawApp = computerContext.activeApp || ''
  const isExplorer =
    rawApp.toLowerCase().includes('explorer') ||
    rawApp.toLowerCase().includes('desktop') ||
    rawApp.toLowerCase().includes('file') ||
    rawApp.toLowerCase().includes('finder')

  const activeApp = rawApp || (computerContext.activeBrowser ? 'Browser' : 'Desktop')
  const activeWindow = computerContext.activeWindow || computerContext.windowTitle || 'Main Display'

  const normalizePath = (p: string | null | undefined): string => {
    if (!p) return '~/Desktop'
    const clean = p.replace(/\\/g, '/')
    if (clean.includes('/Users/') || clean.includes('/home/')) {
      const parts = clean.split('/')
      const idx = parts.findIndex((part) => part === 'Users' || part === 'home')
      if (idx !== -1 && parts[idx + 2]) {
        return `~/${parts.slice(idx + 2).join('/')}`
      }
    }
    return clean.startsWith('~') ? clean : `~/${clean.split('/').pop() || clean}`
  }

  const activeDirectory = normalizePath(computerContext.currentDirectory)
  const activeUrl = isExplorer
    ? activeDirectory
    : computerContext.currentUrl ||
    (computerContext.domain ? `https://${computerContext.domain}` : 'No active page')

  // Visual stage index for the Plan -> Act -> Observe -> Verify bar
  const activeStageIdx = computerState.lastVerified === true
    ? 4
    : computerState.isRunning
      ? Math.min(3, Math.max(0, computerState.currentStepIdx))
      : -1

  return (
    <div className="flex flex-col h-full bg-[#0C0F14] text-[#E6EAF2] overflow-hidden select-none">
      {/* Sub-Header Status Rail */}
      <div className="h-12 px-4 sm:px-6 border-b border-white/10 flex items-center justify-between shrink-0 bg-[#12161E]/90 backdrop-blur text-xs">
        <div className="flex items-center gap-2.5 min-w-0">
          <span
            className={`w-2 h-2 rounded-full shrink-0 ${computerState.isRunning ? 'bg-amber-400 animate-pulse' : 'bg-emerald-400'
              }`}
          />
          <span className="font-semibold text-white whitespace-nowrap">Mission Console</span>
          <span className="text-white/20 hidden sm:inline">|</span>
          <span className="text-jarvis-muted text-[11px] truncate hidden sm:inline">
            {computerState.needsConfirm
              ? 'Waiting for your approval'
              : computerState.isRunning
                ? 'Executing verified steps...'
                : 'Ready for your next instruction'}
          </span>
        </div>

        <div className="flex items-center gap-2.5 shrink-0">
          {computerState.isRunning && (
            <button
              type="button"
              onClick={() => sendMessage('stop')}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-medium text-rose-200 bg-rose-500/20 border border-rose-400/40 hover:bg-rose-500/30 transition-colors cursor-pointer"
            >
              <Square size={10} />
              <span>Stop</span>
            </button>
          )}
          <StatusIndicator
            verified={computerState.lastVerified}
            isRunning={computerState.isRunning}
            needsConfirm={computerState.needsConfirm}
          />
        </div>
      </div>

      {/* Main 60/40 Console Layout */}
      <div className="flex-1 flex flex-col md:flex-row overflow-hidden">
        {/* LEFT COLUMN: INTERACTIVE COMMAND & EXECUTION STREAM */}
        <div className="flex-1 md:w-3/5 flex flex-col border-b md:border-b-0 md:border-r border-white/10 overflow-hidden">
          {/* Live Execution Pipeline Strip */}
          <div className="px-4 sm:px-6 py-2.5 border-b border-white/5 bg-[#10141B]/70 flex items-center gap-1.5 sm:gap-2 overflow-x-auto scrollbar-hide">
            {PIPELINE_STAGES.map((stage, idx) => {
              const failedStage =
                computerState.lastVerified === false &&
                !computerState.isRunning &&
                idx === Math.min(3, Math.max(0, computerState.currentStepIdx))
              const done = !failedStage && activeStageIdx > idx
              const active = !failedStage && activeStageIdx === idx
              return (
                <div key={stage} className="flex items-center gap-1.5 sm:gap-2 shrink-0">
                  <span
                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[10px] font-medium border transition-colors ${failedStage
                      ? 'text-rose-300 bg-rose-500/10 border-rose-500/35'
                      : done
                        ? 'text-emerald-300 bg-emerald-500/10 border-emerald-500/30'
                        : active
                          ? 'text-cyan-200 bg-cyan-500/15 border-cyan-400/40'
                          : 'text-jarvis-muted/70 bg-white/[0.02] border-white/10'
                      }`}
                  >
                    <span
                      className={`w-1.5 h-1.5 rounded-full ${failedStage
                        ? 'bg-rose-400'
                        : done
                          ? 'bg-emerald-400'
                          : active
                            ? 'bg-cyan-400 animate-pulse'
                            : 'bg-white/20'
                        }`}
                    />
                    {stage}
                  </span>
                  {idx < PIPELINE_STAGES.length - 1 && (
                    <span className="text-white/15 text-[10px]">→</span>
                  )}
                </div>
              )
            })}
          </div>

          {/* Scrollable Journal / Friendly Empty State */}
          <div ref={scrollRef} className="flex-1 overflow-y-auto p-4 sm:p-6 space-y-4 scrollbar-thin">
            {/* Phase E: Compact Do/Teach, Speed, Privacy & Undo Control Strip */}
            <div className="flex flex-wrap items-center gap-2 text-[10px]">
              <div className="inline-flex rounded-full bg-[#131822] border border-white/10 p-0.5">
                {(['do', 'teach'] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => updatePrefs({ mode: m })}
                    className={`px-2.5 py-0.5 rounded-full font-medium capitalize transition-colors cursor-pointer ${
                      controlMode === m
                        ? m === 'teach'
                          ? 'bg-cyan-500/20 text-cyan-200 border border-cyan-400/40'
                          : 'bg-emerald-500/20 text-emerald-200 border border-emerald-400/40'
                        : 'text-jarvis-muted hover:text-white'
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>

              <select
                id="computer-speed-select"
                name="execution_speed"
                aria-label="Execution speed"
                value={controlSpeed}
                onChange={(e) => updatePrefs({ speed: e.target.value })}
                className="px-2 py-1 rounded-full bg-[#131822] border border-white/10 text-jarvis-light font-mono text-[10px] focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400"
              >
                <option value="careful">Speed: Careful</option>
                <option value="normal">Speed: Normal</option>
                <option value="fast">Speed: Fast</option>
              </select>

              <select
                id="computer-privacy-select"
                name="privacy_mode"
                aria-label="Privacy mode"
                value={privacyMode}
                onChange={(e) => updatePrefs({ privacy_mode: e.target.value })}
                className="px-2 py-1 rounded-full bg-[#131822] border border-white/10 text-jarvis-light font-mono text-[10px] focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400"
              >
                <option value="local_only">Privacy: Local</option>
                <option value="hybrid">Privacy: Hybrid</option>
                <option value="cloud_fast">Privacy: Cloud</option>
              </select>

              {computerState.undoAvailable && (
                <button
                  type="button"
                  onClick={() => {
                    setComputerState({ undoAvailable: null })
                    sendControlCommand?.('undo_last_action')
                  }}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full bg-violet-500/15 text-violet-200 border border-violet-400/35 hover:bg-violet-500/25 cursor-pointer"
                  title={computerState.undoAvailable.description}
                >
                  <RotateCcw size={10} />
                  <span>Undo</span>
                </button>
              )}
            </div>

            {computerState.pausedByUser && (
              <div className="p-3 rounded-2xl border border-amber-400/35 bg-amber-500/10 flex flex-wrap items-center justify-between gap-2 text-xs">
                <div className="flex items-center gap-2 text-amber-200">
                  <Pause size={14} className="shrink-0" />
                  <span>{computerState.pauseReason || 'Paused — you took control.'}</span>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => {
                      setComputerState({ pausedByUser: false, pauseReason: null })
                      sendControlCommand?.('resume_task')
                    }}
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-medium bg-emerald-500/20 text-emerald-200 border border-emerald-400/35 hover:bg-emerald-500/30 cursor-pointer"
                  >
                    <Play size={10} />
                    <span>Resume</span>
                  </button>
                </div>
              </div>
            )}

            {confirmRequest && (
              <ConfirmationInterlock request={confirmRequest} />
            )}
            {computerState.planDescription ? (
              <div className="p-4 rounded-2xl bg-[#131822] border border-white/10 space-y-3 shadow-lg">
                <div className="flex items-center justify-between border-b border-white/10 pb-2 text-xs">
                  <span className="text-jarvis-muted font-medium">Active Plan</span>
                  {computerState.isRunning && (
                    <span className="text-amber-300 font-mono text-[11px] flex items-center gap-1">
                      <Clock size={11} className="animate-spin" />
                      <span>Running</span>
                    </span>
                  )}
                </div>

                <p className="text-sm font-medium text-white">{computerState.planDescription}</p>

                {computerState.steps.length > 0 && (
                  <div className="space-y-2 pt-1">
                    {computerState.steps.map((step, idx) => {
                      const isDone =
                        idx < computerState.currentStepIdx || idx < computerState.stepResults.length
                      const isActive = idx === computerState.currentStepIdx && computerState.isRunning
                      const result = computerState.stepResults[idx]

                      return (
                        <div
                          key={idx}
                          className={`flex items-center gap-3 p-2.5 rounded-xl border text-xs transition-colors ${isActive
                            ? 'bg-cyan-500/10 border-cyan-400/35 text-white'
                            : isDone
                              ? result?.verified === false
                                ? 'bg-rose-500/10 border-rose-500/30 text-rose-200'
                                : 'bg-emerald-500/5 border-emerald-500/20 text-jarvis-light'
                              : 'bg-white/[0.02] border-white/5 text-jarvis-muted/70'
                            }`}
                        >
                          <span className="w-5 h-5 rounded-full flex items-center justify-center shrink-0 bg-black/30">
                            {isDone ? (
                              result?.verified === false ? (
                                <XCircle size={13} className="text-rose-400" />
                              ) : (
                                <Check size={13} className="text-emerald-400" />
                              )
                            ) : isActive ? (
                              <span className="w-2 h-2 rounded-full bg-cyan-400 animate-pulse" />
                            ) : (
                              <span className="w-1.5 h-1.5 rounded-full bg-white/25" />
                            )}
                          </span>

                          <span className="flex-1 min-w-0 break-words">{step}</span>

                          {result && (
                            <span
                              className={`text-[10px] font-medium px-2 py-0.5 rounded-full ${result.verified === false
                                ? 'text-rose-300 bg-rose-500/10'
                                : 'text-emerald-300 bg-emerald-500/10'
                                }`}
                            >
                              {result.verified === false ? 'Failed' : 'Verified'}
                            </span>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}

                {computerState.lastResponse && (
                  <div className="mt-3 p-3.5 rounded-xl bg-[#0C0F14] border border-white/10 text-xs text-[#E6EAF2] leading-relaxed">
                    <span className="text-cyan-300 font-medium text-[10px] uppercase tracking-wider block mb-1">
                      Assistant Report
                    </span>
                    {computerState.lastResponse}
                  </div>
                )}
              </div>
            ) : (
              <div className="max-w-lg mx-auto py-4 sm:py-6 space-y-5">
                <div className="text-center space-y-1.5">
                  <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-cyan-500/10 border border-cyan-500/20 text-[10px] font-medium text-cyan-300">
                    <Sparkles size={11} />
                    <span>Pick an action or speak to the orb</span>
                  </div>
                  <h3 className="text-base font-semibold text-white">
                    What should JARVIS do on your computer?
                  </h3>
                  <p className="text-xs text-jarvis-muted">
                    Every step is observed, verified, and asks before taking risky actions.
                  </p>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  {QUICK_CARDS.map((card) => {
                    const Icon = card.icon
                    return (
                      <button
                        key={card.title}
                        type="button"
                        onClick={() => sendMessage(card.command)}
                        className="group p-3.5 rounded-2xl bg-[#131822] hover:bg-[#19202D] border border-white/10 hover:border-cyan-400/35 text-left transition-all cursor-pointer flex items-start gap-3"
                      >
                        <div className={`p-2 rounded-xl border shrink-0 ${card.accent}`}>
                          <Icon size={16} />
                        </div>
                        <div className="min-w-0 space-y-0.5">
                          <div className="text-xs font-semibold text-white group-hover:text-cyan-200 transition-colors">
                            {card.title}
                          </div>
                          <div className="text-[11px] text-jarvis-muted leading-snug">
                            {card.hint}
                          </div>
                        </div>
                      </button>
                    )
                  })}
                </div>
              </div>
            )}
          </div>

          {/* Bottom Command Input Bar */}
          <div className="p-3 pb-14 border-t border-white/10 bg-[#12161E]">
            <div className="flex items-center gap-2">
              <input
                ref={inputRef}
                id="computer-instruct-input"
                name="computer_instruction"
                type="text"
                aria-label="Instruct Jarvis"
                placeholder="Instruct Jarvis... (e.g. 'Open Downloads')"
                onKeyDown={handleKeyDown}
                className="flex-1 min-w-0 px-3.5 py-2.5 rounded-xl bg-[#0C0F14] border border-white/10 text-xs text-white placeholder-jarvis-muted focus-visible:ring-2 focus-visible:ring-cyan-400/60 focus-visible:outline-none transition-colors"
              />
              <button
                type="button"
                onClick={handleSend}
                className="px-4 py-2.5 rounded-xl bg-gradient-to-r from-cyan-500 to-blue-600 hover:from-cyan-400 hover:to-blue-500 text-white font-semibold text-xs flex items-center gap-1.5 transition-all cursor-pointer shadow-lg shadow-cyan-500/20 shrink-0"
              >
                <span>Run</span>
                <Send size={12} />
              </button>
            </div>
          </div>
        </div>

        {/* RIGHT COLUMN: LIVE MACHINE FOCUS & SAFETY INTERLOCK */}
        <div className="md:w-2/5 p-4 sm:p-5 pb-16 space-y-4 overflow-y-auto scrollbar-thin bg-[#10141B]/60">
          {/* Active OS Focus Cards */}
          <div className="rounded-2xl border border-white/10 bg-[#131822] p-4 space-y-3">
            <div className="flex items-center justify-between gap-2 border-b border-white/10 pb-2.5 text-xs whitespace-nowrap">
              <span className="text-white font-semibold flex items-center gap-2 whitespace-nowrap">
                <Laptop size={14} className="text-cyan-400 shrink-0" />
                <span>Machine Focus</span>
              </span>
              <span className="text-[10px] font-mono text-jarvis-muted whitespace-nowrap">Live state</span>
            </div>

            <div className="space-y-2.5 text-xs">
              <div className="flex items-center justify-between gap-3 p-2.5 rounded-xl bg-[#0C0F14] border border-white/5">
                <span className="text-jarvis-muted flex items-center gap-2 shrink-0">
                  <AppWindow size={13} className="text-sky-400" />
                  <span>App</span>
                </span>
                <span className="text-white font-medium truncate">{activeApp}</span>
              </div>

              <div className="flex items-center justify-between gap-3 p-2.5 rounded-xl bg-[#0C0F14] border border-white/5">
                <span className="text-jarvis-muted flex items-center gap-2 shrink-0">
                  <FolderOpen size={13} className="text-amber-400" />
                  <span>Window</span>
                </span>
                <span className="text-white font-medium truncate">{activeWindow}</span>
              </div>

              <div className="flex items-center justify-between gap-3 p-2.5 rounded-xl bg-[#0C0F14] border border-white/5">
                <span className="text-jarvis-muted flex items-center gap-2 shrink-0">
                  <Globe size={13} className="text-emerald-400" />
                  <span>{isExplorer ? 'Folder' : 'Page'}</span>
                </span>
                <span className="flex items-center gap-1.5 min-w-0">
                  {computerState.lastVerified === false && isExplorer && (
                    <span className="text-[9px] font-mono uppercase tracking-wide text-amber-300/80 bg-amber-500/10 border border-amber-500/20 px-1.5 py-0.5 rounded shrink-0">
                      prev
                    </span>
                  )}
                  <span
                    className={`font-mono text-[11px] truncate ${
                      computerState.lastVerified === false && isExplorer
                        ? 'text-jarvis-muted'
                        : 'text-jarvis-light'
                    }`}
                  >
                    {activeUrl}
                  </span>
                </span>
              </div>
            </div>
          </div>

          {/* Diagnostic Telemetry Accordion */}
          <LiveScreenPreview
            previewEnabled={previewEnabled}
            frameBase64={computerState.previewFrameBase64 || null}
            frameWidth={computerState.previewFrameWidth || null}
            frameHeight={computerState.previewFrameHeight || null}
            cursorTarget={computerState.cursorTarget || null}
            sensitiveReason={computerState.sensitiveBlockedReason || null}
            isRunning={computerState.isRunning}
            onTogglePreview={() => updatePrefs({ preview_enabled: !previewEnabled })}
            onPauseTakeControl={() => sendControlCommand?.('pause_task')}
          />

          <div className="border border-white/10 bg-[#131822] rounded-2xl overflow-hidden text-xs">
            <button
              type="button"
              onClick={() => setDebugOpen(!debugOpen)}
              className="w-full px-4 py-3 flex items-center justify-between text-left hover:bg-white/[0.03] transition-colors cursor-pointer"
            >
              <span className="text-jarvis-light flex items-center gap-2 font-medium">
                <Terminal size={13} className="text-cyan-400" />
                <span>Protocol Telemetry</span>
              </span>
              <span className="text-jarvis-muted font-mono text-[11px]">
                {debugOpen ? 'Hide' : 'Inspect'}
              </span>
            </button>

            {debugOpen && (
              <div className="p-4 pt-2 border-t border-white/10 space-y-2 text-[11px] font-mono text-jarvis-muted">
                <div className="flex justify-between gap-2">
                  <span>Active Directory</span>
                  <span className="text-jarvis-light truncate">{activeDirectory}</span>
                </div>
                <div className="flex justify-between gap-2">
                  <span>Task ID</span>
                  <span className="text-jarvis-light truncate">{computerState.taskId || 'none'}</span>
                </div>
                <div className="flex justify-between gap-2">
                  <span>Step Index</span>
                  <span className="text-jarvis-light">
                    {computerState.currentStepIdx} / {computerState.steps.length}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span>Safety Gate</span>
                  <span className="text-emerald-300 inline-flex items-center gap-1">
                    <ShieldCheck size={11} />
                    <span>Fail-closed</span>
                  </span>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
