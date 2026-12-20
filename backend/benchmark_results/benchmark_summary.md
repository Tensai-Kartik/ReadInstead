# ReadInstead — Resume-Ready Verified Performance Summary

All metrics below trace directly to raw logs in `backend/benchmark_results/` (`benchmark_results.json`, `benchmark_videos.csv`, `benchmark_api_usage.csv`). Zero values are fabricated or interpolated.

## Verified Metrics Safe for Resume Use

1. **Zero-API Transcript Chunking & Normalization Pipeline**
   - Processes **2.83–60.10 minute** lecture transcripts (`429`–`11,482` words; up to `53,099` tokens) in **102.97 ms** average (**300.92 ms** at 60.10 minutes) while keeping **100%** of LLM chunks under the `4,000`-token hard cap (observed avg **2,810.8 tokens**, max **3,499 tokens**) with monotonic `[MM:SS]` timestamp preservation.

2. **Local Speech-to-Text (`faster-whisper-base` on CPU)**
   - Transcribed a `98s` spoken English MP4 in **2.144 s** warm (**3.785 s** cold including model load), achieving a **0.0219 real-time factor** (**1.31 s per minute of audio**, ~45x real-time) with zero external transcription API cost.

3. **End-to-End Video Summarization & Active-Recall Pipeline**
   - Processed an uncached **8.93-minute** (`536s`, `1,637`-word) YouTube lecture end-to-end via SSE in **32.36 s** (`31.02 s` backend) using **5,198** input and **5,297** output Groq tokens (`10,495` total provider-reported tokens across `7` requests including retries), producing executive summary, TL;DR, `5` takeaways, `8` concepts, `5` timestamped chapters, `13` Q&A items, and `6` flashcards.
   - Longest completed full-pipeline video verified in Supabase storage: **44.53 minutes** (`YeYl-s7KAFM`, `10,973` words, `15` hierarchical chunks, `63` RAG chunks).

4. **Caching & Grounded RAG Retrieval**
   - Reduced live SSE response time on repeat requests from **32.36 s** to **1.32 s** (**24.5x speedup**) with **0** Groq or transcription API calls; mean Supabase DB cache payload retrieval across `4` cached videos (`2.83m`–`44.53m`) measured **1.39 s** (`1.07–1.10 s` warm), and DB-backed RAG retrieval averaged **328.1 ms** (live RAG chat answered with verbatim timestamped citations in **2.62 s**).
