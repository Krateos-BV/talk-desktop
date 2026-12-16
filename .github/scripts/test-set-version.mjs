// SPDX-FileCopyrightText: 2026 XeniaCloud
// SPDX-License-Identifier: MIT
//
// Self-test for set-version.mjs (XEN-479): only the version lines change, bytes
// elsewhere stay identical, and a bad version is refused.
import { execFileSync, spawnSync } from 'node:child_process'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import assert from 'node:assert/strict'

const script = join(dirname(fileURLToPath(import.meta.url)), 'set-version.mjs')
const dir = mkdtempSync(join(tmpdir(), 'setver-'))
const pkg = '{\n  "name": "x",\n  "version": "26.11.20.0",\n  "dependencies": {\n    "a": "26.11.20.0"\n  }\n}\n'
const lock = '{\n  "name": "x",\n  "version": "26.11.20.0",\n  "packages": {\n    "": {\n      "name": "x",\n      "version": "26.11.20.0"\n    },\n    "node_modules/a": {\n      "version": "26.11.20.0"\n    }\n  }\n}\n'
writeFileSync(join(dir, 'package.json'), pkg)
writeFileSync(join(dir, 'package-lock.json'), lock)

execFileSync('node', [script, '26.12.16.1', dir])
assert.equal(readFileSync(join(dir, 'package.json'), 'utf8'), pkg.replace('"version": "26.11.20.0"', '"version": "26.12.16.1"'))
assert.equal(
	readFileSync(join(dir, 'package-lock.json'), 'utf8'),
	lock.replace('"version": "26.11.20.0"', '"version": "26.12.16.1"').replace('"version": "26.11.20.0"', '"version": "26.12.16.1"'),
)
const bad = spawnSync('node', [script, '26.12.016', dir])
assert.equal(bad.status, 2)
console.log('ok   set-version')
