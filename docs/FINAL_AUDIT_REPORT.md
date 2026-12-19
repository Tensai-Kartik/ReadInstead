# ReadInstead — Final Comprehensive Audit, Benchmarking & Production-Readiness Report

**Project:** ReadInstead — Learn more. Watch less.  
**Audit Date:** 2026-12-19  
**Runtime Audited:** Python `3.12.10` (Windows), React/Vite/TypeScript (`Node`), FFmpeg/ffprobe `9.0.2`, `faster-whisper==1.2.1`, `youtube-transcript-api==1.2.4`, `yt-dlp==2026.10.21`

---

## A. Executive Summary

- **Overall Result:** Codebase architecture, deterministic unit/integration coverage, live YouTube caption ingestion through `2:00:53`, real FFmpeg + `faster-whisper-base` MP4/audio transcription across `17s–90s` containers/formats, and frontend lint + TypeScript + Vite production build are all **verified and passing** (`35/35` backend tests, `0` lint errors, `0` build errors, `0` leaked secrets).
- **Production-Readiness Verdict:** **NOT PRODUCTION-READY** *(blocked on unverified live external services)*.
  - `GROQ_API_KEY`, `GROQ_API_KEYS`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_ANON_KEY`, `DATABASE_URL`, `RENDER_API_KEY`, and `VERCEL_TOKEN` are **unset** in this environment (`render`, `vercel`, `supabase` CLIs absent; `.env` files absent).
  - Live Groq LLM generation/output quality, live Supabase PostgreSQL Auth/RLS/isolation, and live Render + Vercel E2E deployments could **not** execute and are explicitly marked **BLOCKED / UNVERIFIED**.
- **Major Fixes Delivered Across Audit Phases:**
  1. **Security & Isolation (`Phase 1`):** Replaced permissive `USING (true)` RLS policies on `quiz_attempts` and `chat_messages` with `auth.uid() = user_id`; removed shared dummy fallback UUID; scoped history, notes, quizzes, and chats by `user_id` + Bearer JWT verification (`401`/`403`); added `_ensure_user_exists`.
  2. **Ingestion & Duration Correctness (`Phase 1`):** Upgraded `youtube-transcript-api` v1.x compatibility + English prioritization; removed fabricated Method 5 fallback transcript generator; raised explicit errors instead of silent Whisper fallbacks; removed hardcoded `25:00` / `15:30` / `765` duration fallbacks; fixed inverted RAG `start_seconds`/`end_seconds` ordering.
  3. **AI Pipeline Reliability & Token Budgets (`Phase 2`):** Enforced `HARD_MAX_CHUNK_INPUT_TOKENS = 4000` across punctuated, unpunctuated, giant-word, and multilingual inputs; added recursive hierarchical reduction (`MAX_SYNTHESIS_INPUT_TOKENS = 3200`) and bounded `MAX_REQUEST_INPUT_TOKENS = 5500`; added HTTP `429` header cooldown & key-first rotation; reused cached `AsyncOpenAI` clients; added per-chunk DB checkpointing, `VideoJobManager` single-flight deduplication, and `POST /api/process-url-async`.
  4. **Real-World Integration, MP4 & Frontend Readiness (`Phase 3` & Final Pass):** Fixed `faster-whisper==1.2.1` + `av==19.1.0` MP4 crash via `ffmpeg` 16 kHz mono PCM extraction + `av<16` pin; eliminated Whisper `"You"` silence hallucination via RMS + `vad_filter=True`; fixed `/health` & `/health/ready`, CORS credentials, streaming 50 MB chunked upload + extension checks (`HTTP 415`), `fetch_all_videos` N+1 batching (`<= 6` queries), `TranslationService`/`RAGService` client leaks + untranslated cache bug, `/api/chat-with-video` missing-context guard, `FlashcardsSection.tsx` conditional `useEffect` hook error, `UploadCard.tsx` 50 MB mismatch, `App.tsx` refresh-during-processing recovery, and `.env.example` / `package.json` / `vercel.json` hygiene.
- **Remaining Blockers:**
  1. Live Groq API benchmark & real LLM output quality inspection (`GROQ_API_KEYS` missing).
  2. Live Supabase Auth, PostgreSQL RLS, and cross-user isolation run (`SUPABASE_URL` / keys missing).
  3. Live Render + Vercel cloud deployment E2E verification (`RENDER_API_KEY` / `VERCEL_TOKEN` missing).
  4. Single-process scope of `VideoJobManager` (`render.yaml` / `Procfile` run 1 Uvicorn worker).

---

## B. Video Processing Benchmarks

> **Important Label:** Full E2E (`Full Processing Time` with real Groq LLM + real Supabase DB writes) is **UNVERIFIED (BLOCKED on credentials)**. Columns below show **actual measured live YouTube caption ingestion** (`backend/benchmarks/run_benchmarks.py` -> [`benchmark_results.json`](../backend/benchmarks/results/benchmark_results.json)), kept strictly separate from **real local MP4 transcription** and **mocked-Groq harness tests**.

### 1. Real Live YouTube Pre-LLM Ingestion (No Mock)

| Source | Duration | Ingestion Time (Metadata) | Transcription Time (Captions) | Pre-LLM Time | Full Processing Time | Result |
|---|---:|---:|---:|---:|---:|---|
| YouTube `vkhPtpUiLd8` (Short, 13m) | `13:01` (`781s`) | `2.093s` | `3.534s` (`youtube-transcript-api`) | `5.634s` | UNVERIFIED (No Groq/DB keys) | Pre-LLM Passed (`1` chunk, `3,370` est. tokens) |
| YouTube `P-4pbFcERnk` (Medium, 30m) | `30:09` (`1809s`) | `1.721s` | `1.421s` (`youtube-transcript-api`) | `3.149s` | UNVERIFIED (No Groq/DB keys) | Pre-LLM Passed (`3` chunks, `8,936` est. tokens) |
| YouTube `HtSuA80QTyo` (Long, 53m) | `53:21` (`3201s`) | `2.240s` | `1.907s` (`youtube-transcript-api`) | `4.156s` | UNVERIFIED (No Groq/DB keys) | Pre-LLM Passed (`4` chunks, `11,782` est. tokens) |
| YouTube `cEvgcoyZvB4` (Long, 94m) | `1:34:22` (`5662s`) | `1.762s` | `4.220s` (`youtube-transcript-api`) | `5.997s` | UNVERIFIED (No Groq/DB keys) | Pre-LLM Passed (`6` chunks, `20,285` est. tokens) |
| YouTube `UuIEbpQms8o` (Extended, 120m) | `2:00:53` (`7253s`) | `7.266s` | `3.637s` (`youtube-transcript-api`) | `10.937s` | UNVERIFIED (No Groq/DB keys) | Pre-LLM Passed (`12` chunks, `40,284` est. tokens) |

*Baseline comparison on the exact same 5 videos before Phase 1 fixes:* Pre-LLM average dropped from `36.1948s` (`10.5503s` metadata + `25.6255s` captions) to **`5.9747s`** (`3.0163s` metadata + `2.9440s` captions + `0.002510s` chunking).

### 2. Real Local MP4 Upload Ingestion (`FFmpeg` + `faster-whisper-base`, ASGI w/ Mocked Groq)

| Source | Duration | Ingestion Time | Transcription Time | Pre-LLM Time | Full Processing Time | Result |
|---|---:|---:|---:|---:|---:|---|
| Local Spoken MP4 (`consensus_lecture.mp4`, ASGI + Mock Groq) | `~17s` | N/A | Real `faster-whisper-base` (>0s recorded in `performance.timings_s.transcription_s`) | Included | Mocked AI / In-Memory DB | Passed (`cache_hit=False`, User B hit cache `cache_hit=True`) |
| 15–120 min Uploaded MP4 | `15m–120m` | UNVERIFIED | UNVERIFIED | UNVERIFIED | UNVERIFIED | UNTESTED (No 15–120m real MP4 E2E run; 50 MB upload cap applies) |

### 3. Practical Duration Limits Derived from Code & Infrastructure

- **Uploaded MP4s:** Hard-capped at **`50 MB`** in [`main.py`](../backend/main.py) (`MAX_UPLOAD_BYTES`) and [`UploadCard.tsx`](../frontend/src/components/upload/UploadCard.tsx). At typical 480p/720p H.264 bitrates (`500–1500 kbps`), 50 MB holds roughly **4.5–13 minutes** unless heavily compressed audio-dominant video is used. CPU-only `faster-whisper-base` runs at observed `RTF 0.062–0.124` warm on speech.
- **YouTube Videos:** Metadata + caption extraction + chunking succeeded up to **`2:00:53` (`40,284` est. tokens, `12` chunks)**. Complete AI generation duration ceiling is governed by **Groq Free/Dev Tier TPM/RPM quotas** (`131K` / `6K–30K` TPM limits per key/model) and **Render HTTP request timeouts**, mitigated by `VideoJobManager` async polling (`/api/process-url-async`, `/api/video-status/{video_id}`) and per-chunk DB checkpointing.

---

## C. AI Token Usage

> **Important Label:** No live Groq credentials are configured (`GROQ_API_KEY=False`, `GROQ_API_KEYS=False`). Live Groq token usage (`api_response` usage metadata) is **UNVERIFIED**. Table values below are exclusively from **(a) Estimated pre-LLM transcript tokens** (`TokenManager.estimate_tokens`, word + CJK heuristic) and **(b) Mocked Groq Harness** (`openai/gpt-oss-20b` simulated responses).

| Video Test | Model | Input Tokens | Output Tokens | Total Tokens | LLM Requests | AI Processing Time | Evidence Type |
|---|---|---:|---:|---:|---:|---:|---|
| 5 Real YouTube Videos (`13m`–`120m`) | N/A | `16,931.4` avg est. (`40,284` max) | UNVERIFIED | UNVERIFIED | UNVERIFIED | UNVERIFIED | Estimated transcript tokens (`run_benchmarks.py`) |
| Harness Short (`360s`, 1 chunk) | `openai/gpt-oss-20b` *(mocked)* | `3,868` *(mocked)* | `660` *(mocked)* | `4,528` *(mocked)* | `3` | `0.003289s` *(mocked)* | Deterministic Mock Harness |
| Harness Medium (`1650s`, 4 chunks) | `openai/gpt-oss-20b` *(mocked)* | `15,510` *(mocked)* | `1,320` *(mocked)* | `16,830` *(mocked)* | `6` | `0.018059s` *(mocked)* | Deterministic Mock Harness |
| Harness Long (`5700s`, 13 chunks) | `openai/gpt-oss-20b` *(mocked)* | `50,699` *(mocked)* | `4,400` *(mocked)* | `55,099` *(mocked)* | `20` | `0.066363s` *(mocked)* | Deterministic Mock Harness |

*Note on double-counting & limits:* `perf_logger.py` increments retries only once on failure (`record.retries`) and skips adding retries on the eventual succeeding call. Every prompt stayed `<= 3,713` est. tokens (hard cap `4,000` per chunk, `5,500` per request).

---

## D. Transcription Benchmarks

### 1. Real Local FFmpeg + `faster-whisper-base` (`int8` CPU) Scaling Matrix

Measured on `2026-12-19` using synthesized spoken English (Windows SAPI TTS) encoded across `.mp4`, `.wav`, and `.mp3` at `16 kHz`–`48 kHz`.

| Media Profile | Media Duration | Cold Time | Warm Time | Real-Time Factor (Cold / Warm) | Word Count | Result |
|---|---:|---:|---:|---:|---:|---|
| `17s_mp4_16k_mono` (`155,523 B`) | `17s` | `4.567s` | `1.054s` | `0.2686` / `0.0620` | `35` | Passed (`[00:00]`–`[00:15]`) |
| `45s_mp4_44k_stereo` (`684,017 B`) | `45s` | `3.290s` | `4.495s` | `0.0731` / `0.0999` | `95` | Passed (`[00:00]`–`[00:42]`) |
| `90s_mp4_48k_stereo` (`1,350,995 B`) | `90s` | `11.090s` | `11.174s` | `0.1232` / `0.1242` | `190` | Passed (`[00:00]`–`[01:26]`) |
| `45s_wav_22k_mono` (`1,984,578 B`) | `45s` | `3.322s` | `2.662s` | `0.0738` / `0.0591` | `96` | Passed |
| `45s_mp3_44k_stereo` (`721,022 B`) | `45s` | `5.643s` | `2.147s` | `0.1254` / `0.0477` | `95` | Passed |
| Silent MP4 (`4–5s` `anullsrc`) | `4–5s` | N/A | N/A | N/A | `0` | Rejected (`HTTP 422`: audio track is silent) |
| Video-only MP4 (no audio stream) | `3s` | N/A | N/A | N/A | `0` | Rejected (`HTTP 422`: no audio stream) |
| Corrupt MP4 (truncated bytes) | `0s` | N/A | N/A | N/A | `0` | Rejected (`HTTP 422` + SSE `error`) |
| Unsupported `.txt` | N/A | N/A | N/A | N/A | `0` | Rejected (`HTTP 415 Unsupported Media Type`) |

### 2. YouTube Caption Verification (`LocalWhisperService`)

- `youtube-transcript-api==1.2.4` + `yt-dlp==2026.10.21` verified live on 5 benchmark videos (`2.9440s` avg captions) plus `aircAruvnKk` (`3,643` words in `11.210s` during final check).
- Verified via deterministic tests (`test_phase1_regressions.py`): English prioritized over non-English (`ar`), and unavailable captions return `None` (`is_fallback=False`) rather than synthesizing fake text.

---

## E. AI Output Quality

- **Live Groq Output Quality:** **UNVERIFIED** (no `GROQ_API_KEYS` configured — cannot inspect live Groq summaries, Q&A explanations, flashcards, or JSON schema reliability against live models).
- **Structural & Anti-Hallucination Protections Verified in Code & Deterministic Tests:**
  - `GroqOpenAIService.validate_llm_output` rejects generic/empty outputs, ensures chronological `chapter_timeline`, and validates Q&A/flashcard structure.
  - Recursive `_reduce_knowledge_hierarchically` ensures every chunk contributes to section reductions (`long` test: `13` chunks -> `5` section syntheses -> `final_summary` + bounded `qna_input`).
  - **Audited & Fixed in Final Pass:**
    - `/api/chat-with-video` previously synthesized a fake chunk (`"Detailed study content and concepts for video..."`) when DB transcript, chunks, and summary were all missing; now returns an explicit `"cannot answer without inventing details"` message (`sources: []`).
    - `/api/translate` previously cached unmodified English fallback summaries into `translations` when Groq keys failed/were absent; now only caches when translation actually succeeds (`translated: True`).
    - `RAGService.answer_question` and `TranslationService.translate_summary` now route through `RateLimitedGroqClient` with prompt token bounds (`<= 4,400–4,500` est. context tokens) and `await client.aclose()`.

---

## F. Security and Database

- **Live Supabase Testing:** **UNVERIFIED / BLOCKED** (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_ANON_KEY`, `DATABASE_URL` unset). `live_supabase_cross_user_caching` in [`verification_checks.json`](../backend/benchmarks/results/verification_checks.json) is explicitly **`UNTESTED`**.
- **Verified Locally via Deterministic Tests & Code/Schema Inspection:**
  - [`supabase_schema.sql`](../supabase_schema.sql): `quiz_attempts` & `chat_messages` RLS policies enforce `auth.uid() = user_id` (`USING` + `WITH CHECK`); composite indexes exist (`idx_chat_messages_user_video`, `idx_notes_user_video`, `idx_video_chunks_time`).
  - Multi-user ASGI + `_FakeSupabaseClient` isolation tests (`test_phase1_regressions.py` & `test_phase3_integration.py`) confirm:
    - Cross-user `403`/`401` rejections on forged `user_id` vs Bearer token and invalid tokens.
    - Cross-user cache reuse (`User A` then `User B`) shares read-only video summaries/chunks while returning `personal_note=""` and isolated `history`, `notes`, `quiz_attempts`, and `chat_messages`.
    - `delete_video_for_user` deletes only caller's links/private data when another user still references the video.
    - Batched `fetch_all_videos` executes `<= 6–7` `.table()` calls for `8` history videos instead of `1 + 5N` queries.

---

## G. Reliability and Performance

Measured via ASGI + mocked Groq + `_FakeSupabaseClient` (`test_phase2_ai_pipeline.py` & `test_phase3_integration.py`):

- **Concurrent In-Flight Deduplication:** 2 simultaneous `POST /api/process-url` requests (`dQw4w9WgXcQ`, 50 ms mocked Groq delay) triggered only **3 total Groq calls** (1 execution), `deduplicated_inflight=True` on request 2 (`0.186726s`), and **0 Groq calls** on warm cache hit (`0.000781s` HTTP wall).
- **Rate-Limit Rotation:** Simulated HTTP `429` (`retry-after: 5`) rotated immediately from `gsk_key_1` to `gsk_key_2` on primary model `openai/gpt-oss-20b` (`rate_limit_errors=1`, `retries=1`, `2` reused `AsyncOpenAI` clients across `3` calls).
- **Crash & Restart Checkpoint Recovery:** Both mid-run exception recovery (`test_partial_failure_checkpoints_chunks_and_recovers_without_reprocessing`) and simulated backend restart (`test_backend_restart_checkpoint_recovery_and_youtube_status_poll`) reused `chunks_reused=2` persisted chunks without re-invoking Groq, while `/api/video-status/restartVid1` accurately reported `processing` (`2` chunks done) before completion.
- **Single-Process Architecture Note:** `VideoJobManager` runs in-memory inside the single Uvicorn worker configured in [`render.yaml`](../render.yaml), [`Procfile`](../Procfile), and [`backend/Dockerfile`](../backend/Dockerfile). Cross-worker deduplication is unsupported without external locking.

---

## H. Frontend and Deployment

- **Fixed in Final Pass:**
  - [`FlashcardsSection.tsx`](../frontend/src/components/workspace/FlashcardsSection.tsx): Moved keyboard `useEffect` before early `if (!cards || cards.length === 0 || !currentCard) return null;` — resolving the React Rules of Hooks `oxlint` error cleanly.
  - [`UploadCard.tsx`](../frontend/src/components/upload/UploadCard.tsx): Fixed UI limit copy (`500MB` -> `50MB`) and added client-side extension + 50 MB size checks.
  - [`App.tsx`](../frontend/src/App.tsx) & [`aiService.ts`](../frontend/src/services/aiService.ts): Extracted `resumeYoutubeJobPolling` + persisted `readinstead_inflight_yt` so refreshing during an active YouTube job resumes status polling; cleared `readinstead_active_tab`, `readinstead_inflight_yt`, and deleted `readinstead_active_video_id` cleanly on sign-out/deletion.
- **Local Verification Results (Post-Final Edit):**
  - `pytest -v backend/tests`: **35/35 PASSED** in `7.77s`.
  - `python backend/benchmarks/verify_caching_and_accuracy.py`: **10/10 passed**, **1 `UNTESTED`** (`live_supabase_cross_user_caching`).
  - `npm run lint`: **PASSED** (exit `0`, **`0` errors**, `66` pre-existing non-blocking warnings).
  - `npm run build`: **PASSED** (`tsc -b && vite build`, `3347` modules, `index-CxOSpjVv.js`, built in `7.31s`, exit `0`).
  - Bundle Secret Scan (`frontend/dist/assets/*.js`): **`0` critical secret hits**.
  - Local `uvicorn main:app` TCP Process Check: Booted in `1.888s`, `/health` (`200`, `status="degraded"`, `ffmpeg_available=True`, `faster_whisper_available=True`), `/health/ready` (`503`), CORS preflight (`200`, `Access-Control-Allow-Origin: https://readinstead.vercel.app`, `Access-Control-Allow-Credentials: true`), `0` secret leaks across `10` log lines.
- **Hosted Cloud Deployment (Render + Vercel):** **BLOCKED / UNVERIFIED** (`RENDER_API_KEY`, `VERCEL_TOKEN`, `render`/`vercel` CLIs missing).
- **Interactive Browser E2E Journey (Sign-up/Sign-in/UI Clicks):** **UNVERIFIED** (static build/lint/backend integration verified; live headless browser click-through against hosted Supabase Auth & Render backend requires live credentials).

---

## I. Remaining Limitations

1. **Unverified Live Cloud Integrations (Critical Blocker):** Live Groq completions/quotas/JSON quality, live Supabase Auth/RLS/persistence across two accounts, and live Render + Vercel E2E deployments remain untested locally.
2. **Upload Size Limit (`50 MB`):** Restricts uploaded MP4s to short/medium or low-bitrate files (`~4.5–13 min` typical).
3. **Single-Worker Job Manager:** `VideoJobManager` assumes 1 backend worker process (`uvicorn main:app`); scaling horizontally requires Redis or DB advisory locks.
4. **Pre-existing Frontend Warnings:** `66` non-blocking `oxlint` warnings (unused imports/vars and `set-state-in-effect` / `exhaustive-deps` hints) remain outside errors.

---

## J. Resume-Ready Metrics (Strictly Evidence-Backed)

Every figure below traces directly to observed outputs in this repository (`run_benchmarks.py`, `bench_whisper_scaling.py`, `pytest -v backend/tests`, `npm run build`, `npm run lint`):

- **5.97 s avg pre-LLM ingestion across 13m–120m YouTube lectures (down from 36.19 s baseline; 6.1x speedup)** — measured across 5 real YouTube videos (`13:01` to `2:00:53`, up to `40,284` est. tokens / `12` chunks) with 5/5 temporal & semantic RAG routing checks passing ([`benchmark_results.json`](../backend/benchmarks/results/benchmark_results.json)). *(Live LLM synthesis excluded/untested here.)*
- **0.048x–0.124x warm real-time factor (`faster-whisper-base` + FFmpeg on CPU)** — measured on 17s–90s spoken `.mp4`, `.wav`, and `.mp3` inputs (`1.054s` on 17s MP4, `11.174s` on 90s MP4; 0% silence hallucinations after RMS + Silero VAD guard).
- **35/35 automated backend security, pipeline & integration tests passing (`7.77s`), 0 frontend lint errors, 0 bundle secret leaks** — covering RLS policy checks, strict multi-user isolation, `HARD_MAX_CHUNK_INPUT_TOKENS = 4000` chunk boundary guarantees, HTTP 429 key-first rotation, crash/restart chunk recovery, and real FFmpeg/Whisper MP4 error handling.
