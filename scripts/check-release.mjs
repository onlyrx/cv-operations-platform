import { readFileSync } from 'node:fs'
import { extname } from 'node:path'
import { spawnSync } from 'node:child_process'

const listing = spawnSync(
  'git',
  ['ls-files', '--cached', '--others', '--exclude-standard'],
  { encoding: 'utf8' },
)

if (listing.status !== 0) {
  process.stderr.write(listing.stderr || 'Unable to enumerate release files. Initialize Git first.\n')
  process.exit(1)
}

const files = listing.stdout.split(/\r?\n/).filter(Boolean)
const forbiddenPaths = [
  /(^|\/)server\/data\//,
  /(^|\/)runtime-data\//,
  /(^|\/)(node_modules|dist|artifacts|screenshots|\.tmp|\.venv[^/]*)\//,
  /(^|\/)\.env(?:\.|$)(?!example$)/,
  /\.(?:db|sqlite3?|log|pt|pth|onnx|engine|safetensors|ckpt|mp4|webm|avi|mov)$/i,
]
const requiredFiles = [
  '.env.example',
  '.gitignore',
  'AUTHORS.md',
  'CHANGELOG.md',
  'CODE_OF_CONDUCT.md',
  'CONTRIBUTING.md',
  'LICENSE',
  'NOTICE',
  'SECURITY.md',
  'THIRD_PARTY_NOTICES.md',
]
const textExtensions = new Set([
  '', '.css', '.html', '.js', '.json', '.md', '.mjs', '.py', '.ps1', '.sh',
  '.ts', '.tsx', '.txt', '.yaml', '.yml',
])
const forbiddenContent = [
  { label: 'local Windows user path', pattern: /C:[\\/]Users[\\/]Administrator/i },
  { label: 'local operator phone number', pattern: /13929747819/ },
  { label: 'retired bootstrap email', pattern: /lin\.jy@cvops\.cn/i },
  { label: 'retired bootstrap password', pattern: /Cvops@2026!/ },
  { label: 'retired short password', pattern: /["']password["']\s*:\s*["']1234567["']/i },
]

const failures = []
for (const required of requiredFiles) {
  if (!files.includes(required)) failures.push(`missing required release file: ${required}`)
}
for (const file of files) {
  if (forbiddenPaths.some((pattern) => pattern.test(file))) {
    failures.push(`forbidden release path: ${file}`)
    continue
  }
  if (file === 'scripts/check-release.mjs') continue
  if (!textExtensions.has(extname(file).toLowerCase())) continue
  let content
  try {
    content = readFileSync(file, 'utf8')
  } catch {
    continue
  }
  for (const rule of forbiddenContent) {
    if (rule.pattern.test(content)) failures.push(`${rule.label}: ${file}`)
  }
}

if (failures.length) {
  console.error('Release boundary check failed:')
  for (const failure of failures) console.error(`- ${failure}`)
  process.exit(1)
}

console.log(`Release boundary check passed for ${files.length} candidate files.`)
