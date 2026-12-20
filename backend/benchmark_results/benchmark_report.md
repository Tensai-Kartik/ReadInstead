# ReadInstead — Local Performance Benchmark & Metrics Report

**Date (UTC):** 2026-12-20  
**Environment:** Local development (`Backend: http://127.0.0.1:8000`, `Frontend: http://localhost:5173`, Supabase Cloud PostgreSQL connected, Groq API pool with 2 active keys, local `faster-whisper-base` CPU, `tiktoken cl100k_base`).  
**Scope & Honesty Policy:** Zero-API measurements, local `faster-whisper` benchmarks, live local Groq/SSE measurements, and pre-existing Supabase completed records are separated strictly below. No timings or token counts are fabricated or extrapolated.

---

## 1. Summary Benchmark Table

| Metric | Measured value | Test conditions |
|---|---:|---|
| Longest successfully tested video (full pipeline, pre-existing Supabase record) | **44.53 min** (`2,672s`) | `YeYl-s7KAFM` (`10,973` words, `15` LLM chunks, `63` RAG chunks, `9` Q, `12` flashcards; processed end-to-end via Render + Supadata) |
| Longest freshly processed video (this local live run) | **8.93 min** (`536s`) | `Kas0tIxDvrg` (`1,637` words, `1` chunk; local FastAPI + Groq) |
| Longest locally ingested & chunked video (zero-API) | **60.10 min** (`3,606s`) | `kqtD5dpn9C8` (`11,482` words, `6` chunks, `300.92 ms`; LLM not invoked) |
| Transcription time (`faster-whisper-base`, local CPU) | **3.785 s** cold / **2.144 s** warm | `98s` (`1.63 min`) spoken English MP4 (`bench_speech_30s.mp4`, `0` API calls) |
| Transcription real-time factor (RTF) | **0.0386** cold / **0.0219** warm | `98s` (`1.63 min`) local MP4 (`1.31 s/min` warm, `2.32 s/min` cold) |
| Average transcript processing time (normalize + LLM + RAG chunking) | **102.97 ms** (`0.103 s`) | Local zero-API benchmark across `10` real transcripts (`2.83m`–`60.10m`) |
| Average chunk size | **2,810.8 tokens** (repo est.) | Actual `TokenManager` chunking across `10` fixtures (`max = 3,499 <= 4,000`) |
| Chunks generated | **1–15 chunks** | `1` chunk (`8.93m`), `6` chunks (`60.10m`), `15` chunks (`44.53m`) |
| LLM input tokens (fresh video) | **5,198 tokens** | Provider-reported Groq `usage.prompt_tokens` (`Kas0tIxDvrg`, `8.93m`) |
| LLM output tokens (fresh video) | **5,297 tokens** | Provider-reported Groq `usage.completion_tokens` (`Kas0tIxDvrg`, `8.93m`) |
| Total processing time (fresh SSE pipeline) | **32.359 s** client / **31.020 s** server | Cache miss, `Kas0tIxDvrg` (`8.93m`), includes captions + AI + DB persistence |
| Cached result retrieval (Supabase DB hit) | **1,388.64 ms** avg (`1,066.59–1,103.68 ms` warm) | Zero-API DB payload fetch across `4` cached videos (`2.83m`–`44.53m`); **1,320.21 ms** live SSE cache hit (`Kas0tIxDvrg`) |
| API calls per fresh video | **7 requests** (`3` succeeded, `4` retries) | Actual Groq requests on `Kas0tIxDvrg` (`1` chunk; retries caused by model config—see Section 5) |
| Successful end-to-end jobs | **1/1** live local SSE (`+ 1/1` live RAG chat, `+ 1/1` cache hit SSE) | Local benchmark run completed without failure; backend unit/integration suite verified separately |

---

## 2. Reusable Benchmark Dataset & Zero-API Results (`0` External API Calls)

Script: `python benchmarks/run_local_zero_api_benchmark.py` (from `backend/`).  
Raw output: `backend/benchmark_results/zero_api_results.json` & `backend/benchmark_results/benchmark_videos.csv`.

| Video ID | Duration | Source / Acquisition | Words | Est. Tokens (`TokenManager`) | Exact Tokens (`cl100k_base`) | LLM Chunks | Avg / Max Chunk Tokens | Transcript Proc. (ms) | Timestamp Coverage OK | RAG Chunks |
|---|---:|---|---:|---:|---:|---:|---|---:|---:|---:|
| `EEqf1vxt49w` | 2.83m | Supabase cached | 429 | 2,315 | 2,421 | 1 | 2,315.0 / 2,315 | 5.30 | True | 3 |
| `Kas0tIxDvrg` | 8.93m | `youtube-transcript-api` (once) | 1,637 | 2,575 | 2,402 | 1 | 2,575.0 / 2,575 | 18.13 | True | 9 |
| `Gv9_4yMHFhI` | 12.75m | `youtube-transcript-api` (once) | 1,839 | 4,202 | 2,756 | 2 | 2,139.5 / 3,498 | 16.75 | True | 10 |
| `vkhPtpUiLd8` | 13.02m | `youtube-transcript-api` (once) | 2,054 | 3,557 | 3,588 | 2 | 1,820.5 / 3,498 | 55.04 | True | 12 |
| `aircAruvnKk` | 18.67m | `youtube-transcript-api` (once) | 3,643 | 5,755 | 5,247 | 2 | 2,916.0 / 3,480 | 49.37 | True | 20 |
| `xnpXDFvn_JA` | 21.43m | Supabase cached | 4,085 | 6,636 | 7,198 | 2 | 3,354.5 / 3,499 | 126.63 | True | 23 |
| `xUFDefoXE5Y` | 30.43m | Supabase cached | 8,354 | 36,780 | 39,490 | 11 | 3,400.1 / 3,499 | 124.05 | True | 47 |
| `YeYl-s7KAFM` | 44.53m | Supabase cached | 10,973 | 49,514 | 53,099 | 15 | 3,349.9 / 3,495 | 157.78 | True | 63 |
| `HtSuA80QTyo` | 53.35m | `youtube-transcript-api` (once) | 7,958 | 12,436 | 13,645 | 4 | 3,165.2 / 3,496 | 175.76 | True | 44 |
| `kqtD5dpn9C8` | 60.10m | `youtube-transcript-api` (once) | 11,482 | 18,029 | 20,436 | 6 | 3,072.3 / 3,499 | 300.92 | True | 64 |

- **Chunk budget compliance:** `100%` of chunks across all 10 videos stayed strictly within `HARD_MAX_CHUNK_INPUT_TOKENS = 4000` (observed ceiling: `3,499` tokens).
- **Timestamp & RAG sequence verification:** `100%` of fixtures passed monotonic non-decreasing timestamp preservation (`beginning`, `middle`, `ending` covered) and chronological RAG chunk ordering (`sequence_number = 0..N-1`).

---

## 3. Caching & RAG Retrieval Measurements

| Scenario | Identifier | Cache Hit | Lookup + Payload / RAG Time | External LLM / Transcription Calls |
|---|---|---:|---:|---:|
| DB Cache Hit (cold TLS) | `EEqf1vxt49w` (2.83m) | Yes | 2,286.26 ms (DB RAG query: 221.73 ms) | 0 / 0 |
| DB Cache Hit (warm) | `xnpXDFvn_JA` (21.43m) | Yes | 1,098.02 ms (DB RAG query: 224.17 ms) | 0 / 0 |
| DB Cache Hit (warm) | `xUFDefoXE5Y` (30.43m) | Yes | 1,066.59 ms (DB RAG query: 365.87 ms) | 0 / 0 |
| DB Cache Hit (warm) | `YeYl-s7KAFM` (44.53m) | Yes | 1,103.68 ms (DB RAG query: 500.67 ms) | 0 / 0 |
| DB Cache Miss Lookup | `nonexistent_benchmark_miss_999` | No | 214.50 ms | 0 / 0 |
| Live SSE Cache Hit (`POST /api/process-url-stream`) | `Kas0tIxDvrg` (8.93m) | Yes | **1,320.21 ms** client (**1,154.63 ms** backend) | 0 / 0 |
| Refresh Retrieval (`GET /api/video-status/{id}`) | `Kas0tIxDvrg` | Yes | 1,073.69 ms | 0 / 0 |
| Fresh SSE Processing (cache miss) | `Kas0tIxDvrg` (8.93m) | No | **32,359 ms** (**31,019.9 ms** backend) | 7 Groq / 1 YouTube caption |

- **Cache Speedup (Live SSE):** `32.359s` fresh vs `1.320s` cache hit (**24.5x faster**, **0** Groq calls).
- **Cache Identity:** Normalized YouTube ID (`videos.youtube_id`), SHA-256 hash (`videos.file_hash`) for uploaded MP4s and `tr_<sha256>` for pasted transcripts, and `pipeline_version == "v2_hierarchical"`. Reused payloads remain shared while `history`, `notes`, `quiz_attempts`, and `chat_messages` are user-scoped.

---

## 4. Minimal Live API & Transcription Breakdown

### A. Live Local `faster-whisper` Transcription (`bench_speech_30s.mp4`, `98s`, `0` API calls)
- **Media probe (`ffprobe`):** `30.86 ms`
- **Cold run (incl. model load):** `3.785 s` (`RTF = 0.0386`, `2.32 s/min` audio)
- **Warm run:** `2.144 s` (`RTF = 0.0219`, `1.31 s/min` audio)
- **Transcript accuracy:** `95` words, `644` chars, `[00:00]`–`[01:28]` segment timestamps cleanly aligned with source speech.

### B. Live Local End-to-End Pipeline (`Kas0tIxDvrg`, `8.93 min` = `536s`, `1,637` words, `1` chunk)
- **Stage timings (`PerformanceTracker`):**
  - Metadata retrieval: `2.405 s`
  - Caption extraction (`youtube-transcript-api`): `1.389 s`
  - Token-aware chunking: `0.019 s`
  - AI chunk extraction (`chunk_0`): `8.077 s`
  - AI final synthesis (`final_summary`): `2.180 s`
  - AI Q&A & flashcards (`qna_flashcards`): `9.520 s`
  - AI total: `19.797 s`
  - Database operations (cache check `0.753 s` + save `2.905 s` + RAG chunk write `0.255 s`): `3.913 s`
  - **Backend total:** `31.020 s` | **Client SSE wall time (`complete` event):** `32.359 s`
- **Actual Groq API calls (`benchmark_api_usage.csv`):**
  1. `chunk_0` (`openai/gpt-oss-20b`, `key_1/2`): `2.344 s` — `BadRequestError` (retry)
  2. `chunk_0` (`llama-3.3-70b-versatile`, `key_2/2`): `0.355 s` — `NotFoundError` (retry)
  3. `chunk_0` (`openai/gpt-oss-120b`, `key_1/2`): `3.209 s` — `2,768` in / `1,000` out (`3,768` total, `api_response`)
  4. `final_summary` (`openai/gpt-oss-20b`, `key_2/2`): `2.180 s` — `968` in / `1,520` out (`2,488` total, `api_response`)
  5. `qna_flashcards` (`openai/gpt-oss-20b`, `key_1/2`): `3.630 s` — `BadRequestError` (retry)
  6. `qna_flashcards` (`llama-3.3-70b-versatile`, `key_2/2`): `0.081 s` — `NotFoundError` (retry)
  7. `qna_flashcards` (`openai/gpt-oss-120b`, `key_1/2`): `4.134 s` — `1,462` in / `2,777` out (`4,239` total, `api_response`)
  - **Pipeline totals:** **`5,198` input**, **`5,297` output**, **`10,495` total tokens**, **`7` API calls** (`3` succeeded, `4` retries, `0` HTTP 429s).
- **Live RAG Chat (`POST /api/chat-with-video`):** `2.622 s`, `HTTP 200`, `model_used: openai/gpt-oss-20b`, grounded response citing `[04:07-04:27]`, `[05:10-05:30]`, `[07:49-07:57]` *(token usage not exposed in `/api/chat-with-video` response JSON — marked unavailable)*.
- **Total API requests consumed across the entire benchmark session:** `8` Groq requests (`7` pipeline + `1` RAG chat) + `1` Groq `/v1/models` check + `6` one-time YouTube fixture caption fetches (`youtube-transcript-api`).

---

## 5. Maximum Supported Duration & Bottleneck Analysis

1. **Longest duration successfully tested end-to-end:**
   - **Pre-existing Supabase completed record:** **44.53 minutes** (`YeYl-s7KAFM`, `10,973` words, `15` chunks, `63` RAG chunks, `9` Q, `12` flashcards).
   - **Fresh live local SSE run:** **8.93 minutes** (`Kas0tIxDvrg`, `32.359 s`).
   - **Zero-API ingestion & chunking verified up to:** **60.10 minutes** (`kqtD5dpn9C8`, `11,482` words, `6` chunks).
2. **Calculated / Architectural Limits (Not Full-Pipeline Stress-Tested at >45m):**
   - **Upload file limit:** `50 MB` enforced in both frontend (`UploadCard.tsx`) and backend (`main.py`); Render free tier uses Groq `whisper-large-v3-turbo` (`25 MB` audio upload limit per request).
   - **Token & Context Limit:** Chunking caps every request input at `HARD_MAX_CHUNK_INPUT_TOKENS = 4000` and recursive synthesis reduces summaries below `MAX_SYNTHESIS_INPUT_TOKENS = 3200`. Thus, duration is bounded by Groq free-tier rate/daily token quotas (`TPD`/`TPM`) rather than a single prompt context window.
   - **Confounding Live Latency Finding:** Inspection of `GROQ_MODELS` showed this Groq account enables `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`, and `whisper-large-v3-turbo`, whereas `llama-3.3-70b-versatile` returns `NotFoundError`, and `openai/gpt-oss-20b` hits `BadRequestError` (`json_validate_failed`) when `extract_chunk_knowledge` caps completion at `1,000` tokens. Ordering enabled models cleanly and raising `extract_chunk_knowledge` `max_completion_tokens` would reduce that `7`-request run to `3` requests (~`6.4 s` saved).
   - **What could not be measured cleanly:** Full LLM generation on the 53m/60m videos was intentionally omitted per minimal API budget; RAG chat per-request token count is not surfaced by `/api/chat-with-video`.
