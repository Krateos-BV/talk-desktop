// SPDX-FileCopyrightText: 2026 XeniaCloud
// SPDX-License-Identifier: MIT
//
// Sets the Xenia CalVer release version in package.json and package-lock.json
// (XEN-479). `npm version` cannot be used: the CalVer version has four parts
// (26.11.20.0), which is not semver, and npm rewrites it ("26.12.1-6.0").
//
// Edits the text, not the parsed JSON, so nothing but the version lines changes
// (key order, indentation and the trailing newline stay as npm wrote them). The three
// places are the root "version" of each file and packages[""].version of the lockfile.
//
//   node set-version.mjs <new-version> [dir]
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const [next, dir = '.'] = process.argv.slice(2)
if (!/^2[6-9]\.([1-9]|1[0-2])\.([1-9]|[12][0-9]|3[01])(\.[0-9]+)?$/.test(next ?? '')) {
	console.error(`error: '${next}' is not a CalVer version YY.M.D[.N]`)
	process.exit(2)
}

function bump(file, occurrences) {
	const path = join(dir, file)
	const text = readFileSync(path, 'utf8')
	const current = JSON.parse(text).version
	let n = 0
	const out = text.replace(/^(\s*"version": ")([^"]+)(",?)$/gm, (line, pre, ver, post) => {
		if (ver !== current || n >= occurrences) {
			return line
		}
		n++
		return pre + next + post
	})
	if (n !== occurrences) {
		console.error(`error: ${file}: expected to change ${occurrences} version line(s), changed ${n}`)
		process.exit(1)
	}
	writeFileSync(path, out)
	return JSON.parse(out)
}

const pkg = bump('package.json', 1)
const lock = bump('package-lock.json', 2)
if (pkg.version !== next || lock.version !== next || lock.packages[''].version !== next) {
	console.error('error: version mismatch after the edit')
	process.exit(1)
}
console.log(`set version ${next}`)
