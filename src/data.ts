import {
  Activity,
  AlarmClockCheck,
  BellRing,
  Boxes,
  BrainCircuit,
  Camera,
  ChartNoAxesCombined,
  ClipboardCheck,
  Database,
  Frame,
  Gauge,
  GitBranch,
  Rocket,
  Settings2,
} from 'lucide-react'
import type { NavItem } from './types'

export const navItems: NavItem[] = [
  { key: 'overview', label: '运营总览', icon: Gauge },
  { key: 'video', label: '视频资源', icon: Camera },
  { key: 'capture', label: '截帧策略', icon: Frame },
  { key: 'data', label: '数据中心', icon: Database },
  { key: 'models', label: '模型中心', icon: BrainCircuit },
  { key: 'training', label: '训练中心', icon: Activity },
  { key: 'workflow', label: '工作流', icon: GitBranch },
  { key: 'tasks', label: '任务配置', icon: AlarmClockCheck },
  { key: 'deployment', label: '部署中心', icon: Rocket },
  { key: 'alarms', label: '告警中心', icon: BellRing },
  { key: 'events', label: '事件研判', icon: ClipboardCheck },
  { key: 'evaluation', label: '评测中心', icon: ChartNoAxesCombined },
  { key: 'resources', label: '资源中心', icon: Boxes },
  { key: 'system', label: '系统管理', icon: Settings2 },
]
