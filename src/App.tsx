import { lazy, Suspense, useEffect, useState, type ComponentType } from 'react'
import { Shell } from './components/Shell'
import { ErrorBoundary } from './components/ErrorBoundary'
import type { ModuleKey } from './types'
import { useAuth } from './auth/AuthContext'
import { LoginPage } from './auth/LoginPage'
import { clearModuleRecoveryAttempts, tryRecoverModuleLoad } from './moduleLoadRecovery'

function recoverableLazy<T extends ComponentType>(moduleKey: ModuleKey, importer: () => Promise<{default:T}>) {
  return lazy(async () => {
    try {
      const loaded = await importer()
      clearModuleRecoveryAttempts(moduleKey)
      return loaded
    } catch (reason) {
      if (tryRecoverModuleLoad(moduleKey, reason)) return new Promise<{default:T}>(() => undefined)
      throw reason instanceof Error ? reason : new Error(String(reason))
    }
  })
}

const Overview = recoverableLazy('overview', () => import('./pages/Overview'))
const VideoResources = recoverableLazy('video', () => import('./pages/VideoResources'))
const FrameCapture = recoverableLazy('capture', () => import('./pages/FrameCapture'))
const DataCenter = recoverableLazy('data', () => import('./pages/DataCenter'))
const ModelCenter = recoverableLazy('models', () => import('./pages/ModelCenter'))
const EventCenter = recoverableLazy('events', () => import('./pages/EventCenter'))
const TrainingCenter = recoverableLazy('training', () => import('./pages/TrainingCenter'))
const DeploymentCenter = recoverableLazy('deployment', () => import('./pages/DeploymentCenter'))
const EvaluationCenter = recoverableLazy('evaluation', () => import('./pages/EvaluationCenter'))
const ResourceCenter = recoverableLazy('resources', () => import('./pages/ResourceCenter'))
const SystemCenter = recoverableLazy('system', () => import('./pages/SystemCenter'))
const OperationsWallboard = recoverableLazy('wallboard', () => import('./pages/OperationsWallboard'))
const AlarmCenter = recoverableLazy('alarms', () => import('./pages/AlarmCenter'))
const TaskConfiguration = recoverableLazy('tasks', () => import('./pages/TaskConfiguration'))
const Workflow = recoverableLazy('workflow', () => import('./pages/Workflow'))

const routes: Record<ModuleKey, React.ReactNode> = {
  overview: <Overview />,
  wallboard: <OperationsWallboard />,
  video: <VideoResources />,
  capture: <FrameCapture />,
  data: <DataCenter />,
  models: <ModelCenter />,
  training: <TrainingCenter />,
  workflow: <Workflow />,
  tasks: <TaskConfiguration />,
  deployment: <DeploymentCenter />,
  alarms: <AlarmCenter />,
  events: <EventCenter />,
  evaluation: <EvaluationCenter />,
  resources: <ResourceCenter />,
  system: <SystemCenter />,
}

function readHash(): ModuleKey {
  const key = window.location.hash.replace('#/', '').split('?')[0] as ModuleKey
  return key in routes ? key : 'overview'
}

export default function App() {
  const { status } = useAuth()
  const [active, setActive] = useState<ModuleKey>(() => readHash())

  useEffect(() => {
    const onHashChange = () => setActive(readHash())
    window.addEventListener('hashchange', onHashChange)
    return () => window.removeEventListener('hashchange', onHashChange)
  }, [])

  const navigate = (key: ModuleKey) => {
    window.location.hash = `/${key}`
    setActive(key)
  }

  if (status === 'loading') return <div className="auth-loading"><div className="brand-mark"><span/><span/><span/></div><span>正在验证登录状态…</span></div>
  if (status === 'anonymous') return <LoginPage />
  if (active === 'wallboard') return <Suspense fallback={<div className="inline-state">正在加载运营大屏…</div>}><ErrorBoundary resetKey={active}>{routes[active]}</ErrorBoundary></Suspense>
  return <Shell active={active} onNavigate={navigate}><ErrorBoundary resetKey={active}><Suspense fallback={<div className="inline-state">正在加载页面…</div>}>{routes[active]}</Suspense></ErrorBoundary></Shell>
}
