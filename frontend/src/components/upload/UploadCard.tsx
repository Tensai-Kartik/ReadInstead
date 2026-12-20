import React, { useState } from 'react';
import { Video, Upload, Link as LinkIcon, FileVideo, FileText, Sparkles, ArrowRight, AlertCircle } from 'lucide-react';
import { Card } from '../common/Card';
import { Button } from '../common/Button';
import { Input } from '../common/Input';
import { cn, extractYouTubeId } from '../../lib/utils';
import { isBackendConfigured, isLiveProduction } from '../../lib/config';
import { useAuth } from '../../context/AuthContext';
import { TranscriptSubmission } from '../../types';

export interface UploadCardProps {
  onStartProcessing: (urlOrFile: string | File | TranscriptSubmission) => void;
  onOpenBackendModal?: () => void;
}

export const UploadCard: React.FC<UploadCardProps> = ({ onStartProcessing, onOpenBackendModal }) => {
  const { isAdmin } = useAuth();
  const [activeTab, setActiveTab] = useState<'youtube' | 'file' | 'transcript'>('youtube');
  const [youtubeUrl, setYoutubeUrl] = useState('');
  const [dragActive, setDragActive] = useState(false);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [transcriptText, setTranscriptText] = useState('');
  const [transcriptTitle, setTranscriptTitle] = useState('');
  const [transcriptError, setTranscriptError] = useState<string | null>(null);

  const isLive = isLiveProduction();
  const configured = isBackendConfigured();
  const [urlError, setUrlError] = useState<string | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);

  const MAX_UPLOAD_MB = 50;
  const ALLOWED_EXTENSIONS = ['.mp4', '.mov', '.mkv', '.webm', '.m4v', '.mp3', '.wav', '.m4a', '.ogg', '.flac'];

  const validateSelectedFile = (file: File): boolean => {
    const lowerName = file.name.toLowerCase();
    const hasAllowedExt = ALLOWED_EXTENSIONS.some((ext) => lowerName.endsWith(ext));
    if (!hasAllowedExt) {
      setFileError(`Unsupported file format. Allowed: ${ALLOWED_EXTENSIONS.join(', ')}`);
      return false;
    }
    if (file.size === 0) {
      setFileError('Selected file is empty (0 bytes).');
      return false;
    }
    if (file.size > MAX_UPLOAD_MB * 1024 * 1024) {
      setFileError(`File size (${(file.size / (1024 * 1024)).toFixed(1)} MB) exceeds the ${MAX_UPLOAD_MB}MB upload limit.`);
      return false;
    }
    setFileError(null);
    return true;
  };

  const handleYoutubeSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const clean = youtubeUrl.trim();
    if (!clean) return;

    // Validate YouTube URL
    const isYouTube =
      clean.includes('youtube.com/watch') ||
      clean.includes('youtu.be/') ||
      clean.includes('youtube.com/shorts/') ||
      clean.includes('youtube.com/live/') ||
      clean.includes('youtube.com/embed/') ||
      clean.includes('m.youtube.com/watch') ||
      /^[a-zA-Z0-9_-]{11}$/.test(clean);

    if (!isYouTube) {
      setUrlError('Please enter a valid YouTube link (e.g. https://www.youtube.com/watch?v=...)');
      return;
    }

    setUrlError(null);
    onStartProcessing(clean);
  };

  const handleFileDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragActive(false);
    if (e.dataTransfer.files && e.dataTransfer.files[0]) {
      const file = e.dataTransfer.files[0];
      if (validateSelectedFile(file)) {
        setSelectedFile(file);
      } else {
        setSelectedFile(null);
      }
    }
  };

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    if (e.target.files && e.target.files[0]) {
      const file = e.target.files[0];
      if (validateSelectedFile(file)) {
        setSelectedFile(file);
      } else {
        setSelectedFile(null);
      }
    }
  };

  const handleFileSubmit = () => {
    if (selectedFile && validateSelectedFile(selectedFile)) {
      onStartProcessing(selectedFile);
    }
  };

  const handleTranscriptSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = transcriptText.trim();
    const words = cleaned ? cleaned.split(/\s+/).length : 0;
    if (cleaned.length < 80 || words < 15) {
      setTranscriptError(`Please paste at least 15 words / 80 characters of transcript content (currently ${words} words).`);
      return;
    }
    setTranscriptError(null);
    const metaInput = transcriptTitle.trim();
    const detectedYtId = extractYouTubeId(metaInput);
    onStartProcessing({
      transcript: cleaned,
      title: detectedYtId ? undefined : (metaInput || undefined),
      youtubeUrl: detectedYtId ? metaInput : undefined,
    });
  };

  return (
    <Card className="max-w-2xl mx-auto p-6 sm:p-10 flex flex-col gap-6 shadow-soft-lg border-gray-200/80 dark:border-border-dark">
      {/* Title Header */}
      <div className="flex flex-col items-center text-center gap-2">
        <div className="w-14 h-14 rounded-2xl bg-gradient-to-tr from-primary-600 to-indigo-500 flex items-center justify-center text-white shadow-soft-md shadow-primary-500/30 mb-1">
          <Sparkles className="w-7 h-7" />
        </div>
        <h2 className="text-2xl sm:text-3xl font-extrabold text-gray-900 dark:text-white tracking-tight">
          Summarize Any Video
        </h2>
        <p className="text-sm text-gray-500 dark:text-gray-400 max-w-md">
          Save time by reading instead of watching. Paste any YouTube link, upload a video file, or paste a transcript directly to get instant summaries, takeaways, timelines, and Q&A.
        </p>
      </div>

      {/* Backend unconfigured helper banner on live domain (Admin only) */}
      {isAdmin && isLive && !configured && onOpenBackendModal && (
        <div className="p-3.5 rounded-2xl bg-amber-500/10 border border-amber-500/30 text-amber-800 dark:text-amber-300 flex items-center justify-between gap-3 text-xs">
          <div className="flex items-center gap-2">
            <AlertCircle className="w-4 h-4 text-amber-500 shrink-0" />
            <span>Render backend URL not connected yet.</span>
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={onOpenBackendModal}
            className="text-xs shrink-0 border-amber-500/40 hover:bg-amber-500/10 text-amber-700 dark:text-amber-300"
          >
            Connect Backend ➔
          </Button>
        </div>
      )}

      {/* Tab Selectors */}
      <div className="flex items-center justify-center gap-1.5 p-1.5 bg-gray-100 dark:bg-[#161923] rounded-2xl w-full max-w-lg mx-auto border border-gray-200/60 dark:border-[#232736]">
        <button
          onClick={() => setActiveTab('youtube')}
          className={cn(
            'flex-1 flex items-center justify-center gap-1.5 py-2 px-3 rounded-xl text-xs font-bold transition-all whitespace-nowrap',
            activeTab === 'youtube'
              ? 'bg-white dark:bg-card-dark text-primary-600 dark:text-primary-400 shadow-soft-sm'
              : 'text-gray-500 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200'
          )}
        >
          <Video className="w-4 h-4 text-red-500 shrink-0" />
          <span>YouTube Link</span>
        </button>
        <button
          onClick={() => setActiveTab('file')}
          className={cn(
            'flex-1 flex items-center justify-center gap-1.5 py-2 px-3 rounded-xl text-xs font-bold transition-all whitespace-nowrap',
            activeTab === 'file'
              ? 'bg-white dark:bg-card-dark text-primary-600 dark:text-primary-400 shadow-soft-sm'
              : 'text-gray-500 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200'
          )}
        >
          <Upload className="w-4 h-4 text-primary-500 shrink-0" />
          <span>Upload File</span>
        </button>
        <button
          onClick={() => setActiveTab('transcript')}
          className={cn(
            'flex-1 flex items-center justify-center gap-1.5 py-2 px-3 rounded-xl text-xs font-bold transition-all whitespace-nowrap',
            activeTab === 'transcript'
              ? 'bg-white dark:bg-card-dark text-primary-600 dark:text-primary-400 shadow-soft-sm'
              : 'text-gray-500 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200'
          )}
        >
          <FileText className="w-4 h-4 text-emerald-500 shrink-0" />
          <span>Paste Transcript</span>
        </button>
      </div>

      {/* Mode 1: YouTube Link Input */}
      {activeTab === 'youtube' && (
        <form onSubmit={handleYoutubeSubmit} className="flex flex-col gap-3 mt-2">
          <Input
            placeholder="Paste YouTube link here (e.g. https://www.youtube.com/watch?v=...)"
            value={youtubeUrl}
            onChange={(e) => {
              setYoutubeUrl(e.target.value);
              if (urlError) setUrlError(null);
            }}
            leftIcon={<LinkIcon className="w-4 h-4" />}
            className="py-3 text-base"
          />

          {urlError && (
            <p className="text-xs text-red-500 dark:text-red-400 font-medium px-1">
              {urlError}
            </p>
          )}

          <Button
            type="submit"
            size="lg"
            disabled={!youtubeUrl.trim()}
            rightIcon={<ArrowRight className="w-4 h-4" />}
            className="w-full mt-1"
          >
            Process Video
          </Button>
        </form>
      )}

      {/* Mode 2: MP4 Drag & Drop Upload Zone */}
      {activeTab === 'file' && (
        <div className="flex flex-col gap-4 mt-2">
          <div
            onDragOver={(e) => { e.preventDefault(); setDragActive(true); }}
            onDragLeave={() => setDragActive(false)}
            onDrop={handleFileDrop}
            className={cn(
              'border-2 border-dashed rounded-3xl p-8 flex flex-col items-center justify-center gap-3 text-center transition-all cursor-pointer',
              dragActive
                ? 'border-primary-500 bg-primary-50/50 dark:bg-primary-950/30'
                : 'border-gray-200 dark:border-[#232736] hover:border-primary-300 dark:hover:border-primary-700/60 bg-gray-50/50 dark:bg-[#161923]/50'
            )}
            onClick={() => document.getElementById('file-upload-input')?.click()}
          >
            <input
              id="file-upload-input"
              type="file"
              accept="video/mp4,video/mkv,video/webm"
              className="hidden"
              onChange={handleFileSelect}
            />

            <div className="w-12 h-12 rounded-2xl bg-indigo-50 dark:bg-primary-950/80 text-primary-600 dark:text-primary-400 flex items-center justify-center">
              <FileVideo className="w-6 h-6" />
            </div>

            {selectedFile ? (
              <div>
                <p className="text-sm font-bold text-gray-900 dark:text-white">
                  {selectedFile.name}
                </p>
                <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                  {(selectedFile.size / (1024 * 1024)).toFixed(1)} MB • Click to replace file
                </p>
              </div>
            ) : (
              <div>
                <p className="text-sm font-bold text-gray-800 dark:text-gray-200">
                  Drag and drop your MP4 video here
                </p>
                <p className="text-xs text-gray-500 dark:text-gray-400 mt-1">
                  Supports MP4, MKV, WebM, MOV, MP3, WAV up to 50MB
                </p>
              </div>
            )}
          </div>

          {fileError && (
            <p className="text-xs text-red-500 dark:text-red-400 font-medium px-1">
              {fileError}
            </p>
          )}

          {selectedFile && (
            <Button
              onClick={handleFileSubmit}
              size="lg"
              rightIcon={<ArrowRight className="w-4 h-4" />}
              className="w-full"
            >
              Process Uploaded Video
            </Button>
          )}
        </div>
      )}

      {/* Mode 3: Paste Transcript Backup Input */}
      {activeTab === 'transcript' && (
        <form onSubmit={handleTranscriptSubmit} className="flex flex-col gap-3 mt-2">
          <Input
            placeholder="Optional video title or YouTube link (auto-fills title & thumbnail)"
            value={transcriptTitle}
            onChange={(e) => setTranscriptTitle(e.target.value)}
            leftIcon={<FileText className="w-4 h-4" />}
            className="py-2.5 text-sm"
          />

          <textarea
            rows={7}
            value={transcriptText}
            onChange={(e) => {
              setTranscriptText(e.target.value);
              if (transcriptError) setTranscriptError(null);
            }}
            placeholder="Paste transcript from YouTube ('Show transcript'), .vtt/.srt captions, or plain lecture text..."
            className="w-full rounded-2xl border border-gray-200 dark:border-[#232736] bg-gray-50/70 dark:bg-[#161923] px-4 py-3 text-sm text-gray-900 dark:text-gray-100 placeholder-gray-400 dark:placeholder-gray-500 focus:outline-none focus:ring-2 focus:ring-primary-500/40 focus:border-primary-500 resize-y"
          />

          <div className="flex items-center justify-between text-xs text-gray-500 dark:text-gray-400 px-1">
            <span>Tip: On YouTube, open description → &ldquo;Show transcript&rdquo; → copy &amp; paste.</span>
            <span className="font-medium shrink-0 ml-2">
              {transcriptText.trim() ? transcriptText.trim().split(/\s+/).length : 0} words
            </span>
          </div>

          {transcriptError && (
            <p className="text-xs text-red-500 dark:text-red-400 font-medium px-1">
              {transcriptError}
            </p>
          )}

          <Button
            type="submit"
            size="lg"
            disabled={!transcriptText.trim()}
            rightIcon={<ArrowRight className="w-4 h-4" />}
            className="w-full mt-1"
          >
            Summarize Transcript
          </Button>
        </form>
      )}

      {/* Bottom Footer Hint */}
      <p className="text-center text-xs text-gray-400 dark:text-gray-500 font-medium">
        Supports YouTube links, MP4/audio files, and pasted transcripts (.vtt, .srt, or plain text).
      </p>
    </Card>
  );
};
