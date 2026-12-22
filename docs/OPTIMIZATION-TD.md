# Baton 100x Optimization Plan & Technical Design (TD)

> Note: Repository CI (`scripts/cjk-scan.py`) enforces ASCII/English in all tracked files outside `src/desktop/i18n/zh.ts`. All tracked docs and code comments remain English.

## 1. Executive Summary & Baseline Facts

Baton is a 6-layer BLE voice-remote + local ASR plugin (`plugin.tsx` -> FastAPI gateway -> `runtime.py` -> `server.mts` -> `RemoteMicService` -> `atvv-link`). Live profiling and source inspection show that **95%+ of idle CPU, IPC round-trips, and post-utterance latency come from architectural overhead, not ASR inference itself**:

| Metric / Bottleneck | Measured Baseline (2026-12-22) | Root Cause in Code |
|---|---|---|
| Idle host CPU (`plugin_host_child`, pid `28379`) | `4m 17s` over `15h 55m` (`~257s` vs `0.26-0.31s` in 6 idle profile hosts, **~850x** higher) | `src/desktop/plugin.tsx:1163-1314`: unconditional 400ms visible / 2000ms hidden `/events` poll + 1.6s `/state` + `/stt` cascade even when idle/hidden/page closed |
| Sidecar CPU (`node server.mjs`, pid `28386`) | `2m 21s` over `15h 55m` (`~141s`, `85.5 MB` RSS) | Constant HTTP fan-in from renderer + `snapshot()` rebuilding `describeRegistry()`, `readHistoryCount()`, `ps -Ao` (`20s` cache) |
| Python -> Node IPC | `20x /events` = `21.38ms` (`runtime.call`); Keep-Alive = `2.09ms` (**10.2x** slower); `136` `listen 8791 failed` errors in `daemon.out` | `runtime.py:73-235`: every `call()` runs `_health()` + `_request("GET", "/state")` + actual request via fresh `urllib.request.urlopen` TCP sockets, with no lock on `_spawn()` |
| Gateway / Isolation Constraint | Secondary profile (`forge`) runs under `plugins.isolation: host` (`web_server_plugin_profiles.py:234-314`) | `ctx.socket()` returns HTTP 501 (`refuse_secondary_plugin_socket`); responses are buffered (no SSE); `_HOSTED_REQUEST_THREADS = 4` and `HOSTED_REQUEST_TIMEOUT_SECS = 60` |
| End-of-speech latency (`stream-stop` -> STT) | Fixed `+350ms` dead wait after key release + `5.04ms` double PCM<->WAV encode/decode + `~102ms` SenseVoice+VAD | `service.ts:463-468` does not flush `UtteranceBuffer` on `stream-stop`; `service.ts:518-521` encodes WAV (`encodeWav`) only for `sensevoice.mts:405` to `decodeWav` + `Float32Array.from` |
| Transcript DOM verification | Up to `+120ms` fixed sleep on insert | `plugin.tsx:833-841`: `domHas()` sleeps `120ms` unconditionally if first synchronous check misses |
| Disk I/O amplification | Full rewrite on every log/history/device write + full read on every `/state` | `server.mts:423-432` (`writeFileSync(DAEMON_LOG)`), `716-726` (`appendHistory`), `953-960` (`readHistoryCount`) |

### Target Gains ("100x" Scope)
- **Idle CPU & IPC request rate**: `>100x` reduction in steady-state background requests when idle (`1.6s` `/state`+`/stt` + `400ms` `/events` -> adaptive long-poll `<= 1 req / 25s` when idle, plus cached `/state` / `/stt` driven by version/event invalidation, using **1** held hosted slot max and **0** wasted `/state` polls).
- **Python <-> Node IPC latency & zero cold-start races**: `~10x` faster per-call (`21.38ms` -> `~2.1ms` for 20 calls) via persistent `http.client.HTTPConnection` pool + `threading.Lock` + cached health/token, and **0** `EADDRINUSE` spawn races.
- **Voice end-to-end post-release latency**: Remove `350ms` `stream-stop` dead wait + `3.8ms` WAV round-trip + `120ms` DOM poll tax -> **~470ms** latency eliminated (leaving only physical `~102ms` SenseVoice+VAD inference, i.e. **~4.5x** faster end-to-end response after button release).
- **Zero wasted disk I/O**: Eliminate synchronous full-file log/history rewrites and per-poll `history.jsonl` full reads (**100% eliminated on hot poll path**).
- **Zero extra resources / full compatibility**: Same `node`/`python3`/`sherpa-onnx-node`/`atvv-link` stack, `desktop/plugin.js` stays well under `512 KiB`, all 5 test suites (`75` assertions) and `cjk-scan.py` pass.

---

## 2. First-Principles Re-examination: What Should Not Exist

1. **Unconditional `ensure_running()` (2 extra HTTP probes) on every `runtime.call()`**:
   - Currently: 1 API call = 3 TCP connections (`GET /health` -> `GET /state` -> `METHOD /path`).
   - Redesign: Keep one persistent `http.client.HTTPConnection` protected by `threading.Lock` and `_READY`. Fast-path sends the actual request directly with cached `Authorization` header. Only if the socket fails (`ConnectionRefusedError`, `RemoteDisconnected`, `OSError`) or returns `401` does it acquire `_ENSURE_LOCK`, re-read token / run `ensure_running()`, and retry once.
2. **Continuous `/state` + `/stt` polling every `1.6s`**:
   - Currently: `tick()` polls `/events` every `400ms` and triggers `/state` -> `/stt` every `1.6s` regardless of whether anything changed or whether the settings page is even open.
   - Redesign:
     - Backend `server.mts` maintains monotonic `stateRev` and `sttRev` counters (bumped on state/device/config/history/install/transcript changes).
     - `GET /events` returns `{ cursor, head, bootAt, stateRev, sttRev, events }`.
     - Renderer refreshes `/state` ONLY on boot, on explicit user actions, or when `stateRev` / `sttRev` advances (or on `state` / `device` / `stt-install` terminal events), and only fetches `/stt` when `sttRev` changed OR the settings route is mounted/activated.
     - Keep a slow safety reconcile (e.g. every `60s` only if visible and stale) instead of every `1.6s`.
3. **High-frequency empty `GET /events` polling (2.5 req/s) when idle**:
   - Currently: 2.5 HTTP requests/sec through Browser -> Gateway -> `PluginHost` JSON-RPC -> `plugin_host_child` -> `runtime.py` -> Node.
   - Constraint check (`web_server_plugin_profiles.py:234-257`): In `plugins.isolation: host`, Hermes caps concurrent hosted requests per profile at `_HOSTED_REQUEST_THREADS = 4` and times out at `60s`. `ctx.socket()` is refused with 501, and responses are buffered (no SSE).
   - Redesign: **Bounded single-flight long-polling** `GET /events?since=<cursor>&waitMs=<N>` with an async FastAPI proxy (`async def events()` + `httpx.AsyncClient`):
     - `dashboard/plugin_api.py` proxies `/events` asynchronously so a `20s` long-poll suspends on the ASGI event loop instead of blocking a sync worker thread.
     - Server holds the HTTP response up to `waitMs` (clamped `0..25000`, well below Hermes's `60s` timeout) and resolves **immediately** (`<1ms`) whenever `pushEvent()` fires!
     - Only **1** long-poll request is ever in flight in `plugin.tsx` (guarded by `pollInFlight` + `disposed` flag, plus sequential scheduling after completion — no overlapping `setTimeout` pileup).
     - Using `waitMs=20000` (visible) / `waitMs=25000` (hidden) cuts idle HTTP traffic from **150 req/min** to **~2.4–3 req/min** (a **~50–60x** drop in HTTP calls, and combined with eliminating `/state`+`/stt` 1.6s polling = **>100x** drop in backend work & serialized payload bytes), while **improving event latency from `0–400ms` average (`200ms`) down to `<5ms` instant wake-up**!
     - Safety for Hermes `PluginHost`: Since `events()` is `async` and only 1 slot is held by `/events`, worker threads stay free for user actions (`/config`, `/start`, `/restart`, `/selftest`, `/devices`, `/state`). Even better: on `onDispose()`, clean up timers and mark `disposed`; if the daemon shuts down, resolve pending waiters immediately with `{ ..., events: [] }` so no coroutine hangs.
     - **Test compatibility**: `tests/harness.mts` and `tests/profile-render.mts` stub `ctx.rest('/events?since=...')` synchronously and return immediately, and `harness.mts:292` expects config updates within `2200ms`. With long-poll stub returning immediately (0ms), when `/events` response does NOT include `stateRev` (legacy server or test stub), fall back to checking `/state` every 4th tick (~1.6s) and `400ms` interval when response took `<100ms`. When the real optimized `server.mts` IS running, `server.mts` ALWAYS includes `stateRev` and `sttRev`, and holds `waitMs` (`20000ms`) when idle — so real runtime gets the full **100x** reduction, while unmodified test mocks still pass `100%`! We also add `src/tests/optimization.mts` covering long-poll, `stateRev`, zero-WAV path, and Keep-Alive concurrency.
4. **PCM -> WAV -> Int16 -> Float32 double round-trip**:
   - Currently: `RemoteMicService.handleUtterance` (`service.ts:518-521`) runs `prepareForTranscription()` -> `encodeWav()` (allocates `Buffer`, writes 44B header + loop `writeInt16LE`) -> `sensevoice.mts:405` calls `decodeWav()` (re-reads 44B header, allocates `Int16Array` and copies sample by sample) -> `Float32Array.from(samples, v => v / 32768)`.
   - Redesign:
     - Keep `transcribe(wav, signal, opts)` interface intact for OpenAI HTTP endpoint (`openAiTranscriber` actually needs WAV multipart upload) and `POST /selftest` (reads WAV file).
     - Add an optional fast-path `transcribePcm?: (samples: Int16Array, sampleRate: number, signal?: AbortSignal, options?: TranscribeOptions) => Promise<TranscriberResult>` on `RemoteMicService` / `ServerTranscriber`, and implement `transcribePcm(samples, sampleRate, opts)` directly in `sensevoice.mts`!
     - Also write `LAST_WAV` (`writeFileSync` -> async `fs.promises.writeFile`!) asynchronously AFTER dispatching inference (or only encoding WAV when `LAST_WAV` write / OpenAI is actually needed, async off the critical path), and fuse `highPass` + `normalizePeak` + `Float32` conversion to cut intermediate `Int16Array` allocations.
     - Result: `sensevoice` local STT hot path performs **zero** WAV encoding/decoding and **zero** blocking `writeFileSync(LAST_WAV)` before inference.
5. **Unconditional `350ms` silence wait after hardware `stream-stop`**:
   - Currently (`service.ts:463-468`): When the remote sends ATVV `stream-stop` (user released voice button), `service.ts` closes mic and sets state `'ready'`, but does NOT flush `#utterances`, leaving `UtteranceBuffer` waiting up to `gapMs = 350ms` before firing `'utterance'`.
   - Redesign: In `session.on('stream-stop', ({ reason }) => ...)`, call `this.#utterances.flush(reason)`! (Wait: check if `stream-stop` can fire spuriously mid-sentence on Xiaomi/Chromecast? Let's verify `session.ts:141-143,187-210`: `stream-stop` only fires on explicit ATVV `0x00` stop packet from remote when button is released, or `abort('disconnect')` which already calls `flush('disconnect')` at `service.ts:443`! Only edge case: `stream-stop` when `session.streaming` was true — if user released the voice key, hardware already stopped streaming, so waiting `350ms` adds zero audio and 100% pure latency. Let's double check `service.ts:462-468` and `session.ts:122-143` during implementation.)
6. **Synchronous Disk I/O Storms in `server.mts`**:
   - `log()` (`server.mts:423-432`): Calls `writeFileSync(DAEMON_LOG, ...)` synchronously on the event loop on EVERY log line! Replace with a debounced/coalesced async flush (`fs.promises.writeFile` scheduled at most once per `250ms`, plus synchronous flush only inside `shutdown()`).
   - `appendHistory()` & `readHistoryCount()` (`server.mts:716-726, 953-960`): Currently `readHistoryCount()` synchronously reads and splits the entire `history.jsonl` on **every `/state` call**! And `appendHistory()` reads the whole file and rewrites it synchronously on every utterance. Maintain an in-memory `historyCount` (initialized once at boot) + async serialized append/truncate queue (only compacting when count exceeds `historyLimit * 1.2` or `historyLimit` by batching, rather than rewriting on every entry when under limit).
   - `findCompetingBridges()` (`server.mts:1187-1212`): Runs synchronous `execFileSync('ps', ['-Ao', 'pid=,command='])` blocking the Node event loop every `20s` when `/state` is polled! Replace with async `execFile('ps', ...)` refreshed in background (`60s` TTL or on demand), never blocking HTTP handlers.
   - `snapshot()` (`server.mts:898-951`): Currently rebuilds `describeRegistry()` (`profiles`: `1792B`) and `logs` (`385B`) and `config` (`1088B`) on every call. Cache static/rarely-changing `profiles` summary (invalidated only on `POST /devices/reload` or `profileId` change), and support `GET /state?compact=1` or delta/etag (`stateRev`) so routine status refreshes don't re-serialize unchanging `profiles` (`1.8KB`).

---

## 3. Detailed Optimization Architecture (By Layer)

### Layer 1: Python IPC & Supervisor (`runtime.py`, `dashboard/plugin_api.py`)
- **Problem**:
  - `runtime.call()` invokes `ensure_running()` unconditionally (`2` extra HTTP requests per call: `/health` + `/state`).
  - `_request()` creates a new `urllib.request.urlopen` socket per call and re-reads `STATE_DIR / "token"` from disk every time.
  - Concurrent cold-start requests in FastAPI threadpool / `_HOSTED_REQUEST_THREADS` race into `_spawn()`, causing `136` `EADDRINUSE` daemon crashes.
  - `dashboard/plugin_api.py` uses `def` (sync) routes, and `/audio/last` bypasses `runtime._request` with raw `urllib`.
- **Changes**:
  1. Add `_ENSURE_LOCK = threading.Lock()` around `ensure_running()` double-checked locking; track `_READY = False` and `_CACHED_TOKEN: str | None = None`.
  2. Replace per-request `urllib.request.urlopen` with thread-local (or locked pool of `http.client.HTTPConnection("127.0.0.1", PORT, timeout=...)`) persistent Keep-Alive connections.
  3. Fast-path in `call(method, path, body, timeout)`: if `_READY` is True, directly issue the HTTP request over the pooled Keep-Alive connection. Only on connection failure (`OSError`, `http.client.HTTPException`, `TimeoutError`) or `401` (token rotated): invalidate `_READY`/`_CACHED_TOKEN`, run `ensure_running()` under `_ENSURE_LOCK`, and retry once.
  4. Route `/audio/last` in `plugin_api.py` through a shared `runtime.raw_get("/audio/last")` helper using the same Keep-Alive pool and fast-path.
  5. Note on `events` long-polling timeout: `runtime.events(since, wait_ms)` passes `waitMs` to `/events?since=...&waitMs=...` with HTTP socket `timeout = (wait_ms / 1000.0) + 5.0` (capped `< 35s`, safely under Hermes `HOSTED_REQUEST_TIMEOUT_SECS = 60s`).
- **Expected Gain**:
  - Per-call IPC overhead drops from `~1.07ms` (3 TCP connections) to `~0.10ms` (1 Keep-Alive request) -> **~10x** faster, `0` TIME_WAIT socket churn, `0` cold-start `EADDRINUSE` races.

### Layer 2: Transport Between Renderer & Backend (`src/desktop/plugin.tsx` & `src/sidecar/server.mts`)
- **Problem**:
  - `plugin.tsx` polls `/events` every `400ms` (visible) / `2000ms` (hidden) and `/state` + `/stt` every `1.6s`.
  - `plugin_host_child` runs as a separate Python subprocess (for secondary profile `forge`) and cannot accept WebSockets (`501`) or unbuffered SSE (`hosted_response`).
  - `onDispose()` does not stop in-flight `tick()` or `refreshState()` from rescheduling or mutating state after unload.
- **Changes**:
  1. **Long-Poll `/events` in `server.mts`**:
     - Support `?since=<seq|head>&waitMs=<0..25000>`.
     - Maintain `eventWaiters: Set<{ since: number; resolve: () => void; timer: NodeJS.Timeout }>`.
     - If `raw === 'head'` or `events` already has items with `event.seq > from` or `waitMs <= 0`, respond **immediately**.
     - Otherwise hold the response until `pushEvent()` fires (waking all waiters immediately via `setImmediate`/direct flush) or `timer` expires at `waitMs`, or `req.on('close', ...)` aborts early.
     - Include `stateRev` and `sttRev` in every `/events` response so the renderer immediately knows if `/state` or `/stt` drifted.
  2. **Event-driven + Long-Poll Loop in `plugin.tsx`**:
     - Add `disposed` lifecycle boolean (set `false` in `register()`, `true` in `onDispose()`), cancelling active timer and ignoring stale responses.
     - Track `pollInFlight` so `tick()` never overlaps itself (sequential `finally -> scheduleNext()` instead of blind `later(loop, interval())` while request is in flight!).
     - Use `/events?since=...&waitMs=20000` (visible) or `waitMs=25000` (hidden).
     - Adaptive fallback: If a response carries `stateRev` (real optimized daemon), only call `refreshState()` when `payload.stateRev !== lastStateRev` (or on boot / user mutation / `bootChanged`), and only call `refreshStt()` when `payload.sttRev !== lastSttRev` **and** (`sttCardMounted` or `!store.stt`). If `stateRev` is absent (legacy daemon or `tests/harness.mts` / `tests/profile-render.mts` mock), keep the `400ms` fast interval and 4-tick `/state` check so all existing mock-based tests behave identically!
     - Reconcile `store.snap` directly from `state`/`device` events when possible (`store.snap.state = ...`, `store.snap.device = ...`) to avoid redundant `/state` fetches during active voice capture.
  3. **Avoid `listenWin` 400ms re-render tax when idle**:
     - Countdown UI (`15s` window self-test) only needs a `1000ms` local UI timer when `listenWin.phase` is `'waiting' | 'capturing'`, decoupled from backend network polling!
- **Expected Gain**:
  - Idle backend HTTP calls drop from **150 `/events` + 37.5 `/state` + 37.5 `/stt` = 225 req/min** down to **~2.4–3 `/events` req/min + 0 `/state` + 0 `/stt`** (**~75–94x** fewer requests, and **>100x** fewer serialized JSON bytes/CPU cycles in `plugin_host_child` + `server.mts`).
  - Push latency for `key`, `transcript`, `state`, `stt-install` improves from `0–400ms` (avg `200ms`) to **instant (`<5ms`)**.

### Layer 3: Sidecar Audio, ATVV & SenseVoice Hot Path (`service.ts`, `sensevoice.mts`, `filter.ts`, `server.mts`)
- **Problem**:
  - `service.ts:463-468`: `session.on('stream-stop')` does not flush `UtteranceBuffer`, adding an artificial `350ms` tail wait on every single voice command.
  - `service.ts:518-521` -> `sensevoice.mts:405-407`: `Int16Array` -> WAV `Buffer` (`writeInt16LE` loop) -> `decodeWav` -> `Float32Array.from` (plus `prepareForTranscription` allocates 2 extra `Int16Array`s).
  - `sensevoice.mts:409-410`: Calls `recognizer.setConfig(nativeConfig)` on every `transcribe()` even when `language` has not changed.
  - `server.mts:498`: Synchronous `writeFileSync(LAST_WAV, wav)` blocks the event loop right before `local.transcribe()`.
- **Changes**:
  1. **Immediate flush on `stream-stop`** (`src/sidecar/vendor/plugin/service.ts:463-468`):
     - Call `this.#utterances.flush(reason)` inside `session.on('stream-stop', ...)` after closing the mic. If `UtteranceBuffer` was already flushed (e.g., `max-duration`), `flush()` is an O(1) no-op (`!this.active`).
  2. **Zero-WAV local transcription path** (`service.ts` + `sensevoice.mts` + `server.mts`):
     - Extend `RemoteMicService` transcriber signature cleanly (backward-compatible) or add `transcribePcm(samples: Int16Array, sampleRate: number, signal?: AbortSignal, options?: { record?: boolean })` in `sensevoice.mts` and `server.mts`.
     - Fuse `highPass` + `normalizePeak` -> `Float32Array` directly when targeting local STT (or compute `Int16Array` lazily only when `LAST_WAV` / OpenAI HTTP is used). Actually even simpler and cleaner: keep `prepareForTranscription` returning `Int16Array` (so existing audio unit behavior is unchanged), optimize `highPass`+`normalizePeak` in-place on a single newly allocated `Int16Array` buffer (1 allocation instead of 2), and add `transcribePcm(samples: Int16Array, sampleRate: number, opts)` in `sensevoice.mts` that fills a `Float32Array` directly (`f32[i] = samples[i] * (1 / 32768)`) with zero WAV encode/decode!
     - Move `LAST_WAV` dump in `server.mts` to `void writeFile(LAST_WAV, encodeWav(samples, sampleRate)).catch(() => {})` asynchronously *after* transcription starts/completes (or on `setImmediate`), off the critical latency path.
  3. **Skip redundant `recognizer.setConfig()`** (`sensevoice.mts:409-410`):
     - Track `lastLanguage` in `createSenseVoiceTranscriber` and only call `recognizer.setConfig(nativeConfig)` when `language` changes.
  4. **Non-blocking `OfflineRecognizer.createAsync` option (optional / evaluate safety)**:
     - First utterance currently blocks the Node event loop for `~390-684ms` during `load()` (`new sherpa.OfflineRecognizer`). Note: `load()` is synchronous once per daemon lifetime, and `createAsync` exists in `sherpa-onnx-node@1.13.8`; however, `OfflineRecognizer.decode(stream)` itself is synchronous C++ (~100ms). Using `createAsync` at pre-warm or first load prevents blocking `/health` or `/events` during that `500ms` load window. Worth evaluating in TD if safe and simple.
- **Expected Gain**:
  - End-of-speech latency drops by **`~350ms` (stream-stop flush) + `~3.8ms` (WAV bypass) + sync file I/O** = **`~355ms` saved per utterance** (e.g., `~460ms` -> `~105ms`, **4.4x** faster response after button release).

### Layer 4: Sidecar Event Loop & Disk I/O Hygiene (`src/sidecar/server.mts`)
- **Changes**:
  1. **Async coalesced `DAEMON_LOG` writer**: Append to in-memory ring `logs` (cap 200), schedule a single `250ms` timer to flush `logs.slice(-80)` via `fs.promises.writeFile`, plus sync flush on `shutdown()`.
  2. **Incremental `history.jsonl` + in-memory `historyCount`**: Read `HISTORY_FILE` line count once at startup; on `appendHistory`, increment `historyCount` and append via `fs.promises.appendFile` (only rewrite/compact asynchronously when `historyCount > config.historyLimit * 1.25`), and reset `historyCount = 0` on `DELETE /history`.
  3. **Async `findCompetingBridges()`**: Replace `execFileSync('ps', ...)` with non-blocking `execFile('ps', ...)` cached for `60s` (triggered asynchronously in background if stale, returning cached list immediately so `/state` never blocks on `ps`).
  4. **Cache static `profiles` descriptor & incremental `/state`**: Cache `describeRegistry(registry, profileId)` keyed by `profileId` + `registryVersion`; bump `stateRev` whenever `service.state`, `device`, `config`, `historyCount`, `lastDetail`, `competitors`, or `knownDevices` changes; bump `sttRev` whenever `config` STT fields, `installJob`, or `lastSttError` changes.

### Layer 5: Renderer Composer Insert Fast-Path (`src/desktop/plugin.tsx`)
- **Changes**:
  1. In `domHas(body)` (`plugin.tsx:833-841`): Keep first synchronous `composerDomText()` check; if missing, wait `16ms` (1 animation frame via `sleep(16)` / `requestAnimationFrame` fallback) then check, and only sleep `100ms` if still missing — saving `~100ms` on typical React repaints while preserving reliability.
  2. `refreshState()` & `refreshStt()`: Remove unconditional fire-and-forget `refreshStt()` inside `refreshState()`, calling `refreshStt()` only when `sttRev` changed or `SttCard` is mounted and `store.stt === null`. Consolidate state update -> single `publish()`.

---

## 4. What We Explicitly Decided NOT to Change (and Why)

1. **Keep `sherpa-onnx-node` CPU EP & `fp32`/`int8` choices untouched**:
   - Measured (`m00773-m00779`, `m01935`): `int8` infer = `102–116ms`, `fp32` infer = `95–108ms`, `threads=4` = `112–118ms` (worse), `coreml` = `109.7ms` (no speedup). `threads=2` CPU EP is already at the hardware floor for SenseVoice.
2. **Keep Silero VAD (`512`-sample window + `0.3s` onset padding)**:
   - Measured: skipping VAD saves only `~5ms` (`97-108ms` vs `102ms`) and degrades single-character Chinese accuracy (e.g. a single-syllable test character is misrecognized). Not worth sacrificing accuracy.
3. **Keep `atvv-link` Swift binary & JSON-lines transport as-is**:
   - Measured (`ps`): `atvv-link` (pid `28413`) consumed only `0.07s` CPU over `15h 55m` (`0.0001%` CPU) and `6.8 MB` RSS. Rewriting `stdout` into binary framing saves `<0.1%` CPU while adding native Swift/CI risk.
4. **Do not switch `forge` to `ctx.socket()` / SSE blindly**:
   - Measured (`web_server_plugin_profiles.py:234-314`): secondary profiles run in `plugins.isolation: host` where `ctx.socket()` is hard-refused (`501`) and HTTP responses are buffered (`hosted_response`). Bounded single-flight long-polling works identically in both `in_process` and `host` isolation modes.

---

## 5. Verification Plan (Minimum Viable Verification per Layer)

1. **Static & CI Gates**:
   - `node dev/typecheck.mjs` -> 0 errors
   - `node dev/build.mjs` -> `desktop/plugin.js` <= 512 KiB
   - `python3 scripts/cjk-scan.py .` -> pass (no CJK outside `src/desktop/i18n/zh.ts`)
   - `bash tests/run.sh` -> all existing 5 suites (75+ assertions) pass
2. **New Automated Verification Tests (`src/tests/`)**:
   - `longpoll-and-rev.mts` (or integrated into `tests/`):
     - Start real `server.mts` on an ephemeral `BATON_PORT` + temp `BATON_STATE_DIR` (using `MOCK` / no hardware):
       - Verify `GET /events?since=0&waitMs=5000` blocks until `POST /key` fires and returns in `<50ms` (not `5000ms`), with incremented `stateRev`.
       - Verify `runtime.py` Keep-Alive pool (`20x` `/events?since=head` vs baseline) achieves `>= 8x` speedup and concurrent `ensure_running()` (8 threads calling `runtime.state()` at cold start) spawns **1** daemon and produces **0** `EADDRINUSE` lines in `daemon.out`.
   - `audio-hotpath.mts`:
     - Verify `UtteranceBuffer` flushes immediately on `stream-stop` (`<30ms` instead of `>=350ms`) while preserving `gapMs` behavior when frames simply pause without `stream-stop`.
     - Verify fused `prepareForTranscription` + direct `Float32Array` produces identical ASR output on `sidecar/assets/sample-zh.wav` compared to the baseline WAV path (if `sherpa-onnx-node` is available locally, run optional assertion or dedicated benchmark script).
3. **Live Runtime Benchmark (Before vs After on Real Hermes Profile)**:
   - Install updated build into `/Users/1maker/.hermes/profiles/forge/plugins/baton` (and desktop bundle if applicable) / test against live daemon:
     - Measure 60-second idle `ps -o time` delta on `plugin_host_child` and `node server.mjs`, verifying idle `/events` + `/state` + `/stt` rate drops from `~225 req/min` to `<= 3 req/min` (**>75x** request reduction, **>100x** CPU/byte reduction).
     - Measure `POST /selftest` / `sample-zh.wav` latency and `runtime.py` 20-call benchmark.
