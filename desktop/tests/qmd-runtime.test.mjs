import { chmod, mkdtemp, mkdir, readFile, stat, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { expect, test } from 'vitest'

import { QmdRuntime, classifyQmdDaemonLine } from '../src/main/qmd-runtime'

async function createQmdResourceRoot() {
  const root = await mkdtemp(join(tmpdir(), 's2s-qmd-resource-'))
  const packageRoot = join(root, 'node_modules', '@tobilu', 'qmd')
  await mkdir(join(packageRoot, 'bin'), { recursive: true })
  await writeFile(join(packageRoot, 'package.json'), JSON.stringify({ bin: { qmd: 'bin/qmd' } }))
  await writeFile(join(packageRoot, 'bin', 'qmd'), '#!/usr/bin/env node\n')
  return root
}

/**
 * Silence every diagnostic seam by default: the daemon sweep would otherwise
 * run a real `ps`, and a test that hands the runtime a live pid would signal a
 * real process. Tests that assert on reaping inject their own spies.
 */
function createRuntime(options) {
  return new QmdRuntime({
    log: () => {},
    listProcesses: async () => [],
    killProcessGroup: () => true,
    killProcess: () => {},
    ...options,
  })
}

function fakeChild({ exited = false } = {}) {
  const listeners = []
  const stdoutListeners = []
  const child = {
    exitCode: exited ? 1 : null,
    signalCode: null,
    killSignals: [],
    stdout: { on: (event, listener) => { if (event === 'data') stdoutListeners.push(listener); return child.stdout } },
    stderr: { on: () => child.stderr },
    emitStdout(text) {
      for (const listener of stdoutListeners) listener(Buffer.from(text, 'utf8'))
    },
    once(event, listener) {
      if (event === 'exit') listeners.push(listener)
      return child
    },
    kill(signal) {
      child.killSignals.push(signal)
      child.exitCode = 0
      for (const listener of listeners) listener(0, signal ?? null)
      return true
    },
    emitExit(code = 1, signal = 'SIGTERM') {
      child.exitCode = code
      for (const listener of listeners) listener(code, signal)
    },
  }
  return child
}

function fakeErrorChild() {
  const exitListeners = []
  let errorListener
  const child = {
    exitCode: null,
    signalCode: null,
    once(event, listener) {
      if (event === 'exit') exitListeners.push(listener)
      if (event === 'error') errorListener = listener
      return child
    },
    kill(signal) {
      child.killSignals.push(signal)
      child.exitCode = 0
      for (const listener of exitListeners) listener(0, signal ?? null)
      return true
    },
    killSignals: [],
    emitError(error) {
      errorListener?.(error)
    },
  }
  return child
}

test('starts packaged qmd with Electron Node and app-private environment', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const qmdRoot = join(dataRoot, 'qmd')
  await mkdir(qmdRoot)
  await chmod(qmdRoot, 0o755)
  const configDir = join(qmdRoot, 'config', 'qmd')
  await mkdir(configDir, { recursive: true, mode: 0o755 })
  const configPath = join(configDir, 'index.yml')
  await writeFile(configPath, 'models: {}\n', { mode: 0o644 })
  const child = fakeChild()
  let spawnRequest
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8321,
    spawnProcess: (command, args, options) => {
      spawnRequest = { command, args, options }
      return child
    },
    fetch: async () => ({
      ok: true,
      status: 200,
      headers: new Headers(),
      text: async () => 'event: message\ndata: {"result":{"protocolVersion":"2025-06-18","serverInfo":{"name":"qmd","version":"2.8.3"}}}\n\n',
    }),
  })

  const endpoint = await runtime.start()

  expect(endpoint).toEqual({ baseUrl: 'http://[::1]:8321/mcp', port: 8321 })
  expect(spawnRequest.command).toBe(process.execPath)
  expect(spawnRequest.args).toEqual([
    join(resourceRoot, 'node_modules', '@tobilu', 'qmd', 'bin', 'qmd'),
    'mcp',
    '--http',
    '--host',
    '::1',
    '--port',
    '8321',
  ])
  expect(spawnRequest.options.cwd).toBe(resourceRoot)
  expect(spawnRequest.options.env.ELECTRON_RUN_AS_NODE).toBe('1')
  expect(spawnRequest.options.env.HOME).toBe(join(dataRoot, 'qmd', 'home'))
  expect(spawnRequest.options.env.XDG_CONFIG_HOME).toBe(join(dataRoot, 'qmd', 'config'))
  expect(spawnRequest.options.env.QMD_CONFIG_DIR).toBe(join(dataRoot, 'qmd', 'config', 'qmd'))
  expect(spawnRequest.options.env.XDG_CACHE_HOME).toBe(join(dataRoot, 'qmd', 'cache'))
  expect(spawnRequest.options.env.INDEX_PATH).toBe(join(dataRoot, 'qmd', 'cache', 'qmd', 'index.sqlite'))
  for (const path of [
    qmdRoot,
    join(dataRoot, 'qmd', 'home'),
    join(dataRoot, 'qmd', 'config'),
    join(dataRoot, 'qmd', 'config', 'qmd'),
    join(dataRoot, 'qmd', 'cache'),
    join(dataRoot, 'qmd', 'cache', 'qmd'),
  ]) {
    expect((await stat(path)).mode & 0o777).toBe(0o700)
  }
  expect((await stat(join(dataRoot, 'qmd', 'cache', 'qmd', 'index.sqlite'))).mode & 0o777).toBe(0o600)
  expect((await stat(configPath)).mode & 0o777).toBe(0o600)
  await expect(runtime.health()).resolves.toBe(true)

  await runtime.stop()
  expect(child.killSignals).toEqual([undefined])
})

test('rejects a qmd process that exits before the initialize probe', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8322,
    spawnProcess: () => fakeChild({ exited: true }),
    fetch: async () => ({ ok: true, status: 200, headers: new Headers(), text: async () => '' }),
  })

  await expect(runtime.start()).rejects.toThrow('exited')
})

test('rejects immediately when the qmd process emits an error during startup', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  let child
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8325,
    spawnProcess: () => {
      child = fakeErrorChild()
      queueMicrotask(() => child.emitError(new Error('spawn failed')))
      return child
    },
    probe: async () => false,
    startupTimeoutMs: 100,
  })

  await expect(runtime.start()).rejects.toThrow('QMD process failed')
  expect(child.killSignals).toEqual([undefined])
})

test('does not accept an HTTP QMD resource or a non-successful probe', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const child = fakeChild()
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8323,
    spawnProcess: () => child,
    fetch: async () => ({ ok: false, status: 503, headers: new Headers(), text: async () => '' }),
    startupTimeoutMs: 20,
  })

  await expect(runtime.start()).rejects.toThrow('probe')
  expect(child.killSignals).toEqual([undefined])
})

test('reports an unexpected daemon exit and clears its endpoint', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const child = fakeChild()
  const exits = []
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8324,
    spawnProcess: () => child,
    fetch: async () => ({
      ok: true,
      status: 200,
      headers: new Headers(),
      text: async () => 'event: message\ndata: {"result":{"protocolVersion":"2025-06-18","serverInfo":{"name":"qmd","version":"2.8.3"}}}\n\n',
    }),
  })
  runtime.onExit((event) => exits.push(event))

  await runtime.start()
  child.emitExit()

  expect(exits).toEqual([{ unexpected: true, code: 1, signal: 'SIGTERM' }])
  expect(runtime.endpoint).toBeNull()
})

// ── daemon lifecycle: no leaks across restarts ──────────────────────────────

const HEALTHY_PROBE = async () => ({
  ok: true,
  status: 200,
  headers: new Headers(),
  text: async () => 'event: message\ndata: {"result":{"protocolVersion":"2025-06-18","serverInfo":{"name":"qmd","version":"2.8.3"}}}\n\n',
})

function fakeDaemonChild({ pid = 4242 } = {}) {
  const child = fakeChild()
  child.pid = pid
  return child
}

test('spawns the daemon in its own process group', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  let spawnRequest
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8330,
    spawnProcess: (command, args, options) => {
      spawnRequest = { command, args, options }
      return fakeDaemonChild()
    },
    fetch: HEALTHY_PROBE,
  })

  await runtime.start()

  // bin/qmd re-spawns the real server, so the wrapper must lead a group we can kill.
  expect(spawnRequest.options.detached).toBe(true)
})

test('records the running daemon and kills its whole group on stop', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const daemonStatePath = join(dataRoot, 'qmd', 'daemon.json')
  const child = fakeDaemonChild({ pid: 4243 })
  const groupKills = []
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    daemonStatePath,
    portProvider: async () => 8331,
    spawnProcess: () => child,
    fetch: HEALTHY_PROBE,
    killProcessGroup: (pid, signal) => {
      groupKills.push([pid, signal])
      return true
    },
  })

  await runtime.start()
  expect(JSON.parse(await readFile(daemonStatePath, 'utf8'))).toMatchObject({ pid: 4243, port: 8331, ownerPid: process.pid })

  await runtime.stop()

  // The wrapper alone is not enough: the group kill is what stops the server.
  expect(groupKills).toEqual([[4243, 'SIGTERM']])
  await expect(readFile(daemonStatePath, 'utf8')).rejects.toThrow()
})

test('reaps the daemon recorded by a previous run before spawning', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const daemonStatePath = join(dataRoot, 'qmd', 'daemon.json')
  await mkdir(join(dataRoot, 'qmd'), { recursive: true })
  // process.ppid is alive by definition; the kill is stubbed so nothing is signalled.
  await writeFile(daemonStatePath, JSON.stringify({ pid: process.ppid, port: 7000, startedAt: '2026-09-11T00:00:00.000Z', ownerPid: 1 }))
  const groupKills = []
  const lines = []
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    daemonStatePath,
    portProvider: async () => 8332,
    spawnProcess: () => fakeDaemonChild({ pid: 4244 }),
    fetch: HEALTHY_PROBE,
    log: (line) => lines.push(line),
    killProcessGroup: (pid, signal) => {
      groupKills.push([pid, signal])
      return true
    },
    readProcessCommand: async () => `${process.execPath} bin/qmd mcp --http --host ::1 --port 7000`,
  })

  await runtime.start()

  expect(groupKills).toEqual([[process.ppid, 'SIGTERM']])
  expect(lines.some((line) => line.includes('回收上次残留的 QMD daemon'))).toBe(true)
})

test('leaves a live process alone when the recorded pid was recycled', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const daemonStatePath = join(dataRoot, 'qmd', 'daemon.json')
  await mkdir(join(dataRoot, 'qmd'), { recursive: true })
  await writeFile(daemonStatePath, JSON.stringify({ pid: process.ppid, port: 7000, startedAt: '2026-09-11T00:00:00.000Z', ownerPid: 1 }))
  const groupKills = []
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    daemonStatePath,
    portProvider: async () => 8333,
    spawnProcess: () => fakeDaemonChild({ pid: 4245 }),
    fetch: HEALTHY_PROBE,
    killProcessGroup: (pid, signal) => {
      groupKills.push([pid, signal])
      return true
    },
    readProcessCommand: async () => '/usr/bin/some-other-daemon',
  })

  await runtime.start()

  expect(groupKills).toEqual([])
})

test('sweeps orphaned daemons from older runs but not another instance"s', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const entrypoint = join(resourceRoot, 'node_modules', '@tobilu', 'qmd', 'bin', 'qmd')
  const groupKills = []
  const directKills = []
  const lines = []
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8334,
    killProcess: (pid, signal) => { directKills.push([pid, signal]) },
    spawnProcess: () => fakeDaemonChild({ pid: 4246 }),
    fetch: HEALTHY_PROBE,
    log: (line) => lines.push(line),
    killProcessGroup: (pid, signal) => {
      groupKills.push([pid, signal])
      return true
    },
    listProcesses: async () => [
      // Wrapper shape, orphaned.
      { pid: 5001, ppid: 1, command: `${process.execPath} ${entrypoint} mcp --http --host ::1 --port 7001` },
      // Server shape: the leaked child runs dist/cli/qmd.js, not bin/qmd.
      { pid: 5004, ppid: 1, command: `${process.execPath} ${join(resourceRoot, 'node_modules', '@tobilu', 'qmd', 'dist', 'cli', 'qmd.js')} mcp --http --host ::1 --port 7004` },
      // Same command but another app instance still owns it.
      { pid: 5002, ppid: 77, command: `${process.execPath} ${entrypoint} mcp --http --host ::1 --port 7002` },
      { pid: 5003, ppid: 1, command: '/usr/bin/unrelated --port 7003' },
    ],
  })

  await runtime.start()

  expect(groupKills).toEqual([[5001, 'SIGTERM'], [5004, 'SIGTERM']])
  // The direct signal is what reaches a server whose wrapper group is gone.
  expect(directKills).toEqual([[5001, 'SIGTERM'], [5004, 'SIGTERM']])
  expect(lines.some((line) => line.includes('回收孤儿 QMD daemon（pid=5001）'))).toBe(true)
  expect(lines.some((line) => line.includes('回收孤儿 QMD daemon（pid=5004）'))).toBe(true)
})

test('logs a daemon exit with its code and signal', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const child = fakeDaemonChild({ pid: 4247 })
  const lines = []
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8335,
    spawnProcess: () => child,
    fetch: HEALTHY_PROBE,
    log: (line) => lines.push(line),
  })

  await runtime.start()
  child.emitExit()

  expect(lines.some((line) => line.includes('QMD daemon 退出'))).toBe(true)
})

// ── daemon log noise ────────────────────────────────────────────────────────

test('classifies daemon lines so the 5s watchdog probe stays out of the way', () => {
  // Our own health probe, every 5 seconds: not worth a line anywhere.
  expect(classifyQmdDaemonLine('12:22:58.643 POST /mcp initialize (5ms)')).toBe('ignore')
  // A slow probe is a signal, so it is shown.
  expect(classifyQmdDaemonLine('12:22:58.643 POST /mcp initialize (900ms)')).toBe('notable')
  // Real request chatter: file only.
  expect(classifyQmdDaemonLine('12:23:01.100 POST /embed 7 texts (151ms)')).toBe('request')
  expect(classifyQmdDaemonLine('12:23:02.100 GET /health (3ms)')).toBe('request')
  // Startup, shutdown and errors are always shown.
  expect(classifyQmdDaemonLine('QMD MCP server listening on http://::1:56750/mcp')).toBe('notable')
  expect(classifyQmdDaemonLine('Error: ENOENT: no such file or directory')).toBe('notable')
})

test('relays daemon chatter to the daemon sink and the rest to the log sink', async () => {
  const resourceRoot = await createQmdResourceRoot()
  const dataRoot = await mkdtemp(join(tmpdir(), 's2s-qmd-data-'))
  const child = fakeDaemonChild({ pid: 4248 })
  const lines = []
  const daemonLines = []
  let spawnOptions
  const runtime = createRuntime({
    resourceRoot,
    dataRoot,
    portProvider: async () => 8336,
    spawnProcess: (_command, _args, options) => {
      spawnOptions = options
      return child
    },
    fetch: HEALTHY_PROBE,
    log: (line) => lines.push(line),
    logDaemon: (line) => daemonLines.push(line),
  })

  await runtime.start()
  // The fake child exposes the listeners the runtime attached.
  child.emitStdout(
    '12:22:58.643 POST /mcp initialize (5ms)\n' +
      '12:23:01.100 POST /embed 7 texts (151ms)\n' +
      'QMD MCP server listening on http://::1:8336/mcp\n',
  )

  expect(spawnOptions.detached).toBe(true)
  expect(daemonLines).toEqual(['[qmd] 12:23:01.100 POST /embed 7 texts (151ms)'])
  expect(lines).toContain('[qmd] QMD MCP server listening on http://::1:8336/mcp')
  expect(lines.some((line) => line.includes('initialize'))).toBe(false)
})
