import { ProcessedVideo, ProcessingStep, RAGChatMessage, RAGSource, TranscriptSubmission } from '../types';
import { extractYouTubeId } from '../lib/utils';
import { getApiUrl, getBackendUrl, isBackendConfigured, isLiveProduction } from '../lib/config';
import { wakeUpRenderBackend } from './backendHealth';
import { isSupabaseConfigured, healOversizedJwtIfNeeded } from '../lib/supabase';

/**
 * Performs fetch against the configured backend URL and, on live deployments,
 * automatically falls back to Vercel's serverless proxy (/api/backend?path=...)
 * if direct cross-origin HTTP/2 connections to Render are reset by Chrome/network.
 */
async function fetchWithProxyFallback(path: string, init?: RequestInit): Promise<Response> {
  const cleanPath = path.startsWith('/') ? path : `/${path}`;
  const directUrl = getApiUrl(cleanPath);
  try {
    return await fetch(directUrl, init);
  } catch (err) {
    if (isLiveProduction() && directUrl !== cleanPath) {
      return await fetch(`/api/backend?path=${encodeURIComponent(cleanPath)}`, init);
    }
    throw err;
  }
}

async function getAuthHeaders(): Promise<Record<string, string>> {
  if (!isSupabaseConfigured()) return {};
  try {
    const token = await healOversizedJwtIfNeeded();
    if (token) {
      return { Authorization: `Bearer ${token}` };
    }
  } catch {}
  return {};
}

async function pollVideoStatusUntilComplete(
  youtubeId: string,
  steps: ProcessingStep[],
  onProgress?: (steps: ProcessingStep[], overallPercentage: number) => void,
  userId?: string,
  maxAttempts: number = 15
): Promise<any | null> {
  const authHeaders = await getAuthHeaders();
  const path = `/api/video-status/${encodeURIComponent(youtubeId)}`;
  const statusUrl = userId ? `${path}?user_id=${encodeURIComponent(userId)}` : path;
  steps[4].status = 'in_progress';
  steps[4].description = 'Checking backend processing status...';
  if (onProgress) onProgress([...steps], 72);

  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    await new Promise((r) => setTimeout(r, attempt === 0 ? 500 : 2500));
    try {
      const pollRes = await fetchWithProxyFallback(statusUrl, { headers: { ...authHeaders } });
      if (!pollRes.ok) continue;
      const pollJson = await pollRes.json();
      if (pollJson.status === 'completed' && pollJson.payload) {
        steps.forEach((s) => (s.status = 'completed'));
        if (onProgress) onProgress([...steps], 100);
        return pollJson.payload;
      }
      if (pollJson.status === 'failed') {
        throw new Error(pollJson.error || 'Background video processing failed.');
      }
      if (typeof pollJson.completed_chunks === 'number' && pollJson.total_chunks > 0) {
        const pct = Math.min(92, 60 + Math.round((pollJson.completed_chunks / pollJson.total_chunks) * 30));
        steps[4].description = `Resuming chunk processing (${pollJson.completed_chunks}/${pollJson.total_chunks})...`;
        if (onProgress) onProgress([...steps], pct);
      }
    } catch (pollErr: any) {
      if (pollErr?.message?.includes('Background video processing failed')) {
        throw pollErr;
      }
    }
  }
  return null;
}

function normalizeProcessedPayload(
  finalData: any,
  fallbackVideoId: string,
  fallbackTitle: string,
  youtubeUrl: string,
  userId?: string
): ProcessedVideo {
  const questionsWithDefaults = (finalData.questions || []).map((q: any, i: number) => ({
    id: q.id || `q_${i}_${Date.now()}`,
    video_id: finalData.video?.id || fallbackVideoId,
    question_text: q.question_text || q.question || '',
    question_type: q.question_type || 'MCQs',
    difficulty: q.difficulty || 'Medium',
    options: Array.isArray(q.options) && q.options.length > 0 ? q.options : ['True', 'False'],
    correct_answer: q.correct_answer || (q.options ? q.options[0] : 'True'),
    explanation: q.explanation || 'See relevant video section for conceptual grounding.',
    start_seconds: q.start_seconds !== undefined ? q.start_seconds : (q.seconds !== undefined ? q.seconds : 0),
    end_seconds: q.end_seconds,
    timestamp: q.timestamp || '00:00',
  }));

  const flashcardsWithDefaults = (finalData.flashcards || []).map((f: any, i: number) => ({
    id: f.id || `fc_${i}_${Date.now()}`,
    video_id: finalData.video?.id || fallbackVideoId,
    front: f.front || f.term || 'Concept Key',
    back: f.back || f.definition || 'Detailed explanation',
    mastery_level: 'new' as const,
    start_seconds: f.start_seconds !== undefined ? f.start_seconds : (f.seconds !== undefined ? f.seconds : 0),
    end_seconds: f.end_seconds,
    timestamp: f.timestamp || '00:00',
  }));

  const normalizedTimeline = (finalData.summary?.chapter_timeline || []).map((chap: any) => ({
    time: chap.time || chap.timestamp || '00:00',
    seconds: chap.seconds !== undefined ? chap.seconds : 0,
    title: chap.title || 'Chapter Section',
    description: chap.description || chap.notes || '',
  }));

  const finalSummary = {
    executive_summary: finalData.summary?.executive_summary || '',
    tldr: finalData.summary?.tldr || '',
    detailed_notes: finalData.summary?.detailed_notes || [],
    key_takeaways: finalData.summary?.key_takeaways || [],
    important_concepts: finalData.summary?.important_concepts || [],
    chapter_timeline: normalizedTimeline,
  };

  return {
    id: finalData.video?.id || fallbackVideoId,
    user_id: userId,
    title: finalData.video?.title || fallbackTitle,
    youtube_url: youtubeUrl,
    embed_url: finalData.video?.embed_url || '',
    duration: finalData.video?.duration || '00:00',
    duration_seconds: finalData.video?.duration_seconds || 0,
    channel: finalData.video?.channel || 'Educational Masterclass',
    thumbnail_url: finalData.video?.thumbnail_url || 'https://images.unsplash.com/photo-1516321318423-f06f85e504b3?w=800&auto=format&fit=crop&q=60',
    processed_at: finalData.video?.processed_at || new Date().toISOString(),
    summary: finalSummary,
    original_summary: JSON.parse(JSON.stringify(finalSummary)),
    translations: {},
    questions: questionsWithDefaults,
    flashcards: flashcardsWithDefaults,
    personal_note: finalData.video?.personal_note || '',
    completion_percentage: finalData.video?.completion_percentage || 0,
  };
}

export async function resumeYoutubeJobPolling(
  youtubeId: string,
  youtubeUrl: string,
  onProgress?: (steps: ProcessingStep[], overallPercentage: number) => void,
  userId?: string
): Promise<ProcessedVideo | null> {
  const steps: ProcessingStep[] = JSON.parse(JSON.stringify(INITIAL_PROCESSING_STEPS));
  for (let i = 0; i < 4; i++) steps[i].status = 'completed';
  const payload = await pollVideoStatusUntilComplete(youtubeId, steps, onProgress, userId, 24);
  if (!payload) return null;
  return normalizeProcessedPayload(payload, youtubeId, 'Educational Video', youtubeUrl, userId);
}

export const INITIAL_PROCESSING_STEPS: ProcessingStep[] = [
  { id: 1, label: 'Downloading Video', description: 'Retrieving media payload & metadata', status: 'pending' },
  { id: 2, label: 'Extracting Audio', description: 'Resolving audio & subtitle caption streams', status: 'pending' },
  { id: 3, label: 'Generating Transcript', description: 'Whisper speech acoustic tokenization', status: 'pending' },
  { id: 4, label: 'Preparing Transcript', description: 'Token-aware smart chunking (~3,500 tokens/chunk)', status: 'pending' },
  { id: 5, label: 'Processing Video Sections', description: 'Hierarchical chunk extraction & synthesis', status: 'pending' },
  { id: 6, label: 'Creating Questions', description: 'Formulating grounded multi-level Q&A', status: 'pending' },
  { id: 7, label: 'Creating Flashcards', description: 'Building active recall flashcards', status: 'pending' },
  { id: 8, label: 'Saving Results', description: 'Indexing into knowledge base & RAG store', status: 'pending' },
];

export async function processVideoPipeline(
  urlOrFile: string | File | TranscriptSubmission,
  onProgress?: (steps: ProcessingStep[], overallPercentage: number) => void,
  userId?: string
): Promise<ProcessedVideo> {
  const steps: ProcessingStep[] = JSON.parse(JSON.stringify(INITIAL_PROCESSING_STEPS));
  const fileInput: File | null = urlOrFile instanceof File ? urlOrFile : null;
  const transcriptInput: TranscriptSubmission | null =
    !fileInput && typeof urlOrFile === 'object' && urlOrFile !== null && 'transcript' in urlOrFile
      ? urlOrFile
      : null;
  const urlInput: string = typeof urlOrFile === 'string' ? urlOrFile : '';

  const isFile = Boolean(fileInput);
  const urlOrTitle: string = fileInput
    ? fileInput.name
    : transcriptInput
      ? (transcriptInput.title?.trim() || 'Pasted Transcript Study Guide')
      : urlInput;
  const isUrl = Boolean(urlInput) && (urlInput.startsWith('http://') || urlInput.startsWith('https://'));
  const youtubeId = isUrl
    ? extractYouTubeId(urlInput)
    : transcriptInput?.youtubeUrl
      ? extractYouTubeId(transcriptInput.youtubeUrl)
      : null;
  const videoId = youtubeId || `upload_${Date.now()}`;
  const videoTitle = transcriptInput
    ? urlOrTitle
    : isUrl
      ? (urlInput.includes('watch') ? 'Educational Video' : 'AI & Video Lecture')
      : urlOrTitle.replace(/\.[^/.]+$/, "");

  // Update initial step state
  steps[0].status = 'in_progress';
  if (onProgress) onProgress([...steps], 5);

  const streamPath = fileInput
    ? '/api/process-file-stream'
    : transcriptInput
      ? '/api/process-transcript-stream'
      : '/api/process-url-stream';

  let response: Response | undefined;
  const authHeaders = await getAuthHeaders();

  const sendDirectStreamRequest = async (): Promise<Response> => {
    const streamUrl = getApiUrl(streamPath);
    if (fileInput) {
      const formData = new FormData();
      formData.append('file', fileInput);
      if (userId) formData.append('user_id', userId);
      return await fetch(streamUrl, {
        method: 'POST',
        headers: { ...authHeaders },
        body: formData,
      });
    }
    if (transcriptInput) {
      return await fetch(streamUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders },
        body: JSON.stringify({
          transcript: transcriptInput.transcript,
          title: transcriptInput.title || undefined,
          youtube_url: transcriptInput.youtubeUrl || undefined,
          user_id: userId,
        }),
      });
    }
    return await fetch(streamUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders },
      body: JSON.stringify({
        url: urlInput,
        user_id: userId,
      }),
    });
  };

  try {
    response = await sendDirectStreamRequest();
  } catch (netErr: any) {
    const activeBackendUrl = getBackendUrl();
    const configured = isBackendConfigured();

    // If Render Free Tier is asleep/waking (ERR_CONNECTION_CLOSED / Failed to fetch),
    // wait for /health to come online (up to 60s) via direct or /api/backend proxy and retry.
    if (configured && activeBackendUrl) {
      steps[0].description = 'Waking up Render backend server (may take 30–50s on free tier)...';
      if (onProgress) onProgress([...steps], 5);

      const wakeRes = await wakeUpRenderBackend(activeBackendUrl, (_attempt, _max, statusText) => {
        steps[0].description = statusText;
        if (onProgress) onProgress([...steps], 5);
      });

      if (wakeRes.success) {
        try {
          response = await sendDirectStreamRequest();
        } catch {}
      }
    }

    // Fallback for YouTube URLs if direct Chrome->Render HTTP/2 fails:
    // use Vercel /api/backend serverless proxy -> /api/process-url-async + /api/video-status polling
    if (!response && !isFile && isUrl && youtubeId && configured) {
      try {
        await new Promise((r) => setTimeout(r, 1000));
        const asyncRes = await fetchWithProxyFallback('/api/process-url-async', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...authHeaders },
          body: JSON.stringify({ url: urlOrTitle, user_id: userId }),
        });
        if (asyncRes.ok) {
          const asyncJson = await asyncRes.json();
          if (asyncJson.status === 'completed' && asyncJson.payload) {
            steps.forEach((s) => (s.status = 'completed'));
            if (onProgress) onProgress([...steps], 100);
            return normalizeProcessedPayload(asyncJson.payload, videoId, videoTitle, urlOrTitle, userId);
          }
          const polled = await pollVideoStatusUntilComplete(youtubeId, steps, onProgress, userId, 30);
          if (polled) {
            return normalizeProcessedPayload(polled, videoId, videoTitle, urlOrTitle, userId);
          }
        }
      } catch {}
    }

    // Fallback for pasted transcripts over Vercel serverless proxy
    if (!response && transcriptInput && isLiveProduction()) {
      try {
        const proxyTranscriptRes = await fetchWithProxyFallback('/api/process-transcript', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...authHeaders },
          body: JSON.stringify({
            transcript: transcriptInput.transcript,
            title: transcriptInput.title || undefined,
            youtube_url: transcriptInput.youtubeUrl || undefined,
            user_id: userId,
          }),
        });
        if (proxyTranscriptRes.ok) {
          const jsonPayload = await proxyTranscriptRes.json();
          steps.forEach((s) => (s.status = 'completed'));
          if (onProgress) onProgress([...steps], 100);
          return normalizeProcessedPayload(jsonPayload, videoId, videoTitle, transcriptInput.youtubeUrl || '', userId);
        }
      } catch {}
    }

    // Fallback for small uploaded files (<= 4MB) over Vercel serverless proxy
    if (!response && fileInput && fileInput.size <= 4 * 1024 * 1024 && isLiveProduction()) {
      try {
        const formData = new FormData();
        formData.append('file', fileInput);
        if (userId) formData.append('user_id', userId);
        const proxyFileRes = await fetch('/api/backend?path=%2Fapi%2Fprocess-file', {
          method: 'POST',
          headers: { ...authHeaders },
          body: formData,
        });
        if (proxyFileRes.ok) {
          const jsonPayload = await proxyFileRes.json();
          steps.forEach((s) => (s.status = 'completed'));
          if (onProgress) onProgress([...steps], 100);
          return normalizeProcessedPayload(jsonPayload, videoId, videoTitle, '', userId);
        }
      } catch {}
    }

    if (!response) {
      const isConnRefused =
        netErr.message?.includes('Failed to fetch') ||
        netErr.message?.includes('NetworkError') ||
        netErr.name === 'TypeError';
      const isLive = isLiveProduction();

      let errorMsg: string;
      if (isLive && !configured) {
        errorMsg = `Live Backend Not Connected: Please click 'Connect Backend' in the top header or sidebar to configure your Render backend URL (e.g. https://your-service.onrender.com).`;
      } else if (isLive && isConnRefused) {
        errorMsg = `Render Backend Sleeping or Unreachable (${activeBackendUrl}): On Render's free tier, servers sleep after 15 minutes of inactivity. Please wait 30 seconds for the instance to wake up or check your Backend Status in the header.`;
      } else if (isConnRefused) {
        errorMsg = `Backend Offline: Could not connect to ${activeBackendUrl || 'http://localhost:8000'}. Please start your FastAPI server (npm run backend).`;
      } else {
        errorMsg = `Connection error: ${netErr.message || 'Unable to connect to ReadInstead backend server.'}`;
      }

      steps[0].status = 'error';
      steps[0].description = errorMsg;
      if (onProgress) onProgress([...steps], 0);
      throw new Error(errorMsg);
    }
  }

  if (!response.ok) {
    let errorDetail = `Failed to process video (HTTP ${response.status})`;
    try {
      const errJson = await response.json();
      if (errJson?.detail) errorDetail = errJson.detail;
    } catch {}
    steps[0].status = 'error';
    if (onProgress) onProgress([...steps], 0);
    throw new Error(errorDetail);
  }

  // Parse Server-Sent Events stream in real-time
  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error('Streaming response body is unavailable.');
  }

  const decoder = new TextDecoder();
  let buffer = '';
  let finalData: any = null;
  let explicitBackendError = false;
  let streamProgressed = false;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split('\n\n');
      buffer = blocks.pop() || '';

      for (const block of blocks) {
        const cleanBlock = block.trim();
        if (!cleanBlock.startsWith('data: ')) continue;

        const rawJson = cleanBlock.slice(6).trim();
        if (!rawJson) continue;

        let event: any;
        try {
          event = JSON.parse(rawJson);
        } catch (jsonErr) {
          console.warn('Failed to parse SSE JSON block:', jsonErr);
          continue;
        }

        if (event.type === 'progress') {
          streamProgressed = true;
          const stepIndex = steps.findIndex((s) => s.id === event.step_id);
          if (stepIndex !== -1) {
            if (event.status === 'in_progress' || event.status === 'completed') {
              for (let prev = 0; prev < stepIndex; prev++) {
                steps[prev].status = 'completed';
              }
            }
            steps[stepIndex].status = event.status || 'in_progress';
            if (event.message) {
              steps[stepIndex].description = event.message;
            }
          }
          if (onProgress && typeof event.progress === 'number') {
            onProgress([...steps], event.progress);
          }
        } else if (event.type === 'complete') {
          finalData = event.payload || event.data || event.result || event;
          steps.forEach((s) => (s.status = 'completed'));
          if (onProgress) onProgress([...steps], 100);
        } else if (event.type === 'error') {
          explicitBackendError = true;
          const stepIndex = steps.findIndex((s) => s.id === event.step_id);
          if (stepIndex !== -1) {
            steps[stepIndex].status = 'error';
            steps[stepIndex].description = event.message || 'Processing step failed';
          }
          if (onProgress) onProgress([...steps], 0);
          throw new Error(event.message || 'An error occurred during video processing pipeline.');
        }
      }
    }
  } catch (streamErr: any) {
    if (!explicitBackendError && !isFile && youtubeId && streamProgressed) {
      finalData = await pollVideoStatusUntilComplete(youtubeId, steps, onProgress, userId, 15);
    }

    if (!finalData) {
      steps.forEach((s) => {
        if (s.status === 'in_progress') {
          s.status = 'error';
          s.description = streamErr.message || 'Stream processing disconnected';
        }
      });
      if (onProgress) onProgress([...steps], 0);
      throw streamErr;
    }
  }

  if (finalData) {
    return normalizeProcessedPayload(finalData, videoId, videoTitle, isUrl ? urlOrTitle : '', userId);
  }

  throw new Error('Video processing ended without complete data payload.');
}

export async function sendChatMessage(
  videoId: string,
  query: string,
  videoTitle: string,
  contextHint?: string,
  userId?: string
): Promise<{ answer: string; sources: RAGSource[] }> {
  try {
    const authHeaders = await getAuthHeaders();
    const response = await fetchWithProxyFallback('/api/chat-with-video', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders },
      body: JSON.stringify({
        video_id: videoId,
        query,
        video_title: videoTitle,
        user_id: userId,
        context_hint: contextHint,
      }),
    });

    if (response.ok) {
      const data = await response.json();
      const normalizedSources: RAGSource[] = (data.sources || []).map((s: any) => ({
        time: s.time || s.timestamp || '00:00',
        timestamp: s.timestamp || s.time || '00:00',
        seconds: s.seconds !== undefined ? s.seconds : (s.start_seconds !== undefined ? s.start_seconds : 0),
        start_seconds: s.start_seconds !== undefined ? s.start_seconds : (s.seconds !== undefined ? s.seconds : 0),
        end_seconds: s.end_seconds,
        snippet: s.snippet || '',
        retrieval_method: s.retrieval_method,
      }));
      return {
        answer: data.answer || "I couldn't find a direct answer in the transcript.",
        sources: normalizedSources,
      };
    }
  } catch (err) {
    console.error('Chat API request error:', err);
  }

  return {
    answer: `Based on the lecture materials for "${videoTitle}", no specific answer was found in the indexed sections.`,
    sources: [],
  };
}

export async function fetchChatHistory(
  videoId: string,
  userId?: string
): Promise<RAGChatMessage[]> {
  if (!userId) return [];
  const path = `/api/chat-history/${videoId}?user_id=${encodeURIComponent(userId)}`;

  try {
    const authHeaders = await getAuthHeaders();
    const response = await fetchWithProxyFallback(path, { headers: { ...authHeaders } });
    if (response.ok) {
      const data = await response.json();
      if (Array.isArray(data.history) && data.history.length > 0) {
        return data.history.map((item: any) => ({
          id: item.id || `msg_${Date.now()}_${Math.random().toString(36).substring(7)}`,
          sender: item.sender as 'user' | 'assistant',
          content: item.content,
          sources: item.sources || [],
          timestamp: item.created_at
            ? new Date(item.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
            : new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        }));
      }
    }
  } catch (err) {
    console.warn('Failed to fetch past chat history from server:', err);
  }
  return [];
}

export async function fetchUserHistory(userId?: string): Promise<ProcessedVideo[]> {
  if (!userId) return [];
  const path = `/api/videos?user_id=${encodeURIComponent(userId)}`;

  const authHeaders = await getAuthHeaders();
  const delaysMs = [2500, 5000, 8000];
  for (let attempt = 0; attempt <= delaysMs.length; attempt++) {
    try {
      const response = await fetchWithProxyFallback(path, { headers: { ...authHeaders } });
      if (response.ok) {
        const data = await response.json();
        if (Array.isArray(data.videos)) {
          return data.videos;
        }
      }
      return [];
    } catch (err) {
      if (attempt < delaysMs.length) {
        await new Promise((r) => setTimeout(r, delaysMs[attempt]));
        continue;
      }
      console.warn('Failed to fetch videos from server:', err);
    }
  }
  return [];
}

export async function deleteVideoFromHistory(videoId: string, userId?: string): Promise<boolean> {
  const path = userId
    ? `/api/videos/${videoId}?user_id=${encodeURIComponent(userId)}`
    : `/api/videos/${videoId}`;
  try {
    const authHeaders = await getAuthHeaders();
    const response = await fetchWithProxyFallback(path, { method: 'DELETE', headers: { ...authHeaders } });
    if (response.ok) {
      return true;
    }
  } catch (err) {
    console.warn('Failed to delete video on server:', err);
  }
  return false;
}

export async function savePersonalNote(videoId: string, content: string, userId?: string): Promise<boolean> {
  if (!userId) return false;
  try {
    const authHeaders = await getAuthHeaders();
    const response = await fetchWithProxyFallback('/api/save-note', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders },
      body: JSON.stringify({ video_id: videoId, content, user_id: userId }),
    });
    if (response.ok) {
      return true;
    }
  } catch (err) {
    console.warn('Failed to save note on server:', err);
  }
  return false;
}

export async function checkBackendHealth(): Promise<boolean> {
  try {
    const endpoint = getApiUrl('/health');
    const response = await fetch(endpoint);
    return response.ok;
  } catch {
    return false;
  }
}
