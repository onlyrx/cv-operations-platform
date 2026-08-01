import assert from 'node:assert/strict'

import {
  clearModuleRecoveryAttempts,
  isModuleLoadFailure,
  moduleRecoveryKey,
  tryRecoverModuleLoad,
  type RecoveryStorage,
} from '../src/moduleLoadRecovery.ts'

class MemoryStorage implements RecoveryStorage {
  private readonly values = new Map<string, string>()

  get length() { return this.values.size }
  getItem(key: string) { return this.values.get(key) ?? null }
  setItem(key: string, value: string) { this.values.set(key, value) }
  removeItem(key: string) { this.values.delete(key) }
  key(index: number) { return [...this.values.keys()][index] ?? null }
}

const staleChunk = new TypeError('Failed to fetch dynamically imported module: http://127.0.0.1:4178/assets/TrainingCenter-old.js')
const storage = new MemoryStorage()
let now = 1_000
let reloads = 0
const runtime = { storage, now: () => now, reload: () => { reloads += 1 } }

assert.equal(isModuleLoadFailure(staleChunk), true)
assert.equal(isModuleLoadFailure(new Error('render failed')), false)
assert.match(moduleRecoveryKey('training', staleChunk), /^cvops:module-recovery:training:/)

assert.equal(tryRecoverModuleLoad('training', staleChunk, runtime), true)
assert.equal(reloads, 1)
assert.equal(storage.length, 1)

now += 10_000
assert.equal(tryRecoverModuleLoad('training', staleChunk, runtime), false)
assert.equal(reloads, 1)

now += 120_001
assert.equal(tryRecoverModuleLoad('training', staleChunk, runtime), true)
assert.equal(reloads, 2)

clearModuleRecoveryAttempts('training', storage)
assert.equal(storage.length, 0)
assert.equal(tryRecoverModuleLoad('training', new Error('ordinary render failure'), runtime), false)
assert.equal(reloads, 2)

console.log('Module recovery regression passed')
