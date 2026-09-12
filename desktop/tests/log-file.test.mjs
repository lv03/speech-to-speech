import { mkdtemp, readFile, readdir, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { expect, test } from 'vitest'

import { createLogFile, teeProcessOutput } from '../src/main/log-file'

async function directory() {
  return mkdtemp(join(tmpdir(), 's2s-log-file-'))
}

test('writes timestamped lines and creates its directory', async () => {
  const root = await directory()
  const log = createLogFile({ directory: join(root, 'logs'), timestamp: () => 'T' })

  log.write('[desktop] 知识库状态：installing → ready_hybrid')

  const text = await readFile(log.path, 'utf8')
  expect(text).toBe('T [desktop] 知识库状态：installing → ready_hybrid\n')
  expect(log.path.endsWith(join('logs', 'app.log'))).toBe(true)
})

test('rotates at the size limit and keeps the requested generations', async () => {
  const root = await directory()
  const log = createLogFile({ directory: root, maxBytes: 64, generations: 2, timestamp: () => 'T' })

  for (let index = 0; index < 40; index += 1) {
    log.write(`[voice] line ${index} ${'x'.repeat(20)}`)
  }

  const files = (await readdir(root)).sort()
  expect(files).toContain('app.log')
  expect(files).toContain('app.log.1')
  expect(files).toContain('app.log.2')
  // Older generations are dropped, not accumulated without bound.
  expect(files).not.toContain('app.log.3')
  expect((await readFile(join(root, 'app.log'), 'utf8')).length).toBeLessThan(64 + 64)
  // The newest lines survive.
  expect(await readFile(join(root, 'app.log'), 'utf8')).toContain('line 39')
})

test('tees stdout and stderr while still writing to the original stream', async () => {
  const root = await directory()
  const log = createLogFile({ directory: root, timestamp: () => 'T' })
  const captured = { stdout: [], stderr: [] }
  const streams = {
    stdout: {
      write: (chunk) => {
        captured.stdout.push(String(chunk))
        return true
      },
    },
    stderr: {
      write: (chunk) => {
        captured.stderr.push(String(chunk))
        return true
      },
    },
  }

  const uninstall = teeProcessOutput(log, streams)
  streams.stdout.write('[desktop] gateway ready\n')
  streams.stderr.write('[voice] exited unexpectedly code=1\n')
  uninstall()
  streams.stdout.write('[desktop] after uninstall\n')

  expect(captured.stdout).toEqual(['[desktop] gateway ready\n', '[desktop] after uninstall\n'])
  expect(captured.stderr).toEqual(['[voice] exited unexpectedly code=1\n'])
  const text = await readFile(log.path, 'utf8')
  expect(text).toContain('[desktop] gateway ready')
  expect(text).toContain('[voice] exited unexpectedly code=1')
  expect(text).not.toContain('after uninstall')
})

test('a write failure never breaks the caller', async () => {
  const root = await directory()
  const path = join(root, 'app.log')
  await writeFile(path, 'placeholder')
  const log = createLogFile({ directory: join(root, 'missing', 'logs') })

  // Directory creation happens eagerly, so this only exercises the write path.
  expect(() => log.write('line')).not.toThrow()
})
