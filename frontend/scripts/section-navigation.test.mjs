import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/sectionNavigation.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText
const module = { exports: {} }
new Function('module', 'exports', compiled)(module, module.exports)
const { appSectionFromHash, appSectionHash } = module.exports

test('supported sections round-trip through their URL hashes', () => {
  for (const section of ['workflow', 'inbox', 'signals']) {
    assert.equal(appSectionFromHash(appSectionHash(section)), section)
  }
})

test('unknown and empty hashes return to the default workflow view', () => {
  assert.equal(appSectionFromHash(''), 'workflow')
  assert.equal(appSectionFromHash('#unknown'), 'workflow')
})
