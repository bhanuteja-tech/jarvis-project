import { Eye, EyeOff, Pause, ShieldAlert } from 'lucide-react'

interface CursorTarget {
  kind?: string
  x?: number
  y?: number
  rect?: [number, number, number, number]
  label?: string
  mode?: string
  color?: string
}

interface LiveScreenPreviewProps {
  previewEnabled: boolean
  frameBase64: string | null
  frameWidth: number | null
  frameHeight: number | null
  cursorTarget: CursorTarget | null
  sensitiveReason: string | null
  isRunning: boolean
  onTogglePreview: () => void
  onPauseTakeControl: () => void
}

export function LiveScreenPreview({
  previewEnabled,
  frameBase64,
  frameWidth,
  frameHeight,
  cursorTarget,
  sensitiveReason,
  isRunning,
  onTogglePreview,
  onPauseTakeControl,
}: LiveScreenPreviewProps) {
  return (
    <div className="rounded-2xl border border-white/10 bg-[#131822] overflow-hidden text-xs">
      <div className="px-4 py-2.5 flex items-center justify-between gap-2 border-b border-white/10">
        <span className="text-white font-semibold flex items-center gap-2 whitespace-nowrap">
          {previewEnabled ? (
            <Eye size={13} className="text-cyan-400 shrink-0" />
          ) : (
            <EyeOff size={13} className="text-jarvis-muted shrink-0" />
          )}
          <span>Screen Preview</span>
        </span>
        <div className="flex items-center gap-1.5">
          {isRunning && (
            <button
              type="button"
              onClick={onPauseTakeControl}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-medium text-amber-200 bg-amber-500/15 border border-amber-400/35 hover:bg-amber-500/25 cursor-pointer whitespace-nowrap"
            >
              <Pause size={10} />
              <span>Take control</span>
            </button>
          )}
          <button
            type="button"
            onClick={onTogglePreview}
            className={`px-2 py-0.5 rounded-full text-[10px] font-mono border cursor-pointer whitespace-nowrap ${
              previewEnabled
                ? 'text-cyan-200 bg-cyan-500/15 border-cyan-400/35'
                : 'text-jarvis-muted bg-white/[0.03] border-white/10 hover:text-white'
            }`}
          >
            {previewEnabled ? 'On' : 'Off'}
          </button>
        </div>
      </div>

      {!previewEnabled ? (
        <div className="px-4 py-3 text-[11px] text-jarvis-muted">
          Enable preview to view throttled in-memory frames and Teach Mode highlights.
        </div>
      ) : sensitiveReason ? (
        <div className="p-4 flex items-start gap-2.5 text-[11px] text-rose-200 bg-rose-500/10">
          <ShieldAlert size={15} className="text-rose-400 shrink-0 mt-0.5" />
          <span>{sensitiveReason}</span>
        </div>
      ) : frameBase64 ? (
        <div className="relative bg-black aspect-video overflow-hidden">
          <img
            src={`data:image/jpeg;base64,${frameBase64}`}
            alt="Live desktop preview"
            className="w-full h-full object-contain"
          />
          {cursorTarget && cursorTarget.x !== undefined && cursorTarget.y !== undefined && frameWidth && frameHeight && (
            <div
              className="absolute pointer-events-none -translate-x-1/2 -translate-y-1/2"
              style={{
                left: `${Math.min(100, Math.max(0, (cursorTarget.x / Math.max(1, frameWidth)) * 100))}%`,
                top: `${Math.min(100, Math.max(0, (cursorTarget.y / Math.max(1, frameHeight)) * 100))}%`,
              }}
            >
              <span className="block w-5 h-5 rounded-full border-2 border-cyan-400 shadow-[0_0_12px_rgba(34,211,238,0.8)] animate-ping absolute inset-0" />
              <span className="block w-3 h-3 rounded-full bg-cyan-300 border border-white m-1" />
              {cursorTarget.label && (
                <span className="absolute left-6 top-0 px-1.5 py-0.5 rounded bg-[#0C0F14]/90 border border-cyan-400/50 text-[9px] text-cyan-200 whitespace-nowrap font-mono">
                  {cursorTarget.label}
                </span>
              )}
            </div>
          )}
        </div>
      ) : (
        <div className="px-4 py-4 text-[11px] text-jarvis-muted">
          Waiting for next action frame (run &ldquo;capture screen&rdquo; or any step).
        </div>
      )}
    </div>
  )
}
