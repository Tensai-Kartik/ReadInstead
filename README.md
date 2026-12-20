# ReadInstead — Learn More. Watch Less. ⚡

<p align="center">
  <img src="frontend/public/assets/logo.png" alt="ReadInstead Banner" width="180" />
</p>

<p align="center">
  <strong>Transform long YouTube courses, video lectures, and MP4 recordings into structured executive summaries, key takeaways, chapter timelines, active recall flashcards, and grounded Q&A.</strong>
</p>


---

## ✨ Features

- **📥 Flexible Multi-Source Ingestion**: Process YouTube URLs, uploaded MP4/audio files (up to 50 MB), or pasted transcripts (YouTube "Show transcript", `.vtt`/`.srt`, or plain text).
- **🚀 Token-Aware Hierarchical Pipeline**: Recursively summarizes dense transcripts of any length without token truncation or context loss.
- **⚡ Real-time SSE Progress Streaming**: Watch transcription, chunking, topic extraction, Q&A formulation, and RAG indexing progress live step-by-step.
- **💬 Grounded Video RAG Chat Assistant**: Chat directly with any processed video with verified timestamp citations that jump to exact moments in the playback.
- **🧠 Interactive Active Recall Quizzes**: Formats multiple-choice questions, true/false, fill-in-the-blanks, and short answers with immediate feedback and scoring.
- **📇 Smart Flashcards**: Digital flip-cards with spaced-repetition mastery status tracking (Learning, Mastered, New).
- **🌍 Multilingual Translation**: On-the-fly multi-language translation for international accessibility.
- **📝 Personal Study Notes Workspace**: Take custom Markdown notes alongside video playback and export comprehensive study guides in Markdown or JSON.
- **🔐 Supabase Authentication & Sync**: Seamless email auth, profile management, and database persistence.
- **🌓 Sleek Modern UI**: Premium dark/light themes with glassmorphic cards, dynamic charts, and responsive mobile drawers.

---

## 🛠️ Tech Stack

### Frontend
- **Framework**: React 19 + TypeScript + Vite
- **Styling**: Tailwind CSS, Framer Motion
- **Icons**: Lucide React
- **Charts**: Recharts (Study sessions & Duration trends)
- **Database / Auth Client**: `@supabase/supabase-js`

### Backend
- **Framework**: FastAPI + Uvicorn (Python 3.11+)
- **Ingestion & Media**: `youtube-transcript-api` (v1.x, English-prioritized), `yt-dlp`, mobile/embedded player API fallback, optional `SUPADATA_API_KEY` REST fallback & proxy/cookie support, `FFmpeg` / `ffprobe`
- **ASR (Speech-to-Text)**: Local `faster-whisper` (`base`, `int8` CPU) and Groq `whisper-large-v3-turbo` on cloud workers (`RENDER=true`), 50 MB upload cap
- **LLM Engine**: Groq OpenAI-compatible API (`openai/gpt-oss-20b`, `llama-3.3-70b-versatile`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`, `llama-3.1-8b-instant`)
- **Reliability & RAG**: `RateLimitedGroqClient` (per-key `429` cooldown, key-first rotation, client reuse), `TokenManager` (`HARD_MAX_CHUNK_INPUT_TOKENS = 4000`), recursive hierarchical synthesis, per-chunk DB checkpointing, single-process `VideoJobManager`, and hybrid temporal + semantic RAG chat
- **Database & Edge Proxy**: Supabase Auth & PostgreSQL (row-level security enforced via `auth.uid()`, batched queries, YouTube ID & SHA-256 caching), plus Vercel serverless `/api/backend` proxy & oversized JWT protection

---

## 📐 Architecture

```mermaid
graph TD
    A[YouTube URL / Uploaded Media / Pasted Transcript] --> B[FastAPI Backend + VideoJobManager]
    B --> C1[YouTube Captions: youtube-transcript-api / yt-dlp / Supadata]
    B --> C2[Media Audio: FFmpeg + faster-whisper / Groq Whisper]
    B --> C3[Pasted Text: Timestamp & VTT/SRT Normalizer]
    C1 --> D[TokenManager Smart Chunker <= 4,000 tokens]
    C2 --> D
    C3 --> D
    D --> E[RateLimitedGroqClient + Per-Key Cooldown Rotation]
    E --> F[Recursive Hierarchical Synthesis, Q&A & Flashcards]
    F --> G[(Supabase Auth & PostgreSQL + Checkpoints)]
    G --> H[Vite React Frontend + SSE & Polling Fallback]
    H --> I[Summary, Video Player, Quiz, Flashcards, Notes & RAG Chat]
```

---

## 🚀 Quick Start

### 1. Clone the repository
```bash
git clone https://github.com/Tensai-Kartik/ReadInstead.git
cd ReadInstead
```

### 2. Configure Environment Variables
- Copy `frontend/.env.example` to `frontend/.env`
- Copy `backend/.env.example` to `backend/.env`
- Fill in your Supabase credentials and Groq API keys.

### 3. Install & Start Development Servers

```bash
# Install frontend workspace dependencies
npm install --ignore-scripts

# Install backend dependencies (FFmpeg/ffprobe required in PATH for MP4 uploads)
pip install -r backend/requirements.txt
```

Start both frontend & backend concurrently from the project root:
```bash
npm run dev
```

Or run them individually in separate terminals:
```bash
# Terminal 1: Frontend (http://localhost:5173)
npm run frontend

# Terminal 2: Backend (http://localhost:8000)
npm run backend
```

---

## 🧪 Testing, Verification & Audit Reports

```bash
# Full backend unit, security, pipeline, and MP4 integration test suite
pytest -v backend/tests

# Zero-API local transcript, chunking, RAG, and DB cache benchmark (0 Groq calls)
cd backend && python benchmarks/run_local_zero_api_benchmark.py

# Frontend lint and production build
npm run lint
npm run build
```

- **[Local Performance Benchmark Report](backend/benchmark_results/benchmark_report.md)** & **[Resume Summary](backend/benchmark_results/benchmark_summary.md)**: Verified zero-API chunking (`102.97 ms` avg across `2.8m`–`60.1m` transcripts, `100%` within `4,000`-token cap), local CPU `faster-whisper-base` (`0.0219` warm RTF / `2.14 s` for `98s` audio), live SSE E2E (`32.36 s` fresh vs `1.32 s` cache hit, `10,495` provider-reported Groq tokens), and `44.53m` Supabase full-pipeline record.
- **[Final Audit & Cloud Benchmark Report](docs/FINAL_AUDIT_REPORT.md)**: Production-readiness audit, security/RLS verification, and multi-duration testing (`backend/benchmarks/run_benchmarks.py`, `backend/benchmarks/verify_caching_and_accuracy.py`).

---

## ☁️ Live Production Deployment

### 1. Deploy the Backend (Render / Railway / Fly.io / Docker)
The FastAPI backend runs the Python processing pipeline, Whisper transcription, Groq LLM requests, and Supabase queries as a **single Uvicorn worker** (matching in-memory `VideoJobManager` job deduplication).

#### Option A: Deploy on Render
1. Push this repository to GitHub.
2. In [Render Dashboard](https://dashboard.render.com), click **New + ➔ Web Service** and select your repository (`render.yaml` is included).
3. Configure:
   - **Root Directory**: `backend`
   - **Environment**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `uvicorn main:app --host 0.0.0.0 --port $PORT`
4. Add the backend environment variables (`GROQ_API_KEYS`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_ANON_KEY`, `DATABASE_URL`, `CORS_ALLOWED_ORIGINS`).
5. Verify `/health` (`200`) and `/health/ready` (`200` when DB + Groq are configured, `503` otherwise).

#### Option B: Deploy with Docker / Railway
A pre-configured [`backend/Dockerfile`](backend/Dockerfile) and [`backend/Procfile`](backend/Procfile) are included for container and PaaS deployments.

---

### 2. Deploy the Frontend (Vercel)
1. Import the repository into [Vercel](https://vercel.com) (`vercel.json` is pre-configured).
2. In **Project Settings ➔ Environment Variables**, add:
   - `VITE_SUPABASE_URL`: `https://your-project-id.supabase.co`
   - `VITE_SUPABASE_ANON_KEY`: `your-supabase-anon-key`
   - `VITE_BACKEND_URL`: Your live backend URL (e.g., `https://readinstead-backend.onrender.com`)
3. Click **Deploy**.

---

## 🔑 Environment Variables Reference

### Frontend (`frontend/.env`)
```env
VITE_SUPABASE_URL=https://your-project-id.supabase.co
VITE_SUPABASE_ANON_KEY=your-supabase-anon-key
VITE_BACKEND_URL=http://localhost:8000
```

### Backend (`backend/.env`)
```env
GROQ_API_KEYS=gsk_key1,gsk_key2
SUPABASE_URL=https://your-project-id.supabase.co
SUPABASE_SERVICE_ROLE_KEY=your-supabase-service-role-key
SUPABASE_ANON_KEY=your-supabase-anon-key
DATABASE_URL=postgresql://postgres.your-project-id:password@aws-0-region.pooler.supabase.com:6543/postgres
CORS_ALLOWED_ORIGINS=https://your-frontend.vercel.app,http://localhost:5173

# Optional: Cloud YouTube caption fallbacks (when cloud server IPs are blocked)
SUPADATA_API_KEY=sd_your_supadata_api_key
# YOUTUBE_PROXY_URL=http://user:pass@proxy-host:port
# WEBSHARE_PROXY_USERNAME=your-webshare-username
# WEBSHARE_PROXY_PASSWORD=your-webshare-password
# YOUTUBE_COOKIES_B64=base64-encoded-netscape-cookies-txt
```

---

## 📄 License

MIT License. Designed and engineered for high-performance learning.
