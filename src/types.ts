import type { LucideIcon } from 'lucide-react'

export type ModuleKey =
  | 'overview'
  | 'wallboard'
  | 'video'
  | 'capture'
  | 'data'
  | 'models'
  | 'training'
  | 'workflow'
  | 'tasks'
  | 'deployment'
  | 'alarms'
  | 'events'
  | 'evaluation'
  | 'resources'
  | 'system'

export interface NavItem {
  key: ModuleKey
  label: string
  icon: LucideIcon
  badge?: string
}

export type Tone = 'blue' | 'green' | 'amber' | 'red' | 'gray' | 'purple'
