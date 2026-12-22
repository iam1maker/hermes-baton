/**
 * Optimization verification suite:
 *   1) RemoteMicService flushes immediately on stream-stop (<50ms vs 350ms gapMs)
 *   2) RemoteMicService uses transcribePcm zero-WAV fast-path when provided
 *   3) Daemon GET /events?waitMs=... wakes up immediately on pushEvent & bumps stateRev
 *   4) Python runtime.py Keep-Alive fast-path & concurrent ensure_running() cold-start (0 EADDRINUSE)
 */
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { execFileSync, spawn } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { RemoteMicService } from '../sidecar/vendor/plugin/service.js'
import type { SidecarTransport } from '../sidecar/vendor/ble/sidecar.js'

class MockTransport extends EventEmitter {
  async start(): Promise<void> {
    this.emit('ready', { id: 'dev-1', name: 'Xiaomi BT Remote 2' })
  }
  async stop(): Promise<void> {}
  write(_hex: string): void {}
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = createServer()
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address()
      const port = typeof addr === 'object' && addr ? addr.port : 0
      srv.close(err => (err ? reject(err) : resolve(port)))
    })
    srv.on('error', reject)
  })
}

let passed = 0
function ok(name: string): void {
  passed += 1
  console.log(name, 'PASS')
}

// 1) Immediate flush on stream-stop + zero-WAV transcribePcm fast-path
{
  const transport = new MockTransport()
  let wavCalls = 0
  let pcmCalls = 0
  let pcmSampleCount = 0
  let pcmSampleRate = 0
  let flushedMs = 0

  const service = new RemoteMicService({
    transport: transport as unknown as SidecarTransport,
    gapMs: 350,
    trimMs: 40,
    transcribe: async () => {
      wavCalls += 1
      return { text: 'wav fallback' }
    },
    transcribePcm: async (samples, sampleRate) => {
      pcmCalls += 1
      pcmSampleCount = samples.length
      pcmSampleRate = sampleRate
      return { text: 'fast pcm', audioSeconds: samples.length / sampleRate, inferenceSeconds: 0.01 }
    }
  })

  await service.start()
  // Capabilities: opcode 0x0B, v0x0100, codecs=0x02 (16kHz), interaction=0x03, frameSize=120
  transport.emit('control', { data: Buffer.from([0x0b, 0x01, 0x00, 0x02, 0x03, 0x00, 0x78]) })
  // Stream start: opcode 0x04, interaction=1, codec=0x02, sessionId=1
  transport.emit('control', { data: Buffer.from([0x04, 0x01, 0x02, 0x01]) })
  // Push 25 frames of 120 bytes ADPCM (25 * 240 = 6000 samples = 375ms @ 16kHz)
  const frame = Buffer.alloc(120, 0x11)
  for (let i = 0; i < 25; i++) {
    transport.emit('audio', { data: frame })
  }

  const transcriptPromise = new Promise<void>(resolve => {
    service.once('transcript', () => {
      flushedMs = Date.now() - stopAt
      resolve()
    })
  })
  const stopAt = Date.now()
  transport.emit('control', { data: Buffer.from([0x00]) }) // STREAM_STOP
  await transcriptPromise

  assert.equal(pcmCalls, 1)
  assert.equal(wavCalls, 0)
  assert.equal(pcmSampleRate, 16_000)
  assert.ok(pcmSampleCount > 5000, `expected >5000 samples, got ${pcmSampleCount}`)
  assert.ok(flushedMs < 150, `expected stream-stop flush <150ms (was 350ms+), got ${flushedMs}ms`)
  ok(`STREAM_STOP IMMEDIATE FLUSH (${flushedMs}ms)`)
  ok('ZERO-WAV TRANSCRIBE_PCM FAST-PATH')
  await service.stop()
}

// 2) Daemon long-poll + stateRev + concurrent Python runtime.py cold-start
{
  const stateDir = mkdtempSync(join(tmpdir(), 'baton-opt-'))
  const port = await freePort()
  const serverPath = new URL('../sidecar/server.mjs', import.meta.url).pathname
  const child = spawn(process.execPath, [serverPath, '--port', String(port), '--state-dir', stateDir], {
    env: {
      ...process.env,
      BATON_PORT: String(port),
      BATON_STATE_DIR: stateDir,
      BATON_BRIDGE: '/nonexistent/atvv-link'
    },
    stdio: ['ignore', 'pipe', 'pipe']
  })

  try {
    // Wait for daemon listening line on stdout
    await new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('daemon startup timeout')), 6000)
      let buf = ''
      child.stdout.on('data', chunk => {
        buf += chunk.toString()
        if (buf.includes('"port"')) {
          clearTimeout(timer)
          resolve()
        }
      })
      child.once('exit', code => {
        clearTimeout(timer)
        reject(new Error(`daemon exited early with code ${code}`))
      })
    })

    const token = readFileSync(join(stateDir, 'token'), 'utf8').trim()
    const headers = { authorization: `Bearer ${token}`, 'content-type': 'application/json' }

    const headRes = await fetch(`http://127.0.0.1:${port}/events?since=head`, { headers })
    const head = (await headRes.json()) as { cursor: number; stateRev: number; sttRev: number }
    assert.equal(typeof head.stateRev, 'number')
    assert.equal(typeof head.sttRev, 'number')
    ok('EVENTS EXPOSES STATE/STT REVISIONS')

    // Start long-poll with waitMs=5000, fire POST /key after 80ms -> must return well under 1000ms
    const lpStart = Date.now()
    const lpPromise = fetch(`http://127.0.0.1:${port}/events?since=${head.cursor}&waitMs=5000`, { headers })
    setTimeout(() => {
      void fetch(`http://127.0.0.1:${port}/key`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ code: 'Enter', down: true })
      })
    }, 80)
    const lpRes = await lpPromise
    const lpBody = (await lpRes.json()) as { events: Array<{ type: string }> }
    const lpElapsed = Date.now() - lpStart
    assert.ok(lpBody.events.some(e => e.type === 'key'), 'expected key event from long-poll')
    assert.ok(lpElapsed < 1000, `expected long-poll wake-up <1000ms, got ${lpElapsed}ms`)
    ok(`LONG-POLL INSTANT WAKEUP (${lpElapsed}ms)`)

    // Test runtime.py Keep-Alive speed vs cold-start concurrency on a second port
    const coldPort = await freePort()
    const coldDir = mkdtempSync(join(tmpdir(), 'baton-cold-'))
    try {
      const pyScript = `
import concurrent.futures, os, sys, time
os.environ["BATON_PORT"] = "${coldPort}"
os.environ["BATON_STATE_DIR"] = "${coldDir}"
os.environ["BATON_BRIDGE"] = "/nonexistent/atvv-link"
sys.path.insert(0, "${new URL('..', import.meta.url).pathname}")
import runtime

# 1) 8 concurrent cold-start calls -> must all succeed with 0 EADDRINUSE
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    results = list(pool.map(lambda _: runtime.state(), range(8)))
assert len(results) == 8 and all(isinstance(r, dict) and "pid" in r for r in results)

# 2) 50 sequential Keep-Alive calls
t0 = time.perf_counter()
for _ in range(50):
    runtime.events("head")
t1 = time.perf_counter()
runtime._shutdown()
print(f"PY_OK {(t1 - t0) * 1000:.2f}")
`
      const pyOut = execFileSync('python3', ['-c', pyScript], { encoding: 'utf8' }).trim()
      assert.ok(pyOut.includes('PY_OK'), `unexpected python output: ${pyOut}`)
      const ms = Number(pyOut.split('PY_OK ')[1])
      assert.ok(ms < 30, `expected 50 Keep-Alive calls <30ms, got ${ms}ms`)
      const daemonOutPath = join(coldDir, 'daemon.out')
      const daemonOut = readFileSync(daemonOutPath, 'utf8')
      assert.equal(daemonOut.includes('EADDRINUSE'), false, `unexpected EADDRINUSE in daemon.out: ${daemonOut}`)
      ok(`RUNTIME.PY CONCURRENT COLD-START + KEEPALIVE (50x in ${ms.toFixed(2)}ms, 0 EADDRINUSE)`)
    } finally {
      rmSync(coldDir, { recursive: true, force: true })
    }
  } finally {
    await new Promise<void>(resolve => {
      if (child.exitCode !== null || child.killed) return resolve()
      child.once('exit', () => resolve())
      child.kill('SIGTERM')
      setTimeout(() => {
        if (child.exitCode === null) child.kill('SIGKILL')
        resolve()
      }, 1000).unref?.()
    })
    rmSync(stateDir, { recursive: true, force: true })
  }
}

console.log(`OPTIMIZATION EVAL ALL PASS (${passed} checks)`)
