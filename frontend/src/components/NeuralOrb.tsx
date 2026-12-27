import { useEffect, useRef, useState } from 'react'

export type OrbMode =
  | 'idle'
  | 'listening'
  | 'thinking'
  | 'executing'
  | 'speaking'
  | 'error'

interface NeuralOrbProps {
  mode: OrbMode
  size?: number
  interactive?: boolean
  onClick?: () => void
  ariaLabel?: string
}

interface Palette {
  core: [string, string, string]
  aura: string
  ring: string
  particle: string
  speed: number
  amplitude: number
}

const PALETTES: Record<OrbMode, Palette> = {
  idle: {
    core: ['#38bdf8', '#2563eb', '#4f46e5'],
    aura: 'rgba(56, 189, 248, 0.28)',
    ring: 'rgba(96, 165, 250, 0.45)',
    particle: 'rgba(125, 211, 252, 0.85)',
    speed: 0.75,
    amplitude: 0.045,
  },
  listening: {
    core: ['#22d3ee', '#06b6d4', '#3b82f6'],
    aura: 'rgba(34, 211, 238, 0.42)',
    ring: 'rgba(34, 211, 238, 0.75)',
    particle: 'rgba(165, 243, 252, 0.95)',
    speed: 1.85,
    amplitude: 0.13,
  },
  thinking: {
    core: ['#a78bfa', '#6366f1', '#38bdf8'],
    aura: 'rgba(129, 140, 248, 0.38)',
    ring: 'rgba(167, 139, 250, 0.7)',
    particle: 'rgba(196, 181, 253, 0.95)',
    speed: 2.35,
    amplitude: 0.085,
  },
  executing: {
    core: ['#fbbf24', '#f59e0b', '#d97736'],
    aura: 'rgba(245, 158, 11, 0.36)',
    ring: 'rgba(251, 191, 36, 0.75)',
    particle: 'rgba(253, 230, 138, 0.95)',
    speed: 2.6,
    amplitude: 0.1,
  },
  speaking: {
    core: ['#34d399', '#10b981', '#22d3ee'],
    aura: 'rgba(52, 211, 153, 0.4)',
    ring: 'rgba(52, 211, 153, 0.72)',
    particle: 'rgba(167, 243, 208, 0.95)',
    speed: 2.1,
    amplitude: 0.145,
  },
  error: {
    core: ['#fb7185', '#ef4444', '#b91c1c'],
    aura: 'rgba(239, 68, 68, 0.36)',
    ring: 'rgba(248, 113, 113, 0.7)',
    particle: 'rgba(254, 202, 202, 0.9)',
    speed: 1.2,
    amplitude: 0.075,
  },
}

/**
 * Interactive, state-driven, audio-reactive HTML5 Canvas orb.
 * Smooth 60fps organic harmonic membranes + orbital particles + real Web Audio
 * mic RMS metering when listening (graceful harmonic fallback otherwise).
 */
export function NeuralOrb({
  mode,
  size = 196,
  interactive = true,
  onClick,
  ariaLabel = 'Toggle JARVIS voice assistant',
}: NeuralOrbProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const modeRef = useRef<OrbMode>(mode)
  const hoveredRef = useRef(false)
  const [isHovered, setIsHovered] = useState(false)

  useEffect(() => {
    modeRef.current = mode
  }, [mode])

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    canvas.width = size * dpr
    canvas.height = size * dpr
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)

    const prefersReduced =
      typeof window !== 'undefined' &&
      window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

    let rafId = 0
    let t = 0
    let smoothEnergy = 0
    let lastTime = performance.now()

    // Optional live microphone analyser when listening.
    let audioCtx: AudioContext | null = null
    let analyser: AnalyserNode | null = null
    let freqData: Uint8Array<ArrayBuffer> | null = null
    let micStream: MediaStream | null = null

    const stopMic = () => {
      if (micStream) {
        micStream.getTracks().forEach((tr) => tr.stop())
        micStream = null
      }
      if (audioCtx) {
        audioCtx.close().catch(() => {})
        audioCtx = null
      }
      analyser = null
      freqData = null
    }

    const startMic = async () => {
      if (modeRef.current !== 'listening' || analyser || prefersReduced) return
      try {
        if (!navigator.mediaDevices?.getUserMedia) return
        micStream = await navigator.mediaDevices.getUserMedia({ audio: true })
        audioCtx = new AudioContext()
        const src = audioCtx.createMediaStreamSource(micStream)
        analyser = audioCtx.createAnalyser()
        analyser.fftSize = 64
        src.connect(analyser)
        freqData = new Uint8Array(new ArrayBuffer(analyser.frequencyBinCount))
      } catch {
        // Permission denied or no mic — graceful synthetic pulse continues.
        stopMic()
      }
    }

    const drawBlob = (
      cx: number,
      cy: number,
      baseR: number,
      phase: number,
      amp: number,
      points: number
    ) => {
      ctx.beginPath()
      for (let i = 0; i <= points; i++) {
        const angle = (i / points) * Math.PI * 2
        const wave =
          Math.sin(angle * 3 + phase) * 0.55 +
          Math.cos(angle * 5 - phase * 1.35) * 0.3 +
          Math.sin(angle * 2 + phase * 0.7) * 0.15
        const r = baseR * (1 + wave * amp)
        const x = cx + Math.cos(angle) * r
        const y = cy + Math.sin(angle) * r
        if (i === 0) ctx.moveTo(x, y)
        else ctx.lineTo(x, y)
      }
      ctx.closePath()
    }

    const render = (now: number) => {
      const dt = Math.min(0.05, (now - lastTime) / 1000)
      lastTime = now

      const curMode = modeRef.current
      const pal = PALETTES[curMode]

      if (curMode === 'listening' && !analyser) {
        startMic()
      } else if (curMode !== 'listening' && analyser) {
        stopMic()
      }

      // Compute target energy (real mic RMS if active, else smooth harmonic).
      let targetEnergy = 0
      if (analyser && freqData) {
        analyser.getByteFrequencyData(freqData)
        let sum = 0
        for (let i = 0; i < freqData.length; i++) sum += freqData[i]
        targetEnergy = Math.min(1, (sum / freqData.length) / 96)
      } else if (curMode === 'listening' || curMode === 'speaking') {
        targetEnergy = 0.45 + 0.35 * Math.sin(t * 2.8) + 0.2 * Math.sin(t * 5.3)
      } else if (curMode === 'thinking' || curMode === 'executing') {
        targetEnergy = 0.3 + 0.18 * Math.sin(t * 3.1)
      } else {
        targetEnergy = 0.1 + 0.08 * Math.sin(t * 1.3)
      }

      // EMA smoothing (prevents jittery reactions).
      smoothEnergy += (targetEnergy - smoothEnergy) * 0.14
      if (!prefersReduced) {
        t += dt * pal.speed
      }

      const cx = size / 2
      const cy = size / 2
      const hoverBoost = hoveredRef.current ? 1.05 : 1
      const baseR = size * 0.29 * hoverBoost * (1 + smoothEnergy * 0.08)

      ctx.clearRect(0, 0, size, size)

      // 1. Ambient outer glow
      const auraGrad = ctx.createRadialGradient(cx, cy, baseR * 0.25, cx, cy, size * 0.5)
      auraGrad.addColorStop(0, pal.aura)
      auraGrad.addColorStop(1, 'rgba(0,0,0,0)')
      ctx.fillStyle = auraGrad
      ctx.beginPath()
      ctx.arc(cx, cy, size * 0.5, 0, Math.PI * 2)
      ctx.fill()

      // 2. Acoustic ripple rings (listening / speaking / executing)
      const showRipples =
        curMode === 'listening' || curMode === 'speaking' || curMode === 'executing'
      if (showRipples && !prefersReduced) {
        for (let r = 0; r < 2; r++) {
          const progress = (t * 0.42 + r * 0.5) % 1
          const rippleR = baseR * (1.1 + progress * 0.62)
          ctx.strokeStyle = pal.ring
          ctx.globalAlpha = (1 - progress) * (0.4 + smoothEnergy * 0.45)
          ctx.lineWidth = 1.4
          ctx.beginPath()
          ctx.arc(cx, cy, rippleR, 0, Math.PI * 2)
          ctx.stroke()
        }
        ctx.globalAlpha = 1
      }

      // 3. Rotating 3D Fibonacci particle shell (voiceorbs / AIOrb inspired)
      const shellCount = curMode === 'thinking' || curMode === 'executing' ? 42 : 28
      const goldenAngle = Math.PI * (3 - Math.sqrt(5))
      const spinY = t * (curMode === 'thinking' || curMode === 'executing' ? 0.65 : 0.24)
      const tiltX = 0.42
      const shellR = baseR * (1.28 + smoothEnergy * 0.14)
      for (let i = 0; i < shellCount; i++) {
        const y0 = 1 - (i / (shellCount - 1)) * 2
        const rSlice = Math.sqrt(Math.max(0, 1 - y0 * y0))
        const theta = goldenAngle * i + spinY
        const x0 = Math.cos(theta) * rSlice
        const z0 = Math.sin(theta) * rSlice
        const y1 = y0 * Math.cos(tiltX) - z0 * Math.sin(tiltX)
        const z1 = y0 * Math.sin(tiltX) + z0 * Math.cos(tiltX)
        const depth = (z1 + 1) / 2
        const px = cx + x0 * shellR
        const py = cy + y1 * shellR
        const pr = (0.9 + depth * 1.9) * (1 + smoothEnergy * 0.25)
        ctx.fillStyle = pal.particle
        ctx.globalAlpha = 0.18 + depth * 0.72
        ctx.beginPath()
        ctx.arc(px, py, Math.max(0.7, pr), 0, Math.PI * 2)
        ctx.fill()
      }
      ctx.globalAlpha = 1

      // 4. Layered fluid harmonic aurora membranes + internal caustic glow
      const amp = pal.amplitude + smoothEnergy * 0.085
      const grad1 = ctx.createLinearGradient(cx - baseR, cy - baseR, cx + baseR, cy + baseR)
      grad1.addColorStop(0, pal.core[0])
      grad1.addColorStop(0.5, pal.core[1])
      grad1.addColorStop(1, pal.core[2])

      ctx.save()
      ctx.globalAlpha = 0.42
      ctx.fillStyle = pal.core[2]
      drawBlob(cx, cy, baseR * 1.11, -t * 1.1 + 1.2, amp * 1.18, 72)
      ctx.fill()
      ctx.restore()

      ctx.save()
      ctx.globalAlpha = 0.92
      ctx.fillStyle = grad1
      drawBlob(cx, cy, baseR, t * 1.25, amp, 72)
      ctx.fill()
      ctx.restore()

      // Swirling internal aurora ribbon (shifts smoothly inside the glass sphere)
      ctx.save()
      ctx.globalCompositeOperation = 'screen'
      const ribX = cx + Math.cos(t * 0.85) * baseR * 0.28
      const ribY = cy + Math.sin(t * 1.1) * baseR * 0.24
      const ribGrad = ctx.createRadialGradient(ribX, ribY, baseR * 0.05, ribX, ribY, baseR * 0.78)
      ribGrad.addColorStop(0, pal.core[0])
      ribGrad.addColorStop(1, 'rgba(0,0,0,0)')
      ctx.fillStyle = ribGrad
      drawBlob(cx, cy, baseR * 0.97, t * 1.25, amp * 0.8, 64)
      ctx.fill()
      ctx.restore()

      // 5. Crisp glass rim + specular highlight
      ctx.save()
      const rimGrad = ctx.createLinearGradient(cx - baseR, cy - baseR, cx + baseR, cy + baseR)
      rimGrad.addColorStop(0, 'rgba(255,255,255,0.62)')
      rimGrad.addColorStop(0.5, 'rgba(255,255,255,0.08)')
      rimGrad.addColorStop(1, 'rgba(255,255,255,0.34)')
      ctx.strokeStyle = rimGrad
      ctx.lineWidth = 1.4
      drawBlob(cx, cy, baseR, t * 1.25, amp, 72)
      ctx.stroke()
      ctx.restore()

      const coreGrad = ctx.createRadialGradient(
        cx - baseR * 0.28,
        cy - baseR * 0.28,
        baseR * 0.05,
        cx,
        cy,
        baseR * 0.95
      )
      coreGrad.addColorStop(0, 'rgba(255, 255, 255, 0.78)')
      coreGrad.addColorStop(0.32, 'rgba(255, 255, 255, 0.16)')
      coreGrad.addColorStop(1, 'rgba(255, 255, 255, 0)')
      ctx.fillStyle = coreGrad
      drawBlob(cx, cy, baseR * 0.92, t * 1.25, amp * 0.65, 64)
      ctx.fill()

      if (!prefersReduced) {
        rafId = requestAnimationFrame(render)
      }
    }

    rafId = requestAnimationFrame(render)

    return () => {
      cancelAnimationFrame(rafId)
      stopMic()
    }
  }, [size])

  const sharedStyle = { width: size, height: size }

  if (!interactive) {
    return (
      <div className="relative flex items-center justify-center" style={sharedStyle}>
        <canvas ref={canvasRef} style={sharedStyle} />
      </div>
    )
  }

  return (
    <button
      type="button"
      onClick={onClick}
      onMouseEnter={() => {
        hoveredRef.current = true
        setIsHovered(true)
      }}
      onMouseLeave={() => {
        hoveredRef.current = false
        setIsHovered(false)
      }}
      aria-label={ariaLabel}
      style={sharedStyle}
      className={`relative flex items-center justify-center rounded-full cursor-pointer transition-transform duration-300 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400/80 ${
        isHovered ? 'scale-[1.03]' : 'scale-100'
      }`}
    >
      <canvas ref={canvasRef} style={sharedStyle} className="pointer-events-none" />
    </button>
  )
}
