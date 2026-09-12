#!/usr/bin/env node
/**
 * Apply the QMD bundle patches to the development tree in place.
 *
 * Development runs the daemon straight out of `desktop/node_modules`
 * (`qmdResourceRoot` is the desktop directory when not packaged), while packaged
 * builds get their own patched copy from `prepare-qmd-resources.mjs`. That makes
 * `npm install` a silent regression: the freshly installed bundle has no
 * `POST /embed` route, so the memory backend degrades with a 404 from the embed
 * endpoint and nothing in the logs says why. `npm run dev` therefore applies the
 * patches first — the helper is idempotent, so this is a no-op once patched.
 *
 * Usage: `node scripts/apply-qmd-patches.mjs [targetRoot]` (default: desktop/).
 */
import { existsSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { applyQmdEmbedRoutePatch } from './prepare-qmd-resources.mjs'

const scriptRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const target = resolve(process.argv[2] ?? process.env.QMD_PATCH_TARGET ?? scriptRoot)
const serverFile = resolve(target, 'node_modules/@tobilu/qmd/dist/mcp/server.js')

if (!existsSync(serverFile)) {
  // Not installed yet (fresh clone, or someone running only the renderer): dev
  // can still start, it just has no knowledge runtime.
  console.warn(`[qmd-patch] QMD bundle not found at ${serverFile}; skipping patches`)
  process.exit(0)
}

const state = await applyQmdEmbedRoutePatch(target)
console.log(`[qmd-patch] ${state === 'applied' ? 'applied' : 'already applied'}: qmd-embed-route.patch`)
