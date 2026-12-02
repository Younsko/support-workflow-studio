import assert from 'node:assert/strict'
import test from 'node:test'
import { appSectionFromHash, appSectionHash } from '../src/sectionNavigation.ts'

test('supported sections round-trip through their URL hashes', () => {
  for (const section of ['workflow', 'inbox', 'signals']) {
    assert.equal(appSectionFromHash(appSectionHash(section)), section)
  }
})

test('unknown and empty hashes return to the default workflow view', () => {
  assert.equal(appSectionFromHash(''), 'workflow')
  assert.equal(appSectionFromHash('#unknown'), 'workflow')
})
