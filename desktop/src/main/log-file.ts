/**
 * App log file for the main process.
 *
 * Everything the desktop prints — its own `[desktop]` lines, the relayed
 * `[voice]` / `[gateway]` output, and the QMD daemon's output — is teed here, so
 * an incident can be inspected after the terminal that produced it is gone. The
 * same information was previously only in the terminal's scrollback (the
 * settings window gets an in-memory tail over IPC and nothing else), which made
 * "the assistant went quiet at 18:12" impossible to diagnose afterwards.
 *
 * Writes are synchronous on purpose: a crash must still leave the last lines on
 * disk.
 */
import { appendFileSync, existsSync, mkdirSync, renameSync, rmSync, statSync } from 'node:fs'
import { join } from 'node:path'

export interface LogFileOptions {
  /** Directory that holds the log files (created on demand). */
  directory: string
  /** Base file name, e.g. `app.log`. */
  fileName?: string
  /** Rotate once the file reaches this size. */
  maxBytes?: number
  /** How many rotated generations to keep (`app.log.1`, `app.log.2`, …). */
  generations?: number
  /** Timestamp prefix for each line; defaults to `HH:MM:SS.mmm` UTC. */
  timestamp?: () => string
}

export interface LogFile {
  readonly path: string
  write(line: string): void
}

/** The slice of a writable stream this module hooks. */
export interface LogStream {
  write: (...args: any[]) => boolean
}

export interface LogStreams {
  stdout: LogStream
  stderr: LogStream
}

function defaultTimestamp(): string {
  return new Date().toISOString().slice(11, 23)
}

export function createLogFile(options: LogFileOptions): LogFile {
  const fileName = options.fileName ?? 'app.log'
  const maxBytes = options.maxBytes ?? 5 * 1024 * 1024
  const generations = Math.max(0, options.generations ?? 3)
  const timestamp = options.timestamp ?? defaultTimestamp
  const path = join(options.directory, fileName)

  mkdirSync(options.directory, { recursive: true, mode: 0o700 })

  const rotateIfNeeded = (): void => {
    let size = 0
    try {
      size = statSync(path).size
    } catch {
      return
    }
    if (size < maxBytes) return
    for (let generation = generations; generation >= 1; generation -= 1) {
      const source = generation === 1 ? path : `${path}.${generation - 1}`
      const target = `${path}.${generation}`
      if (!existsSync(source)) {
        rmSync(target, { force: true })
        continue
      }
      try {
        renameSync(source, target)
      } catch {
        // Rotation is best effort: never drop a line over it.
      }
    }
  }

  return {
    path,
    write(line: string): void {
      try {
        rotateIfNeeded()
        appendFileSync(path, `${timestamp()} ${line}\n`, { encoding: 'utf8', mode: 0o600 })
      } catch {
        // Never let logging break the app.
      }
    },
  }
}

/**
 * Tee everything the process writes to stdout/stderr into *log*.
 *
 * Returns an uninstall function. The wrapper never prints, so a failure inside
 * the log file cannot recurse through the streams it is hooking.
 */
export function teeProcessOutput(
  log: LogFile,
  streams: LogStreams = { stdout: process.stdout, stderr: process.stderr },
): () => void {
  const originals = { stdout: streams.stdout.write, stderr: streams.stderr.write }
  const bound = {
    stdout: originals.stdout.bind(streams.stdout) as (...args: any[]) => boolean,
    stderr: originals.stderr.bind(streams.stderr) as (...args: any[]) => boolean,
  }

  const wrap =
    (original: (...args: any[]) => boolean) =>
    (chunk: unknown, ...rest: unknown[]): boolean => {
      try {
        const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk)
        for (const line of text.split('\n')) {
          if (line.trim()) log.write(line)
        }
      } catch {
        // The original write below still happens.
      }
      return original(chunk, ...rest)
    }

  streams.stdout.write = wrap(bound.stdout)
  streams.stderr.write = wrap(bound.stderr)
  return () => {
    streams.stdout.write = originals.stdout
    streams.stderr.write = originals.stderr
  }
}
