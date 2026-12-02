import { spawnSync } from 'node:child_process'
import { readdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const [major, minor] = process.versions.node.split('.').map(Number)
if (major < 22 || (major === 22 && minor < 6)) {
  process.stderr.write('Frontend unit tests require Node.js 22.6 or newer.\n')
  process.exit(1)
}

const testDirectory = fileURLToPath(new URL('.', import.meta.url))
const testFiles = readdirSync(testDirectory)
  .filter((name) => name.endsWith('.test.mjs'))
  .sort()
  .map((name) => fileURLToPath(new URL(name, import.meta.url)))

const needsExperimentalFlag = major === 22 && minor < 18
const result = spawnSync(
  process.execPath,
  [...(needsExperimentalFlag ? ['--experimental-strip-types'] : []), '--test', ...testFiles],
  { stdio: 'inherit' },
)

if (result.error) {
  process.stderr.write(`${result.error.message}\n`)
  process.exit(1)
}
process.exit(result.status ?? 1)
