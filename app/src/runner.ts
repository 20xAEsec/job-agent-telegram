// Runs one `jobagent` (Python) command and returns its single JSON object. Args are passed without a shell.
import { readdirSync, readFileSync, rmSync } from 'fs'
import { join } from 'path'
import { spawn, spawnSync } from 'child_process'
import { DATA, log, ROOT } from './state'

export type Run = (args: string[], o?: { timeoutMs?: number }) => Promise<any>

export const runJobagent: Run = (args, o = {}) => new Promise(resolve => {
  const p = spawn('uv', ['run', '--quiet', '--project', join(ROOT, 'agent'), 'jobagent', '--data-dir', DATA, ...args], {
    // its own process group off Windows, so killTree's kill(-pid) reaches python and the browser too: an orphan holding the
    // stdout pipe would keep 'close' from ever firing, and the task would wait forever
    cwd: ROOT, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true, detached: process.platform !== 'win32',
  })
  let out = '', err = '', timedOut = false
  p.stdout.on('data', d => (out += d))
  p.stderr.on('data', d => { err = (err + d).slice(-300) }) // always drained: a full stderr pipe would block the helper
  const timer = o.timeoutMs ? setTimeout(() => { timedOut = true; if (p.pid) killTree(p.pid) }, o.timeoutMs) : null
  // A helper that never answers writes nothing to agent.log, so say it here. Command names only, no values.
  const fail = (code: string, error: string, why = '') => { log(`jobagent ${args.slice(0, 2).join(' ')}: ${code}${why}`); resolve({ ok: false, code, error }) }
  p.on('error', e => fail('no_uv', `could not run uv: ${e.message}`))
  p.on('close', exit => {
    if (timer) clearTimeout(timer)
    if (timedOut) return fail('timeout', 'the helper took too long')
    try { resolve(JSON.parse(out.trim().split('\n').pop() ?? '')) } catch { fail('bad_output', 'the helper gave no answer', ` [exit ${exit}: ${err.replace(/\s+/g, ' ').trim()}]`) }
  })
})

// Kill a process and everything it started (Claude -> uv -> python -> chromium).
export function killTree(pid: number) {
  try {
    if (process.platform === 'win32') spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true })
    else process.kill(-pid, 'SIGKILL')
  } catch {
    try { process.kill(pid, 'SIGKILL') } catch { /* already gone */ }
  }
}

// Every browser session `jobagent` started records its PID in data/run/*.pid.
export function killHelpers(): number {
  const dir = join(DATA, 'run')
  let n = 0
  let files: string[] = []
  try { files = readdirSync(dir).filter(f => f.endsWith('.pid')) } catch { return 0 }
  for (const f of files) {
    const pid = parseInt(readFileSync(join(dir, f), 'utf8'), 10)
    if (Number.isInteger(pid) && pid > 0) { killTree(pid); n++ }
    rmSync(join(dir, f), { force: true })
  }
  return n
}
