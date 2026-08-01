const MODULE_RECOVERY_PREFIX = 'cvops:module-recovery:'
const MODULE_RECOVERY_COOLDOWN_MS = 120_000

export interface RecoveryStorage {
  readonly length: number
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
  key(index: number): string | null
}

export interface ModuleRecoveryRuntime {
  storage: RecoveryStorage
  now: () => number
  reload: () => void
}

const errorMessage = (reason: unknown) => reason instanceof Error ? `${reason.name}: ${reason.message}` : String(reason ?? '')

export function isModuleLoadFailure(reason: unknown): boolean {
  const message = errorMessage(reason).toLowerCase()
  return [
    'failed to fetch dynamically imported module',
    'error loading dynamically imported module',
    'importing a module script failed',
    'loading chunk',
    'chunkloaderror',
    'css_chunk_load_failed',
  ].some((signal) => message.includes(signal))
}

export function moduleRecoveryKey(moduleKey: string, reason: unknown): string {
  const message = errorMessage(reason)
  const failedAsset = message.match(/(?:https?:\/\/[^\s)]+|\/assets\/[^\s)]+)/i)?.[0] ?? message.slice(0, 240)
  return `${MODULE_RECOVERY_PREFIX}${moduleKey}:${encodeURIComponent(failedAsset).slice(0, 320)}`
}

const browserRuntime = (): ModuleRecoveryRuntime => ({
  storage: window.sessionStorage,
  now: () => Date.now(),
  reload: () => window.location.reload(),
})

export function tryRecoverModuleLoad(moduleKey: string, reason: unknown, runtime?: ModuleRecoveryRuntime): boolean {
  if (!isModuleLoadFailure(reason)) return false
  try {
    const active = runtime ?? browserRuntime()
    const key = moduleRecoveryKey(moduleKey, reason)
    const current = active.now()
    const previousValue = active.storage.getItem(key)
    const previous = previousValue === null ? null : Number(previousValue)
    if (previous !== null && Number.isFinite(previous) && current >= previous && current - previous < MODULE_RECOVERY_COOLDOWN_MS) return false
    active.storage.setItem(key, String(current))
    active.reload()
    return true
  } catch {
    return false
  }
}

export function clearModuleRecoveryAttempts(moduleKey: string, storage?: RecoveryStorage): void {
  try {
    const active = storage ?? window.sessionStorage
    const prefix = `${MODULE_RECOVERY_PREFIX}${moduleKey}:`
    const keys: string[] = []
    for (let index = 0; index < active.length; index += 1) {
      const key = active.key(index)
      if (key?.startsWith(prefix)) keys.push(key)
    }
    keys.forEach((key) => active.removeItem(key))
  } catch {
    // Storage can be unavailable in hardened browser sessions; successful module loading still proceeds.
  }
}
