import { ShieldAlert } from 'lucide-react'

export interface ConfirmationRequest {
  tool: string
  target: string
  params?: Record<string, any>
  dangerLevel?: 'high' | 'medium' | 'critical'
  blastRadius?: string
}

interface ConfirmationInterlockProps {
  request: ConfirmationRequest | null
  className?: string
  isMobileSticky?: boolean
}

/**
 * Read-only safety notice for the semantic computer-agent path.
 *
 * The current backend can pause a high-risk action but cannot yet resume the
 * exact pending task after authenticated approval. Showing an Authorize
 * button here would be misleading and could start a separate task.
 */
export function ConfirmationInterlock({
  request,
  className = '',
  isMobileSticky = false,
}: ConfirmationInterlockProps) {
  if (!request) return null

  const isCritical = request.dangerLevel === 'critical' || request.tool.toLowerCase().includes('delete')
  const containerClasses = isMobileSticky
    ? 'fixed bottom-0 inset-x-0 z-50 border-t-2 border-[#D97736] bg-[#16191E] shadow-2xl p-4 md:static md:border md:rounded md:shadow-none'
    : 'border-l-4 border-l-[#D97736] border border-[#262B35] bg-[#16191E] rounded p-4 shadow-lg'

  return (
    <div className={`${containerClasses} ${className} text-[#E1E4EA]`}>
      <div className="flex items-start gap-2 pb-3 border-b border-[#262B35]">
        <span className="p-1 rounded bg-[#D97736]/15 text-[#D97736]">
          <ShieldAlert size={16} />
        </span>
        <div>
          <h4 className="text-xs font-semibold tracking-wide text-[#E1E4EA] font-sans">
            Action blocked — approval workflow unavailable
          </h4>
          <p className="text-[11px] text-[#D97736] mt-1">
            This action was not executed. This build cannot securely resume an approved action yet.
            Do not retry it by sending a separate confirmation message.
          </p>
        </div>
      </div>

      <div className="py-3 space-y-2 text-xs">
        <div className="flex items-start justify-between gap-2">
          <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0">Command:</span>
          <span className="font-mono font-medium text-[#E1E4EA] bg-[#0E1013] px-2 py-0.5 rounded border border-[#262B35] truncate flex-1">
            {request.tool}
          </span>
        </div>
        <div className="flex items-start justify-between gap-2">
          <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0">Target:</span>
          <span className="font-mono text-[#E1E4EA] bg-[#0E1013] px-2 py-0.5 rounded border border-[#262B35] break-all flex-1">
            {request.target}
          </span>
        </div>
        <div className="flex items-start justify-between gap-2">
          <span className="text-[#828997] font-mono text-[11px] w-20 shrink-0">Impact:</span>
          <span className={`font-sans font-medium text-[11px] ${isCritical ? 'text-[#E2604E]' : 'text-[#D97736]'}`}>
            {request.blastRadius || (isCritical ? 'Permanent alteration to local files' : 'Dispatches an external side effect')}
          </span>
        </div>
      </div>

      <p className="pt-3 border-t border-[#262B35] text-[11px] text-[#828997]">
        No approval control is available until the server-side protocol supports authenticated,
        expiring, one-time approval and exact-task resumption.
      </p>
    </div>
  )
}
