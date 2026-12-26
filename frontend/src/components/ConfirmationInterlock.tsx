import { useEffect, useRef, useState } from 'react'
import { Clock, X, Check, ShieldAlert } from 'lucide-react'

export interface ConfirmationRequest {
  actionId: string
  tool: string
  target: string
  params?: Record<string, any>
  dangerLevel?: 'high' | 'medium' | 'critical'
  blastRadius?: string
  confirmationTimeoutSeconds?: number
  timeoutSeconds?: number
  onApprove: (actionId: string) => void
  onDecline: (actionId: string) => void
}

interface ConfirmationInterlockProps {
  request: ConfirmationRequest | null
  className?: string
}

export function ConfirmationInterlock({
  request,
  className = '',
}: ConfirmationInterlockProps) {
  const initialSeconds = request?.confirmationTimeoutSeconds ?? 120
  const actionId = request?.actionId ?? null

  const [secondsRemaining, setSecondsRemaining] = useState<number>(initialSeconds)
  const onDeclineRef = useRef<((id: string) => void) | null>(null)
  const didExpireRef = useRef<boolean>(false)

  useEffect(() => {
    onDeclineRef.current = request?.onDecline ?? null
  }, [request?.onDecline])

  // Start / reset countdown ONLY when a new actionId arrives (never on parent re-renders).
  useEffect(() => {
    if (!actionId) return
    didExpireRef.current = false
    setSecondsRemaining(initialSeconds)

    const timer = window.setInterval(() => {
      setSecondsRemaining((prev) => (prev > 0 ? prev - 1 : 0))
    }, 1000)

    // Safety-first keyboard shortcut: Escape ALWAYS vetoes/declines.
    // Bare Enter is intentionally NOT bound globally so typing or focus
    // changes can never accidentally authorize an external/destructive action.
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onDeclineRef.current?.(actionId)
      }
    }

    window.addEventListener('keydown', handleKeyDown)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('keydown', handleKeyDown)
    }
  }, [actionId, initialSeconds])

  // Fire timeout decline cleanly outside the React state updater.
  useEffect(() => {
    if (!actionId || secondsRemaining > 0 || didExpireRef.current) return
    didExpireRef.current = true
    onDeclineRef.current?.(actionId)
  }, [actionId, secondsRemaining])

  if (!request) return null

  const isCritical = request.dangerLevel === 'critical' || request.tool.includes('delete')
  const paramEntries = request.params ? Object.entries(request.params).filter(([, v]) => v !== undefined && v !== null && v !== '') : []

  return (
    <div
      role="alertdialog"
      aria-labelledby="confirm-interlock-title"
      aria-describedby="confirm-interlock-desc"
      className={`border-l-4 border-l-[#D97736] border border-[#D97736]/35 bg-[#16191E] rounded-2xl p-4 shadow-xl text-[#E1E4EA] overflow-hidden ${className}`}
    >
      {/* Top Banner: Status & Clock */}
      <div className="flex flex-wrap items-start justify-between gap-2 pb-3 border-b border-[#262B35]">
        <div className="flex items-start gap-2.5 min-w-0 flex-1">
          <span className="p-1.5 rounded-lg bg-[#D97736]/15 text-[#D97736] shrink-0 mt-0.5">
            <ShieldAlert size={16} />
          </span>
          <div className="min-w-0">
            <h4
              id="confirm-interlock-title"
              className="text-xs font-semibold tracking-wide text-[#E1E4EA] font-sans leading-snug"
            >
              Action Requires Human Approval
            </h4>
            <p className="text-[11px] text-[#828997]">
              Safety barrier active on your local machine
            </p>
          </div>
        </div>

        {/* Real-time countdown timer */}
        <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-[#0E1013] border border-[#262B35] font-mono text-[11px] text-[#D97736] whitespace-nowrap shrink-0">
          <Clock size={12} className="animate-pulse shrink-0" />
          <span>{secondsRemaining}s remaining</span>
        </div>
      </div>

      {/* Target, Parameters & Blast Radius Body */}
      <div id="confirm-interlock-desc" className="py-3 space-y-2 text-xs">
        <div className="flex items-start gap-2">
          <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0 pt-0.5">Command:</span>
          <span className="font-mono font-medium text-[#E1E4EA] bg-[#0E1013] px-2 py-0.5 rounded border border-[#262B35] break-all min-w-0 flex-1">
            {request.tool}
          </span>
        </div>

        <div className="flex items-start gap-2">
          <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0 pt-0.5">Target:</span>
          <span className="font-mono text-[#E1E4EA] bg-[#0E1013] px-2 py-0.5 rounded border border-[#262B35] break-words min-w-0 flex-1">
            {request.target}
          </span>
        </div>

        {paramEntries.length > 0 && (
          <div className="flex items-start gap-2">
            <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0 pt-0.5">Details:</span>
            <div className="bg-[#0E1013] px-2.5 py-1.5 rounded border border-[#262B35] flex-1 min-w-0 space-y-1 font-mono text-[11px]">
              {paramEntries.map(([key, value]) => (
                <div key={key} className="flex items-start gap-2 break-words">
                  <span className="text-[#828997] shrink-0">{key}:</span>
                  <span className="text-[#E1E4EA] min-w-0 break-words">
                    {typeof value === 'string' ? value : JSON.stringify(value)}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="flex items-start gap-2">
          <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0 pt-0.5">Impact:</span>
          <span
            className={`font-sans font-medium text-[11px] flex-1 min-w-0 break-words ${
              isCritical ? 'text-[#E2604E]' : 'text-[#D97736]'
            }`}
          >
            {request.blastRadius ||
              (isCritical
                ? 'Permanent alteration to local files'
                : 'Dispatches active external side-effect')}
          </span>
        </div>
      </div>

      {/* Primary Action Buttons (contained cleanly inside card) */}
      <div className="pt-3 border-t border-[#262B35] flex flex-wrap items-center justify-end gap-2.5">
        <button
          type="button"
          onClick={() => request.onDecline(request.actionId)}
          className="inline-flex items-center justify-center gap-2 px-3.5 py-2 text-xs font-medium text-[#E1E4EA] bg-[#0E1013] hover:bg-[#262B35] border border-[#262B35] rounded-xl transition-colors focus-visible:ring-2 focus-visible:ring-[#E2604E] cursor-pointer whitespace-nowrap"
          title="Press Escape to decline action"
        >
          <X size={14} className="text-[#E2604E] shrink-0" />
          <span>Decline</span>
          <kbd className="hidden sm:inline px-1 py-0.5 text-[9px] font-mono text-[#828997] bg-[#16191E] rounded border border-[#262B35]">
            Esc
          </kbd>
        </button>

        <button
          type="button"
          onClick={() => request.onApprove(request.actionId)}
          className="inline-flex items-center justify-center gap-2 px-4 py-2 text-xs font-semibold text-[#0E1013] bg-[#D97736] hover:bg-[#D97736]/90 rounded-xl transition-colors focus-visible:ring-2 focus-visible:ring-[#D97736] cursor-pointer whitespace-nowrap"
          title="Click to authorize this action"
        >
          <Check size={14} className="shrink-0" />
          <span>Authorize</span>
        </button>
      </div>
    </div>
  )
}
