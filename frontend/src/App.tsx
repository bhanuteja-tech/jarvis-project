import { Suspense, lazy } from 'react'
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { ScrollToTop } from './components/ScrollToTop'
import { PublicLayout } from './components/public/PublicLayout'
import { LandingPage } from './pages/LandingPage'

const FeaturesPage = lazy(() =>
  import('./pages/FeaturesPage').then((m) => ({ default: m.FeaturesPage }))
)
const HowItWorksPage = lazy(() =>
  import('./pages/HowItWorksPage').then((m) => ({ default: m.HowItWorksPage }))
)
const VoiceAgentPage = lazy(() =>
  import('./pages/VoiceAgentPage').then((m) => ({ default: m.VoiceAgentPage }))
)
const CareerIntelligencePage = lazy(() =>
  import('./pages/CareerIntelligencePage').then((m) => ({ default: m.CareerIntelligencePage }))
)
const ArchitecturePage = lazy(() =>
  import('./pages/ArchitecturePage').then((m) => ({ default: m.ArchitecturePage }))
)
const AboutPage = lazy(() =>
  import('./pages/AboutPage').then((m) => ({ default: m.AboutPage }))
)
const DocsPage = lazy(() =>
  import('./pages/DocsPage').then((m) => ({ default: m.DocsPage }))
)
const AuthPage = lazy(() =>
  import('./pages/AuthPage').then((m) => ({ default: m.AuthPage }))
)
const DashboardApp = lazy(() =>
  import('./pages/DashboardApp').then((m) => ({ default: m.DashboardApp }))
)
const ComputerDashboardApp = lazy(() =>
  import('./pages/ComputerDashboardApp').then((m) => ({ default: m.ComputerDashboardApp }))
)

function RouteLoader() {
  return (
    <div className="min-h-screen flex items-center justify-center bg-jarvis-bg text-jarvis-muted font-mono text-xs">
      Loading JARVIS...
    </div>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <ScrollToTop />
      <Suspense fallback={<RouteLoader />}>
        <Routes>
          {/* Public Website Routes wrapped with PublicLayout */}
          <Route element={<PublicLayout />}>
            <Route path="/" element={<LandingPage />} />
            <Route path="/features" element={<FeaturesPage />} />
            <Route path="/how-it-works" element={<HowItWorksPage />} />
            <Route path="/voice-agent" element={<VoiceAgentPage />} />
            <Route path="/career-intelligence" element={<CareerIntelligencePage />} />
            <Route path="/architecture" element={<ArchitecturePage />} />
            <Route path="/about" element={<AboutPage />} />
            <Route path="/docs" element={<DocsPage />} />
            <Route path="/login" element={<AuthPage />} />
            <Route path="/signup" element={<AuthPage />} />
            <Route path="/demo" element={<LandingPage />} />
          </Route>

          {/* Two completely separate application pages: /app/career and /app/computer */}
          <Route path="/app/career" element={<DashboardApp />} />
          <Route path="/app/computer" element={<ComputerDashboardApp />} />

          {/* Backward-compatible redirects */}
          <Route path="/app" element={<Navigate to="/app/career" replace />} />
          <Route path="/dashboard" element={<Navigate to="/app/career" replace />} />
          <Route path="/computer" element={<Navigate to="/app/computer" replace />} />

          {/* Fallback to Home */}
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Suspense>
    </BrowserRouter>
  )
}
