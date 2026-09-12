import { spawnSync } from 'node:child_process'
import { cp, mkdtemp, readFile, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from 'vitest'

const { applyQmdEmbedRoutePatch } = await import('../scripts/prepare-qmd-resources.mjs')

const HERE = dirname(fileURLToPath(import.meta.url))
const PATCHES = resolve(HERE, '..', 'patches')
const REAL_SERVER = resolve(HERE, '..', 'node_modules/@tobilu/qmd/dist/mcp/server.js')

async function fixture() {
  const root = await mkdtemp(join(tmpdir(), 's2s-qmd-patch-'))
  const target = join(root, 'node_modules/@tobilu/qmd/dist/mcp')
  await cp(dirname(REAL_SERVER), target, { recursive: true })
  // The developer's bundle is patched in place by `npm run dev`, so normalise
  // the fixture back to a pristine QMD file before testing the patch itself.
  const serverFile = join(target, 'server.js')
  if ((await readFile(serverFile, 'utf8')).includes('pathname === "/embed"')) {
    const patch = await readFile(join(PATCHES, 'qmd-embed-route.patch'))
    const reverted = spawnSync('patch', ['-R', '-p1', '--batch', '-d', root], { input: patch })
    if (reverted.status !== 0) {
      throw new Error(`could not revert the fixture: ${(reverted.stderr ?? '').toString().trim()}`)
    }
  }
  return root
}

test('applies the embed route patch once and is idempotent', async () => {
  const destination = await fixture()
  const serverFile = join(destination, 'node_modules/@tobilu/qmd/dist/mcp/server.js')

  expect(await applyQmdEmbedRoutePatch(destination, { patchesDirectory: PATCHES })).toBe('applied')
  const patched = await readFile(serverFile, 'utf8')
  expect(patched).toContain('pathname === "/embed"')
  // The route must embed through the store's configured LlamaCpp: the
  // process-wide default resolves an unconfigured (HuggingFace) model, which
  // silently downloads a second model and stalls every memory read.
  expect(patched).toContain('store?.internal?.llm ?? getDefaultLlamaCpp()')
  expect(patched).toContain('llama.embedModelUri ?? resolveEmbedModel(loadConfig()?.models)')

  expect(await applyQmdEmbedRoutePatch(destination, { patchesDirectory: PATCHES })).toBe('already')
  expect(await readFile(serverFile, 'utf8')).toBe(patched)
})

test('fails loudly when the target layout does not match the patch', async () => {
  const destination = await fixture()
  const serverFile = join(destination, 'node_modules/@tobilu/qmd/dist/mcp/server.js')
  await writeFile(serverFile, 'export const nothing = true\n')

  await expect(applyQmdEmbedRoutePatch(destination, { patchesDirectory: PATCHES })).rejects.toThrow(/embed route|Failed to apply/)
})

test('the dev patch script skips a tree without the QMD bundle', async () => {
  const empty = await mkdtemp(join(tmpdir(), 's2s-qmd-nobundle-'))
  const result = spawnSync(process.execPath, [resolve(HERE, '..', 'scripts', 'apply-qmd-patches.mjs'), empty], {
    encoding: 'utf8',
  })

  expect(result.status).toBe(0)
  expect(result.stderr).toContain('QMD bundle not found')
})
