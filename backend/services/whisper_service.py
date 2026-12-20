import os
import re
import json
import html
import time
import base64
import shutil
import subprocess
import tempfile
import asyncio
import logging
import urllib.request
import urllib.parse
import urllib.error
import xml.etree.ElementTree as ET
from typing import Dict, Any, Optional, List

from services.perf_logger import get_current_tracker

logger = logging.getLogger("ReadInstead.WhisperService")

class LocalWhisperService:
    def __init__(self, model_size: str = "base"):
        self.model_size = model_size
        self._model = None
        self.last_metadata_metrics: Dict[str, Any] = {}
        self.last_transcript_metrics: Dict[str, Any] = {}

    @staticmethod
    def format_duration(seconds: int) -> str:
        seconds = max(0, int(seconds))
        mins, secs = divmod(seconds, 60)
        hrs, mins = divmod(mins, 60)
        if hrs > 0:
            return f"{hrs}:{mins:02d}:{secs:02d}"
        return f"{mins:02d}:{secs:02d}"

    def get_media_duration_seconds(self, file_path: str) -> int:
        """Resolves real duration in seconds for a local media file using ffprobe."""
        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin and file_path and os.path.exists(file_path):
            try:
                proc = subprocess.run(
                    [
                        ffprobe_bin,
                        "-v", "error",
                        "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1",
                        file_path,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    val = float(proc.stdout.strip())
                    if val > 0:
                        return max(1, int(round(val)))
            except Exception as e:
                logger.warning(f"ffprobe duration probe failed: {e}")
        return 0

    def _get_model(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
                # Initialize faster-whisper locally with int8 compute for high speed & low RAM
                self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
            except Exception as e:
                logger.warning(f"faster-whisper initialization failed: {e}")
                self._model = None
                self._model_init_error = str(e)
        return self._model

    def _extract_audio_pcm_via_ffmpeg(self, file_path: str) -> Any:
        """
        Extracts 16kHz mono float32 PCM audio from media files via FFmpeg.
        Bypasses faster-whisper/PyAV `av.open(..., metadata_errors="ignore")` incompatibilities
        and validates corrupted/audio-less containers cleanly.
        """
        import numpy as np

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return file_path

        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-nostdin",
                    "-v", "error",
                    "-threads", "0",
                    "-i", file_path,
                    "-vn",
                    "-ac", "1",
                    "-ar", "16000",
                    "-f", "f32le",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Audio extraction timed out while decoding uploaded media.") from exc

        if proc.returncode != 0:
            err_msg = proc.stderr.decode("utf-8", errors="ignore").strip() or "Unrecognized or corrupted media container"
            raise RuntimeError(f"Audio extraction failed: {err_msg}")

        if not proc.stdout or len(proc.stdout) < 4:
            raise RuntimeError("Uploaded media contains no extractable audio stream.")

        pcm = np.frombuffer(proc.stdout, dtype=np.float32).copy()
        rms = float(np.sqrt(np.mean(pcm * pcm))) if pcm.size else 0.0
        if rms < 1e-5:
            raise RuntimeError("No intelligible speech segments were detected: uploaded audio track is silent.")
        return pcm

    async def _transcribe_via_groq_whisper(self, file_path: str, groq_pool: Any) -> str:
        """
        Cloud-safe zero-RAM-overhead transcription using FFmpeg audio validation/compression
        + Groq hosted Whisper API (`whisper-large-v3-turbo`), avoiding 512MB Render OOM crashes.
        """
        t0 = time.perf_counter()
        tracker = get_current_tracker()
        loop = asyncio.get_event_loop()

        # First validate container & silence via lightweight FFmpeg PCM decode
        pcm = await loop.run_in_executor(None, self._extract_audio_pcm_via_ffmpeg, file_path)
        audio_dur_s = int(round(len(pcm) / 16000.0)) if hasattr(pcm, "__len__") and not isinstance(pcm, str) else self.get_media_duration_seconds(file_path)

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError("Audio transcription failed: ffmpeg binary is required for cloud audio compression.")

        # Compress to compact 16kHz mono 32kbps MP3 (<24MB Groq upload limit even for 90+ min audio)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp_mp3:
            mp3_path = tmp_mp3.name

        try:
            proc = await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    [
                        ffmpeg_bin, "-y", "-nostdin", "-v", "error",
                        "-i", file_path, "-vn", "-ac", "1", "-ar", "16000",
                        "-b:a", "32k", "-f", "mp3", mp3_path,
                    ],
                    capture_output=True,
                    timeout=300,
                ),
            )
            if proc.returncode != 0 or not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
                err = proc.stderr.decode("utf-8", errors="ignore").strip() or "MP3 compression failed"
                raise RuntimeError(f"Audio extraction failed: {err}")

            from openai import AsyncOpenAI
            keys = list(getattr(groq_pool, "keys", []) or [])
            if not keys:
                raise RuntimeError("No Groq API keys available for cloud audio transcription.")

            last_err = None
            transcription = None
            for _ in range(len(keys)):
                api_key = await groq_pool.get_next_key()
                if not api_key:
                    continue
                client = AsyncOpenAI(base_url="https://api.groq.com/openai/v1", api_key=api_key, timeout=120.0)
                try:
                    with open(mp3_path, "rb") as audio_fh:
                        transcription = await client.audio.transcriptions.create(
                            file=(os.path.basename(mp3_path), audio_fh),
                            model="whisper-large-v3-turbo",
                            response_format="verbose_json",
                        )
                    break
                except Exception as exc:
                    last_err = exc
                    logger.warning(f"Groq Whisper key attempt failed: {exc}")
                finally:
                    try:
                        await client.close()
                    except Exception:
                        pass

            if transcription is None:
                raise RuntimeError(f"Cloud Whisper transcription failed: {last_err}")

            segments = getattr(transcription, "segments", None)
            if segments is None and isinstance(transcription, dict):
                segments = transcription.get("segments")

            blocks = []
            last_end_s = audio_dur_s
            if segments:
                for seg in segments:
                    start_val = seg.get("start", 0) if isinstance(seg, dict) else getattr(seg, "start", 0)
                    end_val = seg.get("end", start_val) if isinstance(seg, dict) else getattr(seg, "end", start_val)
                    txt_val = seg.get("text", "") if isinstance(seg, dict) else getattr(seg, "text", "")
                    start_sec = max(0, int(start_val or 0))
                    last_end_s = max(last_end_s, int(end_val or start_sec))
                    clean_txt = str(txt_val).strip()
                    if clean_txt:
                        blocks.append(f"[{self.format_duration(start_sec)}] {clean_txt}")
            else:
                raw_txt = getattr(transcription, "text", "") if not isinstance(transcription, dict) else transcription.get("text", "")
                if raw_txt and str(raw_txt).strip():
                    blocks.append(f"[00:00] {str(raw_txt).strip()}")

            if not blocks:
                raise RuntimeError("No intelligible speech segments were detected in the uploaded audio file.")

            result = " ".join(blocks)
            elapsed = time.perf_counter() - t0
            wc = len(result.split())
            resolved_dur_s = max(audio_dur_s, last_end_s)
            self.last_transcript_metrics = {
                "source": "groq-whisper-large-v3-turbo",
                "is_fallback": False,
                "transcription_s": round(elapsed, 6),
                "audio_duration_s": resolved_dur_s,
                "word_count": wc,
            }
            if tracker:
                tracker.transcription_time_s += elapsed
                tracker.transcript_source = "groq-whisper-large-v3-turbo"
                tracker.transcript_is_fallback = False
                tracker.transcript_word_count = wc
                tracker.transcript_char_count = len(result)
                if resolved_dur_s > 0:
                    tracker.video_duration_seconds = resolved_dur_s
            return result
        finally:
            if os.path.exists(mp3_path):
                try:
                    os.remove(mp3_path)
                except OSError:
                    pass

    async def transcribe_audio_file(self, file_path: str, groq_pool: Optional[Any] = None) -> str:
        """
        Transcribes local audio/video file.
        - On memory-constrained cloud hosts (RENDER=true / USE_GROQ_WHISPER=true) with Groq keys,
          uses FFmpeg + Groq hosted `whisper-large-v3-turbo` (~0 MB ML RAM, avoids 512MB OOM).
        - Otherwise uses local FFmpeg + `faster-whisper`.
        """
        use_groq_whisper = bool(
            groq_pool
            and getattr(groq_pool, "keys", None)
            and (os.environ.get("RENDER") or os.environ.get("USE_GROQ_WHISPER", "").lower() in ("1", "true", "yes"))
        )
        if use_groq_whisper:
            return await self._transcribe_via_groq_whisper(file_path, groq_pool)

        t0 = time.perf_counter()
        tracker = get_current_tracker()
        model = self._get_model()
        if not model:
            elapsed = time.perf_counter() - t0
            err_detail = getattr(self, "_model_init_error", "faster-whisper is not installed or failed to initialize")
            self.last_transcript_metrics = {
                "source": "faster-whisper-unavailable",
                "is_fallback": False,
                "transcription_s": round(elapsed, 6),
                "word_count": 0,
                "error": err_detail,
            }
            if tracker:
                tracker.transcription_time_s += elapsed
                tracker.transcript_source = "faster-whisper-unavailable"
                tracker.transcript_is_fallback = False
            raise RuntimeError(f"Audio transcription unavailable: {err_detail}")

        try:
            loop = asyncio.get_event_loop()
            audio_input = await loop.run_in_executor(None, self._extract_audio_pcm_via_ffmpeg, file_path)

            def _run_transcribe():
                try:
                    return model.transcribe(audio_input, beam_size=5, vad_filter=True)
                except TypeError:
                    return model.transcribe(audio_input, beam_size=5)

            segments, info = await loop.run_in_executor(None, _run_transcribe)
            blocks = []
            last_end_s = 0
            for segment in segments:
                start_sec = int(segment.start)
                last_end_s = max(last_end_s, int(getattr(segment, "end", start_sec) or start_sec))
                ts = self.format_duration(start_sec)
                text = segment.text.strip()
                if text:
                    blocks.append(f"[{ts}] {text}")
            elapsed = time.perf_counter() - t0
            if not blocks:
                raise RuntimeError("No intelligible speech segments were detected in the uploaded audio file.")

            result = " ".join(blocks)
            wc = len(result.split())
            audio_dur = getattr(info, "duration", None)
            resolved_dur_s = int(round(float(audio_dur))) if audio_dur and float(audio_dur) > 0 else last_end_s
            self.last_transcript_metrics = {
                "source": f"faster-whisper-{self.model_size}",
                "is_fallback": False,
                "transcription_s": round(elapsed, 6),
                "audio_duration_s": resolved_dur_s,
                "word_count": wc,
            }
            if tracker:
                tracker.transcription_time_s += elapsed
                tracker.transcript_source = f"faster-whisper-{self.model_size}"
                tracker.transcript_is_fallback = False
                tracker.transcript_word_count = wc
                tracker.transcript_char_count = len(result)
                if resolved_dur_s > 0:
                    tracker.video_duration_seconds = resolved_dur_s
            return result
        except RuntimeError:
            raise
        except Exception as e:
            elapsed = time.perf_counter() - t0
            logger.error(f"Error during faster-whisper transcription: {e}")
            self.last_transcript_metrics = {
                "source": "faster-whisper-error",
                "is_fallback": False,
                "transcription_s": round(elapsed, 6),
                "word_count": 0,
                "error": str(e),
            }
            if tracker:
                tracker.transcription_time_s += elapsed
                tracker.transcript_source = "faster-whisper-error"
                tracker.transcript_is_fallback = False
            raise RuntimeError(f"Audio transcription failed: {e}") from e

    def _get_youtube_proxy_url(self) -> Optional[str]:
        direct = (os.environ.get("YOUTUBE_PROXY_URL") or os.environ.get("YTDLP_PROXY") or "").strip()
        if direct:
            return direct
        ws_user = os.environ.get("WEBSHARE_PROXY_USERNAME", "").strip()
        ws_pass = os.environ.get("WEBSHARE_PROXY_PASSWORD", "").strip()
        if ws_user and ws_pass:
            u = urllib.parse.quote(ws_user, safe="")
            p = urllib.parse.quote(ws_pass, safe="")
            return f"http://{u}-rotate:{p}@p.webshare.io:80"
        return None

    def _get_yta_proxy_config(self):
        try:
            from youtube_transcript_api.proxies import WebshareProxyConfig, GenericProxyConfig
        except ImportError:
            return None
        ws_user = os.environ.get("WEBSHARE_PROXY_USERNAME", "").strip()
        ws_pass = os.environ.get("WEBSHARE_PROXY_PASSWORD", "").strip()
        if ws_user and ws_pass:
            return WebshareProxyConfig(proxy_username=ws_user, proxy_password=ws_pass)
        direct = (os.environ.get("YOUTUBE_PROXY_URL") or os.environ.get("YTDLP_PROXY") or "").strip()
        if direct:
            return GenericProxyConfig(http_url=direct, https_url=direct)
        return None

    def _get_youtube_cookiefile(self) -> Optional[str]:
        cookie_path = os.environ.get("YOUTUBE_COOKIES_FILE", "").strip()
        if cookie_path and os.path.exists(cookie_path):
            return cookie_path
        b64_val = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
        if not b64_val:
            return None
        target = os.path.join(tempfile.gettempdir(), "readinstead_yt_cookies.txt")
        try:
            raw_bytes = base64.b64decode(b64_val)
            if raw_bytes:
                with open(target, "wb") as f:
                    f.write(raw_bytes)
                return target
        except Exception as e:
            logger.warning(f"Failed to decode YOUTUBE_COOKIES_B64: {e}")
        return None

    def _urlopen_request(self, req: urllib.request.Request, timeout: int = 8):
        proxy_url = self._get_youtube_proxy_url()
        if proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
            return opener.open(req, timeout=timeout)
        return urllib.request.urlopen(req, timeout=timeout)

    def _build_ytdlp_common_opts(self, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'ignore_no_formats_error': True,
            'retries': 0,
            'extractor_retries': 0,
            'socket_timeout': 5,
            'extractor_args': {
                'youtube': {
                    'player_client': ['android', 'web'],
                }
            },
        }
        proxy_url = self._get_youtube_proxy_url()
        if proxy_url:
            opts['proxy'] = proxy_url
        cookiefile = self._get_youtube_cookiefile()
        if cookiefile:
            opts['cookiefile'] = cookiefile
        if extra:
            opts.update(extra)
        return opts

    def _query_player_clients_sync(self, youtube_id: str) -> Optional[Dict[str, Any]]:
        """Queries YouTube's mobile/embedded player JSON endpoint for metadata and caption tracks."""
        clients = [
            (
                {
                    "clientName": "ANDROID",
                    "clientVersion": "20.10.38",
                    "androidSdkVersion": 34,
                    "hl": "en",
                    "gl": "US",
                },
                "com.google.android.youtube/20.10.38 (Linux; U; Android 14)",
            ),
            (
                {
                    "clientName": "TVHTML5_SIMPLY_EMBEDDED_PLAYER",
                    "clientVersion": "2.0",
                    "hl": "en",
                    "gl": "US",
                },
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            ),
        ]
        for client_ctx, ua in clients:
            try:
                body = json.dumps({
                    "context": {"client": client_ctx},
                    "videoId": youtube_id,
                }).encode("utf-8")
                req = urllib.request.Request(
                    "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                    data=body,
                    headers={"Content-Type": "application/json", "User-Agent": ua},
                    method="POST",
                )
                with self._urlopen_request(req, timeout=5) as resp:
                    if getattr(resp, "status", 200) != 200:
                        continue
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                vd = data.get("videoDetails") or {}
                caps = (
                    (data.get("captions") or {})
                    .get("playerCaptionsTracklistRenderer", {})
                    .get("captionTracks", [])
                )
                if vd.get("lengthSeconds") or vd.get("title") or caps:
                    return data
            except Exception as e:
                logger.debug(f"Player client {client_ctx['clientName']} note for {youtube_id}: {e}")
        return None

    def _extract_captions_from_player_data(self, player_data: Dict[str, Any]) -> Optional[str]:
        caps = (
            (player_data.get("captions") or {})
            .get("playerCaptionsTracklistRenderer", {})
            .get("captionTracks", [])
        )
        if not caps:
            return None

        def _track_rank(t: Dict[str, Any]):
            lang = str(t.get("languageCode") or "").lower()
            is_asr = str(t.get("kind") or "").lower() == "asr"
            is_en = 0 if lang == "en" else (1 if lang.startswith("en") else 2)
            return (is_en, 1 if is_asr else 0, lang)

        for track in sorted(caps, key=_track_rank):
            base_url = track.get("baseUrl")
            if not base_url:
                continue
            # Try json3 first, then XML timedtext
            try:
                sep = "&" if "?" in base_url else "?"
                req = urllib.request.Request(
                    f"{base_url}{sep}fmt=json3",
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                )
                with self._urlopen_request(req, timeout=8) as resp:
                    raw_text = resp.read().decode("utf-8", errors="ignore")
                if raw_text.lstrip().startswith("{"):
                    jdata = json.loads(raw_text)
                    blocks = []
                    for ev in jdata.get("events", []):
                        segs = ev.get("segs") or []
                        txt = "".join(str(s.get("utf8") or "") for s in segs).replace("\n", " ").strip()
                        if not txt:
                            continue
                        start_sec = int(float(ev.get("tStartMs", 0)) / 1000.0)
                        blocks.append(f"[{self.format_duration(start_sec)}] {html.unescape(txt)}")
                    res = " ".join(blocks)
                    if self.validate_transcript(res):
                        return res
            except Exception:
                pass

            try:
                req = urllib.request.Request(
                    base_url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                )
                with self._urlopen_request(req, timeout=8) as resp:
                    xml_text = resp.read().decode("utf-8", errors="ignore")
                if "<" in xml_text:
                    root = ET.fromstring(xml_text)
                    blocks = []
                    for elem in root.iter():
                        if elem.tag.endswith(("text", "p")):
                            txt = "".join(elem.itertext()).replace("\n", " ").strip()
                            if not txt:
                                continue
                            if "t" in elem.attrib:
                                start_sec = int(float(elem.attrib["t"]) / 1000.0)
                            else:
                                start_sec = int(float(elem.attrib.get("start", 0)))
                            blocks.append(f"[{self.format_duration(start_sec)}] {html.unescape(txt)}")
                    res = " ".join(blocks)
                    if self.validate_transcript(res):
                        return res
            except Exception:
                continue
        return None

    async def fetch_youtube_metadata(self, youtube_id: str) -> Dict[str, Any]:
        """Fetches real YouTube video title, channel, duration, description, and thumbnail."""
        t0 = time.perf_counter()
        tracker = get_current_tracker()
        default_meta = {
            "title": None,
            "channel": "YouTube Channel",
            "thumbnail_url": f"https://img.youtube.com/vi/{youtube_id}/maxresdefault.jpg" if youtube_id else "",
            "duration": None,
            "duration_seconds": 0,
            "description": ""
        }
        if not youtube_id:
            return default_meta

        loop = asyncio.get_event_loop()

        def _fetch_metadata_sync():
            res: Dict[str, Any] = {}
            # 1. YouTube oEmbed (fast title & author)
            try:
                url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={youtube_id}&format=json"
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'})
                with self._urlopen_request(req, timeout=6) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode('utf-8'))
                        if data.get("title"):
                            res["title"] = data.get("title")
                        if data.get("author_name"):
                            res["channel"] = data.get("author_name")
            except Exception as e:
                logger.debug(f"oEmbed fetch note for {youtube_id}: {e}")

            # 2. HTML Page Extraction (strict 6s timeout)
            try:
                url = f"https://www.youtube.com/watch?v={youtube_id}"
                req = urllib.request.Request(
                    url,
                    headers={
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
                        'Accept-Language': 'en-US,en;q=0.9',
                    }
                )
                with self._urlopen_request(req, timeout=6) as resp:
                    if resp.status == 200:
                        html_body = resp.read().decode('utf-8', errors='ignore')

                        title_match = re.search(r'<title>(.*?)(?: - YouTube)?</title>', html_body, re.IGNORECASE)
                        if title_match and not res.get("title"):
                            clean_t = title_match.group(1).replace(" - YouTube", "").strip()
                            if clean_t and clean_t.lower() != "youtube":
                                res["title"] = clean_t

                        channel_match = re.search(r'"author":"([^"]+)"', html_body)
                        if channel_match and not res.get("channel"):
                            res["channel"] = channel_match.group(1).strip()

                        desc_match = re.search(r'"shortDescription":"(.*?)"', html_body)
                        if desc_match:
                            try:
                                res["description"] = json.loads(f'"{desc_match.group(1)}"')
                            except Exception:
                                res["description"] = desc_match.group(1)

                        len_match = re.search(r'"lengthSeconds"\s*:\s*"(\d+)"', html_body)
                        dur_sec = None
                        if len_match:
                            dur_sec = int(len_match.group(1))
                        else:
                            dur_match = re.search(r'"approxDurationMs"\s*:\s*"(\d+)"', html_body)
                            if dur_match:
                                dur_sec = int(int(dur_match.group(1)) / 1000)
                            else:
                                meta_dur = re.search(r'<meta itemprop="duration" content="PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?"', html_body)
                                if meta_dur:
                                    h = int(meta_dur.group(1) or 0)
                                    m = int(meta_dur.group(2) or 0)
                                    s = int(meta_dur.group(3) or 0)
                                    dur_sec = h * 3600 + m * 60 + s

                        if dur_sec and dur_sec > 0:
                            res["duration_seconds"] = dur_sec
                            res["duration"] = self.format_duration(dur_sec)
            except Exception as e:
                logger.debug(f"HTML metadata extraction note for {youtube_id}: {e}")

            # 3. Mobile/embedded player JSON fallback before yt-dlp
            if not res.get("duration_seconds") or not res.get("title"):
                player_data = self._query_player_clients_sync(youtube_id)
                if player_data:
                    vd = player_data.get("videoDetails") or {}
                    if not res.get("title") and vd.get("title"):
                        res["title"] = str(vd["title"]).strip()
                    if not res.get("channel") and vd.get("author"):
                        res["channel"] = str(vd["author"]).strip()
                    if not res.get("description") and vd.get("shortDescription"):
                        res["description"] = str(vd["shortDescription"])
                    if not res.get("duration_seconds") and vd.get("lengthSeconds"):
                        try:
                            p_dur = int(vd["lengthSeconds"])
                            if p_dur > 0:
                                res["duration_seconds"] = p_dur
                                res["duration"] = self.format_duration(p_dur)
                        except (TypeError, ValueError):
                            pass

            # 4. Reliable yt-dlp fallback if HTML/player API did not yield duration or title
            if not res.get("duration_seconds") or not res.get("title"):
                try:
                    import yt_dlp
                    ydl_opts = self._build_ytdlp_common_opts()
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(f"https://www.youtube.com/watch?v={youtube_id}", download=False)
                    if info:
                        if not res.get("title") and info.get("title"):
                            res["title"] = info.get("title")
                        if not res.get("channel") and (info.get("channel") or info.get("uploader")):
                            res["channel"] = info.get("channel") or info.get("uploader")
                        if not res.get("thumbnail_url") and info.get("thumbnail"):
                            res["thumbnail_url"] = info.get("thumbnail")
                        if not res.get("description") and info.get("description"):
                            res["description"] = info.get("description")
                        ydl_dur = info.get("duration")
                        if not res.get("duration_seconds") and ydl_dur and int(ydl_dur) > 0:
                            dur_sec = int(ydl_dur)
                            res["duration_seconds"] = dur_sec
                            res["duration"] = self.format_duration(dur_sec)
                except Exception as e:
                    logger.warning(f"yt-dlp metadata fallback note for {youtube_id}: {e}")

            return res

        extracted = await loop.run_in_executor(None, _fetch_metadata_sync)
        default_meta.update({k: v for k, v in extracted.items() if v is not None and v != ""})
        if not default_meta.get("title"):
            default_meta["title"] = f"YouTube Video ({youtube_id})"
        elapsed = time.perf_counter() - t0
        dur_resolved = bool(default_meta.get("duration_seconds") and int(default_meta["duration_seconds"]) > 0)
        self.last_metadata_metrics = {
            "metadata_s": round(elapsed, 6),
            "duration_resolved": dur_resolved,
            "duration_seconds": int(default_meta.get("duration_seconds") or 0),
        }
        if tracker:
            tracker.metadata_time_s += elapsed
            tracker.video_duration_seconds = int(default_meta.get("duration_seconds") or 0)
        return default_meta

    def validate_transcript(self, transcript: str) -> bool:
        """Enforces minimum length and word count to ensure a real transcript is present."""
        if not transcript or not isinstance(transcript, str):
            return False
        cleaned = transcript.strip()
        words = cleaned.split()
        if len(cleaned) < 80 or len(words) < 15:
            return False
        return True

    def _fetch_youtube_transcript_api_sync(self, youtube_id: str) -> Optional[str]:
        """Layer 1: Fetch transcript using youtube-transcript-api (v1.x & v0.6.x) with strict English priority."""
        try:
            from youtube_transcript_api import YouTubeTranscriptApi

            preferred_en = ['en', 'en-US', 'en-GB', 'en-AU', 'en-CA', 'en-IN']

            def format_segments(raw_segments) -> str:
                blocks = []
                for item in raw_segments:
                    txt = item.get('text') if isinstance(item, dict) else getattr(item, 'text', str(item))
                    if not txt or not str(txt).strip():
                        continue
                    start_sec = int(float(item.get('start', 0))) if isinstance(item, dict) else int(float(getattr(item, 'start', 0)))
                    ts = self.format_duration(start_sec)
                    clean_line = str(txt).replace("\n", " ").strip()
                    blocks.append(f"[{ts}] {clean_line}")
                return " ".join(blocks)

            proxy_config = self._get_yta_proxy_config()

            def _make_yta_client():
                if proxy_config is not None:
                    try:
                        return YouTubeTranscriptApi(proxy_config=proxy_config)
                    except TypeError:
                        return YouTubeTranscriptApi()
                return YouTubeTranscriptApi()

            # 1. Obtain TranscriptList (supports both youtube-transcript-api >= 1.0 and 0.6.x)
            t_list = None
            try:
                api = _make_yta_client()
                if hasattr(api, 'list'):
                    t_list = api.list(youtube_id)
            except Exception as e:
                logger.debug(f"YouTubeTranscriptApi().list failed for {youtube_id}: {e}")

            if not t_list and hasattr(YouTubeTranscriptApi, 'list_transcripts'):
                try:
                    t_list = YouTubeTranscriptApi.list_transcripts(youtube_id)
                except Exception as e:
                    logger.debug(f"YouTubeTranscriptApi.list_transcripts failed for {youtube_id}: {e}")

            if t_list:
                # Priority A: Manually created English transcript
                if hasattr(t_list, 'find_manually_created_transcript'):
                    try:
                        t_obj = t_list.find_manually_created_transcript(preferred_en)
                        res = format_segments(t_obj.fetch())
                        if self.validate_transcript(res):
                            return res.strip()
                    except Exception:
                        pass

                # Priority B: Any English transcript (including auto-generated)
                if hasattr(t_list, 'find_transcript'):
                    try:
                        t_obj = t_list.find_transcript(preferred_en)
                        res = format_segments(t_obj.fetch())
                        if self.validate_transcript(res):
                            return res.strip()
                    except Exception:
                        pass

                # Priority C: Any track whose language_code starts with 'en'
                tracks = list(t_list)
                for t in tracks:
                    lang_code = str(getattr(t, 'language_code', '') or '').lower()
                    if lang_code.startswith('en'):
                        try:
                            res = format_segments(t.fetch())
                            if self.validate_transcript(res):
                                return res.strip()
                        except Exception:
                            continue

                # Priority D: Translate a translatable track to English
                for t in tracks:
                    if getattr(t, 'is_translatable', False):
                        try:
                            res = format_segments(t.translate('en').fetch())
                            if self.validate_transcript(res):
                                return res.strip()
                        except Exception:
                            continue

                # Priority E: Original / remaining tracks
                for t in tracks:
                    try:
                        res = format_segments(t.fetch())
                        if self.validate_transcript(res):
                            return res.strip()
                    except Exception:
                        continue

            # Direct fetch fallback (v1.x instance .fetch or v0.6.x .get_transcript)
            try:
                api = _make_yta_client()
                if hasattr(api, 'fetch'):
                    raw_data = api.fetch(youtube_id, languages=preferred_en)
                    res = format_segments(raw_data)
                    if self.validate_transcript(res):
                        return res.strip()
            except Exception:
                pass

            if hasattr(YouTubeTranscriptApi, 'get_transcript'):
                try:
                    raw_data = YouTubeTranscriptApi.get_transcript(youtube_id, languages=preferred_en)
                    res = format_segments(raw_data)
                    if self.validate_transcript(res):
                        return res.strip()
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"youtube-transcript-api note for {youtube_id}: {e}")
        return None

    def _fetch_ytdlp_subtitles_sync(self, youtube_id: str) -> Optional[str]:
        """Layer 2: Extract subtitles using yt-dlp or mobile player API without downloading media."""
        try:
            import yt_dlp
            with tempfile.TemporaryDirectory() as tmpdir:
                ydl_opts = self._build_ytdlp_common_opts({
                    'writeautomaticsub': True,
                    'writesubtitles': True,
                    'subtitleslangs': ['en', 'en-US', 'en-GB'],
                    'subtitlesformat': 'vtt/srt/best',
                    'outtmpl': os.path.join(tmpdir, 'sub'),
                })
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([f"https://www.youtube.com/watch?v={youtube_id}"])

                sub_files = []
                for root_dir, _, files in os.walk(tmpdir):
                    for fname in files:
                        if fname.endswith(('.vtt', '.srt')):
                            sub_files.append(os.path.join(root_dir, fname))

                # Prefer English files first
                sub_files.sort(key=lambda p: (0 if '.en' in os.path.basename(p).lower() else 1, os.path.basename(p)))

                for fpath in sub_files:
                    with open(fpath, 'r', encoding='utf-8', errors='ignore') as f:
                        lines = f.readlines()

                    blocks = []
                    current_ts = "00:00"
                    last_line = None
                    for line in lines:
                        line_clean = line.strip()
                        ts_match = re.search(r'(\d{1,2}:)?(\d{2}):(\d{2})[\.,]\d+', line_clean)
                        if ts_match:
                            h = ts_match.group(1) or ""
                            m = ts_match.group(2)
                            s = ts_match.group(3)
                            current_ts = f"{h}{m}:{s}" if h else f"{m}:{s}"
                        elif (
                            line_clean
                            and not line_clean.startswith(('WEBVTT', 'Kind:', 'Language:', 'NOTE', '-->'))
                            and not line_clean.isdigit()
                        ):
                            clean_text = re.sub(r'<[^>]+>', '', line_clean).strip()
                            if clean_text and clean_text != last_line:
                                blocks.append(f"[{current_ts}] {clean_text}")
                                last_line = clean_text

                    if blocks:
                        res = " ".join(blocks)
                        if self.validate_transcript(res):
                            return res
        except Exception as e:
            logger.debug(f"yt-dlp subtitle extraction note for {youtube_id}: {e}")

        # Mobile/embedded player JSON fallback if yt-dlp could not extract subtitles
        try:
            player_data = self._query_player_clients_sync(youtube_id)
            if player_data:
                res = self._extract_captions_from_player_data(player_data)
                if res and self.validate_transcript(res):
                    return res
        except Exception as e:
            logger.debug(f"Player API subtitle extraction note for {youtube_id}: {e}")
        return None

    def _parse_timestamp_token(self, ts_token: str) -> int:
        parts = [int(p) for p in ts_token.strip().split(":") if p.isdigit()]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        return 0

    def normalize_pasted_transcript(self, raw_text: str) -> tuple[str, int]:
        """
        Normalizes user-pasted transcripts (YouTube 'Show transcript' copy-paste,
        VTT/SRT captions, [MM:SS] blocks, or plain prose) into [MM:SS] blocks
        and computes the resolved/estimated duration in seconds.
        """
        text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            return "", 0

        lines = text.split("\n")
        blocks: List[str] = []
        pending_ts: Optional[int] = None
        last_line: Optional[str] = None
        max_ts = 0

        vtt_arrow_re = re.compile(r'^(?:\d{1,2}:)?(\d{1,2}:\d{2})[\.,]\d+\s*-->')
        standalone_ts_re = re.compile(r'^\[?((?:\d{1,2}:)?\d{1,2}:\d{2})\]?$')
        inline_ts_re = re.compile(r'^\[?((?:\d{1,2}:)?\d{1,2}:\d{2})\]?\s+(.+)$')

        for raw_line in lines:
            line = re.sub(r'<[^>]+>', '', raw_line).strip()
            if not line or line.startswith(('WEBVTT', 'Kind:', 'Language:', 'NOTE')):
                continue
            if line.isdigit():
                continue

            vtt_match = vtt_arrow_re.match(line)
            if vtt_match:
                pending_ts = self._parse_timestamp_token(line.split("-->")[0].split(".")[0].split(",")[0])
                max_ts = max(max_ts, pending_ts)
                continue

            s_match = standalone_ts_re.match(line)
            if s_match:
                pending_ts = self._parse_timestamp_token(s_match.group(1))
                max_ts = max(max_ts, pending_ts)
                continue

            i_match = inline_ts_re.match(line)
            if i_match:
                ts_sec = self._parse_timestamp_token(i_match.group(1))
                max_ts = max(max_ts, ts_sec)
                body = i_match.group(2).strip()
                if body and body != last_line:
                    blocks.append(f"[{self.format_duration(ts_sec)}] {body}")
                    last_line = body
                pending_ts = None
                continue

            if pending_ts is not None:
                if line != last_line:
                    blocks.append(f"[{self.format_duration(pending_ts)}] {line}")
                    last_line = line
                pending_ts = None
            elif line != last_line:
                if blocks:
                    blocks.append(line)
                else:
                    blocks.append(f"[00:00] {line}")
                last_line = line

        if max_ts > 0 and blocks:
            normalized = " ".join(blocks)
            return normalized, max_ts + 15

        # Plain prose without timestamps: assign speaking-pace timestamps (~150 WPM)
        flat_words = re.sub(r'\[(?:\d{1,2}:)?\d{1,2}:\d{2}\]', '', " ".join(blocks) if blocks else text).split()
        if not flat_words:
            return "", 0
        chunk_words = 40
        paced_blocks: List[str] = []
        est_dur = max(30, int(round(len(flat_words) / 2.5)))
        for idx in range(0, len(flat_words), chunk_words):
            sec = int(round((idx / max(1, len(flat_words))) * est_dur))
            seg = " ".join(flat_words[idx:idx + chunk_words])
            paced_blocks.append(f"[{self.format_duration(sec)}] {seg}")
        return " ".join(paced_blocks), est_dur

    def _fetch_supadata_transcript_sync(self, youtube_id: str) -> Optional[str]:
        """Layer 3 (optional): Fetch YouTube transcript via Supadata REST API when SUPADATA_API_KEY is set."""
        api_key = os.environ.get("SUPADATA_API_KEY", "").strip()
        if not api_key or not youtube_id:
            return None

        headers = {
            "x-api-key": api_key,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }

        def _parse_supadata_payload(payload: Dict[str, Any]) -> Optional[str]:
            content = payload.get("content")
            if isinstance(content, list):
                blocks = []
                for seg in content:
                    txt = str(seg.get("text") or "").replace("\n", " ").strip()
                    if not txt:
                        continue
                    offset_ms = float(seg.get("offset") or 0)
                    ts_sec = max(0, int(offset_ms / 1000.0))
                    blocks.append(f"[{self.format_duration(ts_sec)}] {html.unescape(txt)}")
                joined = " ".join(blocks)
                return joined if self.validate_transcript(joined) else None
            if isinstance(content, str) and content.strip():
                normalized, _ = self.normalize_pasted_transcript(content)
                return normalized if self.validate_transcript(normalized) else None
            return None

        def _query_endpoint(endpoint: str) -> Optional[str]:
            req = urllib.request.Request(endpoint, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                status_code = getattr(resp, "status", 200)
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))

            if status_code == 202 and data.get("jobId"):
                job_id = urllib.parse.quote(str(data["jobId"]), safe="")
                for _ in range(20):
                    time.sleep(2.0)
                    poll_req = urllib.request.Request(
                        f"https://api.supadata.ai/v1/transcript/{job_id}",
                        headers=headers,
                    )
                    with urllib.request.urlopen(poll_req, timeout=12) as poll_resp:
                        poll_data = json.loads(poll_resp.read().decode("utf-8", errors="ignore"))
                    if poll_data.get("status") == "completed" or poll_data.get("content"):
                        data = poll_data
                        break
                    if poll_data.get("status") == "failed":
                        return None

            return _parse_supadata_payload(data)

        target_url = urllib.parse.quote(f"https://www.youtube.com/watch?v={youtube_id}", safe="")
        candidates = [
            f"https://api.supadata.ai/v1/transcript?url={target_url}&lang=en",
            f"https://api.supadata.ai/v1/transcript?url={target_url}",
        ]
        for idx, endpoint in enumerate(candidates):
            try:
                res = _query_endpoint(endpoint)
                if res:
                    return res
            except urllib.error.HTTPError as he:
                logger.warning(f"Supadata attempt {idx + 1} HTTP {he.code} for {youtube_id}")
                if he.code in (401, 402, 403, 429):
                    break
            except Exception as e:
                logger.warning(f"Supadata attempt {idx + 1} failed for {youtube_id}: {type(e).__name__}: {e}")
        return None

    async def fetch_youtube_transcript(self, youtube_id: str) -> Optional[str]:
        """
        Retrieves real timestamped transcript [MM:SS] for a YouTube video.
        Uses verified working caption extraction layers:
        1. youtube-transcript-api (v1.x / v0.6.x, English-prioritized)
        2. yt-dlp / mobile player API extractor (English-prioritized)
        3. Optional Supadata REST API fallback (when SUPADATA_API_KEY is configured)
        Never fabricates synthetic fallback transcripts.
        """
        if not youtube_id:
            return None

        t_total_start = time.perf_counter()
        tracker = get_current_tracker()
        loop = asyncio.get_event_loop()
        source = None
        transcript_text = None
        attempts_log: List[Dict[str, Any]] = []

        # 1. youtube-transcript-api
        t0 = time.perf_counter()
        try:
            res = await loop.run_in_executor(None, self._fetch_youtube_transcript_api_sync, youtube_id)
            ok = bool(res and self.validate_transcript(res))
            attempts_log.append({"layer": "youtube-transcript-api", "duration_s": round(time.perf_counter() - t0, 6), "success": ok})
            if ok:
                transcript_text = res
                source = "youtube-transcript-api"
        except Exception as e:
            attempts_log.append({"layer": "youtube-transcript-api", "duration_s": round(time.perf_counter() - t0, 6), "success": False, "error": type(e).__name__})
            logger.debug(f"youtube-transcript-api attempt note: {e}")

        # 2. yt-dlp Subtitle Extraction
        if not transcript_text:
            t0 = time.perf_counter()
            try:
                res = await loop.run_in_executor(None, self._fetch_ytdlp_subtitles_sync, youtube_id)
                ok = bool(res and self.validate_transcript(res))
                attempts_log.append({"layer": "yt-dlp Subtitles", "duration_s": round(time.perf_counter() - t0, 6), "success": ok})
                if ok:
                    transcript_text = res
                    source = "yt-dlp Subtitles"
            except Exception as e:
                attempts_log.append({"layer": "yt-dlp Subtitles", "duration_s": round(time.perf_counter() - t0, 6), "success": False, "error": type(e).__name__})
                logger.debug(f"yt-dlp subtitle attempt note: {e}")

        # 3. Optional Third-Party Transcript API Fallback (Supadata)
        if not transcript_text and os.environ.get("SUPADATA_API_KEY", "").strip():
            t0 = time.perf_counter()
            try:
                res = await loop.run_in_executor(None, self._fetch_supadata_transcript_sync, youtube_id)
                ok = bool(res and self.validate_transcript(res))
                attempts_log.append({"layer": "supadata-transcript-api", "duration_s": round(time.perf_counter() - t0, 6), "success": ok})
                if ok:
                    transcript_text = res
                    source = "supadata-transcript-api"
            except Exception as e:
                attempts_log.append({"layer": "supadata-transcript-api", "duration_s": round(time.perf_counter() - t0, 6), "success": False, "error": type(e).__name__})
                logger.debug(f"supadata attempt note: {e}")

        total_elapsed = time.perf_counter() - t_total_start
        valid = bool(transcript_text and self.validate_transcript(transcript_text))
        word_count = len(transcript_text.split()) if transcript_text else 0
        self.last_transcript_metrics = {
            "source": source or "unavailable",
            "is_fallback": False,
            "transcription_s": round(total_elapsed, 6),
            "word_count": word_count,
            "char_count": len(transcript_text) if transcript_text else 0,
            "attempts": attempts_log,
        }
        if tracker:
            tracker.transcription_time_s += total_elapsed
            tracker.transcript_source = source or "unavailable"
            tracker.transcript_is_fallback = False
            tracker.transcript_word_count = word_count
            tracker.transcript_char_count = len(transcript_text) if transcript_text else 0
            tracker.transcript_attempts = attempts_log

        if valid:
            logger.info(f"[TRANSCRIPT LOG] SUCCESS for '{youtube_id}' | Source: {source} | Words: {word_count} | Time: {total_elapsed:.3f}s")
            return transcript_text

        logger.warning(f"[TRANSCRIPT LOG] FAILED for '{youtube_id}' | No real captions available after {total_elapsed:.3f}s")
        return None
