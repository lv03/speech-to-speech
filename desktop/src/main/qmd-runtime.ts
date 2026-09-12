import { execFile, spawn, type ChildProcess } from 'node:child_process'
import { createServer } from 'node:net'
import { chmod, mkdir, open, readFile, rm, stat, writeFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'

export interface QmdEndpoint {
  baseUrl: string
  port: number
}

export interface QmdExitEvent {
  unexpected: boolean
  code: number | null
  signal: NodeJS.Signals | null
}

export interface QmdChildProcess {
  exitCode: number | null
  signalCode: NodeJS.Signals | null
  pid?: number
  stdout?: { on(event: string, listener: (chunk: Buffer) => void): unknown } | null
  stderr?: { on(event: string, listener: (chunk: Buffer) => void): unknown } | null
  once(event: 'exit', listener: (code: number | null, signal: NodeJS.Signals | null) => void): unknown
  once(event: 'error', listener: (error: Error) => void): unknown
  kill(signal?: NodeJS.Signals): boolean
}

export interface QmdSpawnOptions {
  cwd: string
  env: NodeJS.ProcessEnv
  stdio: ['ignore', 'pipe', 'pipe']
  /**
   * Own process group. ``bin/qmd`` re-spawns the actual MCP server as its child,
   * so killing the wrapper alone orphaned a live daemon on every restart.
   */
  detached?: boolean
}

export type QmdProcessSpawner = (
  command: string,
  args: string[],
  options: QmdSpawnOptions,
) => QmdChildProcess

export interface QmdProcessInfo {
  pid: number
  ppid: number
  command: string
}

export interface QmdDaemonRecord {
  pid: number
  port: number
  startedAt: string
  ownerPid: number
}

export interface QmdRuntimeOptions {
  resourceRoot: string
  dataRoot: string
  portProvider?: () => Promise<number>
  spawnProcess?: QmdProcessSpawner
  fetch?: typeof fetch
  probe?: (baseUrl: string, fetchImpl: typeof fetch) => Promise<boolean>
  startupTimeoutMs?: number
  /** Diagnostics sink; defaults to silence so tests stay quiet. */
  log?: (message: string) => void
  /** Sink for the daemon's per-request lines; defaults to ``log``. */
  logDaemon?: (message: string) => void
  killProcessGroup?: (pid: number, signal: NodeJS.Signals) => boolean
  killProcess?: (pid: number, signal: NodeJS.Signals) => void
  readProcessCommand?: (pid: number) => Promise<string | null>
  listProcesses?: () => Promise<QmdProcessInfo[]>
  daemonStatePath?: string
}

export type QmdExitListener = (event: QmdExitEvent) => void

const MCP_PROTOCOL_VERSION = '2025-06-18'
const TERMINATE_GRACE_MS = 3000

//: The desktop probes the daemon every 5s (`RuntimeManager.checkQmdHealth`), and
//: the daemon logs one line per request. A healthy probe answers in ~5ms, so
//: relaying it buries everything else; a *slow* probe is worth seeing.
const SLOW_PROBE_MS = 250
const DAEMON_PROBE_LINE = /^\d{2}:\d{2}:\d{2}\.\d{3} POST \/mcp initialize \((\d+)ms\)$/
const DAEMON_REQUEST_LINE = /^\d{2}:\d{2}:\d{2}\.\d{3} (?:GET|POST) \//

export type QmdDaemonLineKind = 'ignore' | 'request' | 'notable'

/**
 * How a relayed daemon line should be treated.
 *
 * - ``ignore``: a fast health probe (our own watchdog traffic).
 * - ``request``: per-request chatter; useful in the log file, noise on screen.
 * - ``notable``: startup, shutdown, errors and slow probes — show them.
 */
export function classifyQmdDaemonLine(line: string): QmdDaemonLineKind {
  const probe = DAEMON_PROBE_LINE.exec(line)
  if (probe) return Number(probe[1]) < SLOW_PROBE_MS ? 'ignore' : 'notable'
  return DAEMON_REQUEST_LINE.test(line) ? 'request' : 'notable'
}

function spawnProcess(command: string, args: string[], options: Parameters<QmdProcessSpawner>[2]): ChildProcess {
  return spawn(command, args, options)
}

/** Signal a whole process group (negative pid), reporting whether it was delivered. */
function defaultKillProcessGroup(pid: number, signal: NodeJS.Signals): boolean {
  try {
    process.kill(-pid, signal)
    return true
  } catch {
    return false
  }
}

async function defaultReadProcessCommand(pid: number): Promise<string | null> {
  return new Promise((resolvePromise) => {
    execFile('ps', ['-p', String(pid), '-o', 'command='], { timeout: 2000 }, (error, stdout) => {
      resolvePromise(error ? null : stdout.trim() || null)
    })
  })
}

async function defaultListProcesses(): Promise<QmdProcessInfo[]> {
  return new Promise((resolvePromise) => {
    execFile('ps', ['-eo', 'pid=,ppid=,command='], { timeout: 5000, maxBuffer: 4 * 1024 * 1024 }, (error, stdout) => {
      if (error) {
        resolvePromise([])
        return
      }
      const processes: QmdProcessInfo[] = []
      for (const line of stdout.split('\n')) {
        const match = /^\s*(\d+)\s+(\d+)\s+(.*)$/.exec(line)
        if (!match) continue
        processes.push({ pid: Number(match[1]), ppid: Number(match[2]), command: match[3] })
      }
      resolvePromise(processes)
    })
  })
}

function isProcessAlive(pid: number): boolean {
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    // EPERM means it exists but belongs to someone else.
    return typeof error === 'object' && error !== null && 'code' in error && error.code === 'EPERM'
  }
}

async function findFreePort(): Promise<number> {
  const server = createServer()
  await new Promise<void>((resolvePromise, rejectPromise) => {
    server.once('error', rejectPromise)
    server.listen(0, '::1', () => resolvePromise())
  })
  const address = server.address()
  const port = typeof address === 'object' && address !== null ? address.port : 0
  await new Promise<void>((resolvePromise) => server.close(() => resolvePromise()))
  if (!port) throw new Error('Unable to allocate a loopback port for QMD')
  return port
}

async function defaultProbe(baseUrl: string, fetchImpl: typeof fetch): Promise<boolean> {
  try {
    const response = await fetchImpl(baseUrl, {
      method: 'POST',
      headers: {
        Accept: 'application/json, text/event-stream',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 'speech-to-speech-health',
        method: 'initialize',
        params: {
          protocolVersion: MCP_PROTOCOL_VERSION,
          capabilities: {},
          clientInfo: { name: 'speech-to-speech', version: '0.1.0' },
        },
      }),
      signal: AbortSignal.timeout(2000),
    })
    if (!response.ok) return false
    const body = typeof response.text === 'function' ? await response.text() : ''
    const dataLine = body
      .split(/\r?\n/)
      .find((line) => line.startsWith('data:'))
      ?.slice('data:'.length)
      .trim()
    const payload = JSON.parse(dataLine || body) as {
      result?: { protocolVersion?: unknown; serverInfo?: { name?: unknown; version?: unknown } }
      error?: unknown
    }
    return (
      typeof payload.result?.protocolVersion === 'string' &&
      payload.result.serverInfo?.name === 'qmd' &&
      typeof payload.result.serverInfo.version === 'string' &&
      !payload.error
    )
  } catch {
    return false
  }
}

function qmdPackageDir(resourceRoot: string): string {
  return join(resourceRoot, 'node_modules', '@tobilu', 'qmd')
}

function qmdEntrypoint(resourceRoot: string): string {
  return join(qmdPackageDir(resourceRoot), 'bin', 'qmd')
}

export class QmdRuntime {
  private readonly resourceRoot: string
  private readonly dataRoot: string
  private readonly portProvider: () => Promise<number>
  private readonly spawnProcess: QmdProcessSpawner
  private readonly fetchImpl: typeof fetch
  private readonly probe: (baseUrl: string, fetchImpl: typeof fetch) => Promise<boolean>
  private readonly startupTimeoutMs: number
  private readonly log: (message: string) => void
  private readonly logDaemon: (message: string) => void
  private readonly killProcessGroup: (pid: number, signal: NodeJS.Signals) => boolean
  private readonly killProcess: (pid: number, signal: NodeJS.Signals) => void
  private readonly readProcessCommand: (pid: number) => Promise<string | null>
  private readonly listProcesses: () => Promise<QmdProcessInfo[]>
  private readonly daemonStatePath: string
  private child: QmdChildProcess | null = null
  private endpointValue: QmdEndpoint | null = null
  private readonly exitListeners = new Set<QmdExitListener>()

  constructor(options: QmdRuntimeOptions) {
    this.resourceRoot = options.resourceRoot
    this.dataRoot = options.dataRoot
    this.portProvider = options.portProvider ?? findFreePort
    this.spawnProcess = options.spawnProcess ?? spawnProcess
    this.fetchImpl = options.fetch ?? globalThis.fetch
    this.probe = options.probe ?? defaultProbe
    this.startupTimeoutMs = options.startupTimeoutMs ?? 10_000
    this.log = options.log ?? (() => undefined)
    this.logDaemon = options.logDaemon ?? this.log
    this.killProcessGroup = options.killProcessGroup ?? defaultKillProcessGroup
    this.killProcess = options.killProcess ?? ((pid, signal) => { process.kill(pid, signal) })
    this.readProcessCommand = options.readProcessCommand ?? defaultReadProcessCommand
    this.listProcesses = options.listProcesses ?? defaultListProcesses
    this.daemonStatePath = options.daemonStatePath ?? join(this.dataRoot, 'qmd', 'daemon.json')
  }

  get endpoint(): QmdEndpoint | null {
    return this.endpointValue
  }

  onExit(listener: QmdExitListener): () => void {
    this.exitListeners.add(listener)
    return () => this.exitListeners.delete(listener)
  }

  private async environment(): Promise<NodeJS.ProcessEnv> {
    const qmdRoot = join(this.dataRoot, 'qmd')
    const home = join(qmdRoot, 'home')
    const config = join(qmdRoot, 'config')
    const cache = join(qmdRoot, 'cache')
    const configDir = join(config, 'qmd')
    const indexPath = join(cache, 'qmd', 'index.sqlite')
    const privateDirectories = [qmdRoot, home, config, configDir, cache, dirname(indexPath)]
    await Promise.all(privateDirectories.map(async (directory) => {
      await mkdir(directory, { recursive: true, mode: 0o700 })
      await chmod(directory, 0o700)
    }))
    const index = await open(indexPath, 'a', 0o600)
    try {
      await chmod(indexPath, 0o600)
    } finally {
      await index.close()
    }
    const configPath = join(configDir, 'index.yml')
    try {
      await stat(configPath)
      await chmod(configPath, 0o600)
    } catch (error) {
      const code = typeof error === 'object' && error !== null && 'code' in error ? error.code : undefined
      if (code !== 'ENOENT') throw error
    }
    return {
      ...process.env,
      ELECTRON_RUN_AS_NODE: '1',
      HOME: home,
      XDG_CONFIG_HOME: config,
      QMD_CONFIG_DIR: configDir,
      XDG_CACHE_HOME: cache,
      INDEX_PATH: indexPath,
      QMD_INDEX_PATH: indexPath,
    }
  }

  async start(): Promise<QmdEndpoint> {
    if (this.child && this.endpointValue) return this.endpointValue

    await this.reapPreviousDaemon()
    const port = await this.portProvider()
    const entrypoint = qmdEntrypoint(this.resourceRoot)
    const child = this.spawnProcess(
      process.execPath,
      [entrypoint, 'mcp', '--http', '--host', '::1', '--port', String(port)],
      { cwd: this.resourceRoot, env: await this.environment(), stdio: ['ignore', 'pipe', 'pipe'], detached: true },
    )
    this.child = child
    // The daemon explains its own failures (missing model, bad config, crashed
    // embed route): relay it instead of discarding it.
    const relay = (chunk: Buffer): void => {
      for (const line of chunk.toString('utf8').split('\n')) {
        const trimmed = line.trim()
        if (!trimmed) continue
        const kind = classifyQmdDaemonLine(trimmed)
        if (kind === 'ignore') continue
        const sink = kind === 'request' ? this.logDaemon : this.log
        sink(`[qmd] ${trimmed}`)
      }
    }
    child.stdout?.on('data', relay)
    child.stderr?.on('data', relay)
    child.once('exit', (code, signal) => {
      if (this.child === child) {
        this.child = null
        this.endpointValue = null
        this.log(`QMD daemon 退出（code=${code ?? 'null'} signal=${signal ?? 'null'}）`)
        for (const listener of this.exitListeners) {
          listener({ unexpected: true, code, signal })
        }
      }
    })

    try {
      if (child.exitCode !== null) throw new Error(`QMD process exited before probe (code=${child.exitCode})`)
      const endpoint = { baseUrl: `http://[::1]:${port}/mcp`, port }
      const startupEvent = new Promise<
        | { kind: 'error'; error: Error }
        | { kind: 'exit'; code: number | null; signal: NodeJS.Signals | null }
      >((resolveEvent) => {
        child.once('error', (error) => resolveEvent({ kind: 'error', error }))
        child.once('exit', (code, signal) => resolveEvent({ kind: 'exit', code, signal }))
      })
      const deadline = Date.now() + this.startupTimeoutMs
      while (Date.now() < deadline) {
        if (child.exitCode !== null) throw new Error(`QMD process exited before probe (code=${child.exitCode})`)
        const result = await Promise.race([
          this.probe(endpoint.baseUrl, this.fetchImpl).then((healthy) => ({ kind: 'probe' as const, healthy })),
          startupEvent,
        ])
        if (result.kind === 'error') throw new Error('QMD process failed')
        if (result.kind === 'exit') throw new Error(`QMD process exited before probe (code=${result.code})`)
        if (result.healthy) {
          this.endpointValue = endpoint
          await this.writeDaemonRecord(endpoint)
          this.log(`QMD daemon 就绪 port=${port} pid=${child.pid ?? 'unknown'}`)
          return endpoint
        }
        await new Promise((resolvePromise) => setTimeout(resolvePromise, 100))
      }
      throw new Error('QMD initialize probe timed out')
    } catch (error) {
      await this.stop()
      throw error
    }
  }

  async health(): Promise<boolean> {
    if (!this.child || !this.endpointValue || this.child.exitCode !== null) return false
    return this.probe(this.endpointValue.baseUrl, this.fetchImpl)
  }

  async stop(): Promise<void> {
    const child = this.child
    const pid = child?.pid
    this.child = null
    this.endpointValue = null
    await this.clearDaemonRecord()
    if (!child || child.exitCode !== null || child.signalCode !== null) return
    await this.terminate(child, pid)
    this.log('QMD daemon 已停止')
  }

  /** SIGTERM the daemon's whole group, then SIGKILL what is left. */
  private async terminate(child: QmdChildProcess, pid: number | undefined): Promise<void> {
    await new Promise<void>((resolvePromise) => {
      let settled = false
      const finish = () => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        resolvePromise()
      }
      const timer = setTimeout(() => {
        if (pid !== undefined) this.killProcessGroup(pid, 'SIGKILL')
        child.kill('SIGKILL')
        finish()
      }, TERMINATE_GRACE_MS)
      child.once('exit', finish)
      // The group matters: bin/qmd's server child is not our direct child, so a
      // plain child.kill() leaves it listening on its port forever.
      if (pid !== undefined) this.killProcessGroup(pid, 'SIGTERM')
      child.kill()
      if (child.exitCode !== null || child.signalCode !== null) finish()
    })
  }

  private async writeDaemonRecord(endpoint: QmdEndpoint): Promise<void> {
    const pid = this.child?.pid
    if (pid === undefined) return
    const record: QmdDaemonRecord = {
      pid,
      port: endpoint.port,
      startedAt: new Date().toISOString(),
      ownerPid: process.pid,
    }
    try {
      await writeFile(this.daemonStatePath, `${JSON.stringify(record)}\n`, { encoding: 'utf8', mode: 0o600 })
    } catch (error) {
      this.log(`QMD daemon 状态文件写入失败：${error instanceof Error ? error.message : String(error)}`)
    }
  }

  private async readDaemonRecord(): Promise<QmdDaemonRecord | null> {
    try {
      const parsed = JSON.parse(await readFile(this.daemonStatePath, 'utf8')) as Partial<QmdDaemonRecord>
      if (typeof parsed.pid !== 'number' || !Number.isInteger(parsed.pid) || parsed.pid <= 0) return null
      return {
        pid: parsed.pid,
        port: typeof parsed.port === 'number' ? parsed.port : 0,
        startedAt: typeof parsed.startedAt === 'string' ? parsed.startedAt : '',
        ownerPid: typeof parsed.ownerPid === 'number' ? parsed.ownerPid : 0,
      }
    } catch {
      return null
    }
  }

  private async clearDaemonRecord(): Promise<void> {
    await rm(this.daemonStatePath, { force: true }).catch(() => undefined)
  }

  /**
   * Kill daemons a previous run left behind.
   *
   * Two sources: the recorded daemon from the last start (a hard-killed app never
   * ran ``stop()``), and any orphan (PPID 1) from an older build whose ``stop()``
   * killed only the wrapper. Both are reaped before this run spawns its own, so
   * a dev-restart loop cannot accumulate daemons.
   */
  private async reapPreviousDaemon(): Promise<void> {
    const record = await this.readDaemonRecord()
    await this.clearDaemonRecord()
    if (record && record.pid !== process.pid && isProcessAlive(record.pid)) {
      const command = await this.readProcessCommand(record.pid)
      if (command === null || command.includes('qmd')) {
        this.log(`回收上次残留的 QMD daemon（pid=${record.pid} port=${record.port}）`)
        this.terminatePid(record.pid)
      }
    }
    await this.sweepOrphanDaemons()
  }

  /**
   * Signal a leftover daemon and its group.
   *
   * Both are needed: a lingering wrapper leads its group, while a server whose
   * wrapper already died sits in a group that no longer has a leader (its own
   * pgid is the dead wrapper's pid), so only a direct signal reaches it.
   */
  private terminatePid(pid: number): void {
    const groupSignalled = this.killProcessGroup(pid, 'SIGTERM')
    let directSignalled = false
    try {
      this.killProcess(pid, 'SIGTERM')
      directSignalled = true
    } catch {
      // Already gone.
    }
    if (!groupSignalled && !directSignalled) return
    setTimeout(() => {
      if (!isProcessAlive(pid)) return
      this.log(`强制结束残留 QMD daemon（pid=${pid}）`)
      this.killProcessGroup(pid, 'SIGKILL')
      try {
        this.killProcess(pid, 'SIGKILL')
      } catch {
        // Already gone.
      }
    }, TERMINATE_GRACE_MS).unref?.()
  }

  /**
   * Orphaned QMD daemons: a live parent means another app instance owns them.
   *
   * Matched on the package directory rather than ``bin/qmd``: the wrapper runs
   * ``bin/qmd`` but the server it leaks runs ``dist/cli/qmd.js``, and either can
   * be the survivor.
   */
  private async sweepOrphanDaemons(): Promise<void> {
    const processes = await this.listProcesses()
    const packageDir = qmdPackageDir(this.resourceRoot)
    for (const info of processes) {
      if (info.ppid !== 1 || info.pid === process.pid) continue
      if (!info.command.includes(packageDir) || !info.command.includes('mcp --http')) continue
      this.log(`回收孤儿 QMD daemon（pid=${info.pid}）`)
      this.terminatePid(info.pid)
    }
  }
}
