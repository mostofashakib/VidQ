import type { QueueJobPayload } from "@/app/api";
import type { DownloadJob, EnhanceJobData, EnhanceJobItem, TranslateJobData, TranslateJobItem } from "@/app/jobs-context";
import { enhanceStrategyMeta } from "@/lib/enhance-strategies";
import type { Video, VideoDimensions } from "./types";

export const PAGE_SIZE = 20;
export const QUEUE_TERMINAL_STATUSES = new Set(["done", "failed", "cancelled"]);

export const STATUS_STYLES: Record<DownloadJob["status"], string> = {
  extracting:  "bg-yellow-500/20 text-yellow-400",
  adding:      "bg-indigo-500/20 text-indigo-400",
  queued:      "bg-orange-500/20 text-orange-400",
  processing:  "bg-blue-500/20 text-blue-400",
  interrupted: "bg-amber-500/20 text-amber-400",
  done:        "bg-green-500/20 text-green-400",
  failed:      "bg-red-500/20 text-red-400",
  cancelled:   "bg-gray-500/20 text-gray-400",
};

export function formatDuration(seconds?: number | null, fallback = "Unknown"): string {
  if (!seconds || isNaN(seconds)) return fallback;
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
  return `${m}:${s.toString().padStart(2, "0")}`;
}

export function canRenderThumbnail(thumbnail?: string): thumbnail is string {
  return Boolean(thumbnail && thumbnail.startsWith("/") && !thumbnail.startsWith("//"));
}

export function phaseMessage(phase?: string): string {
  switch (phase) {
    case "fast_pass": return "Analyzing video source…";
    case "heavy_pass_waiting": return "Loading video player…";
    case "heavy_pass_recording": return "Recording video stream…";
    default: return "Processing video…";
  }
}

export function translatePhaseMessage(data: TranslateJobData): string {
  if (data.status === "queued") return "Waiting in queue…";
  if (data.status === "done") return "Subtitled video ready!";
  if (data.status === "failed") return data.error || "Subtitling failed";
  switch (data.phase) {
    case "extracting_audio": return "Extracting audio…";
    case "transcribing": return "Transcribing with Whisper…";
    case "translating": return data.total_chunks > 0 ? `Translating (${data.chunk_index}/${data.total_chunks})…` : "Translating…";
    case "burning": return `Burning subtitles… ${data.overall_progress}%`;
    default: return "Processing subtitles…";
  }
}

export function downloadCheckpointMessage(dl: { status: string; recordedSeconds?: number; error?: string | null }): string {
  const saved = dl.recordedSeconds && dl.recordedSeconds > 0 ? formatDuration(dl.recordedSeconds) : null;
  if (dl.status === "interrupted") {
    return saved
      ? `Paused at checkpoint (${saved} saved) — ready to resume`
      : "Paused at checkpoint — ready to resume";
  }
  return saved ? `Recording failed (${saved} checkpoint saved)` : "Recording failed";
}

export function mergeServerQueueJobs(
  prev: DownloadJob[],
  serverJobs: QueueJobPayload[],
): DownloadJob[] {
  const byId = new Map(serverJobs.map((j) => [j.job_id, j]));
  const next = prev
    .map((item) => {
      if (!item.jobId) return item;
      const match = byId.get(item.jobId);
      if (!match) {
        return item.status === "done" ? item : null;
      }
      return {
        ...item,
        status: match.status as DownloadJob["status"],
        resumable: Boolean(match.resumable),
        recordedSeconds: match.recorded_seconds ?? item.recordedSeconds,
        downloadProgress: match.download_progress ?? item.downloadProgress,
        recordingDuration: match.recording_duration ?? item.recordingDuration,
        errorDetail: match.error ?? item.errorDetail,
      };
    })
    .filter((item): item is DownloadJob => item !== null);
  const existingIds = new Set(next.map((item) => item.jobId));
  for (const sj of serverJobs) {
    if (
      !existingIds.has(sj.job_id) &&
      (sj.status === "interrupted" || sj.status === "queued" || sj.status === "processing" || sj.resumable)
    ) {
      next.unshift({
        localId: `server-dl-${sj.job_id}`,
        jobId: sj.job_id,
        url: sj.url,
        title: sj.title ?? undefined,
        status: sj.status as DownloadJob["status"],
        message:
          sj.status === "interrupted" || sj.status === "failed"
            ? downloadCheckpointMessage({ status: sj.status, recordedSeconds: sj.recorded_seconds })
            : phaseMessage(sj.phase ?? undefined),
        phase: sj.phase ?? undefined,
        resumable: Boolean(sj.resumable),
        recordedSeconds: sj.recorded_seconds,
        downloadProgress: sj.download_progress ?? undefined,
        recordingDuration: sj.recording_duration ?? undefined,
        errorDetail: sj.error ?? undefined,
      });
    }
  }
  return next;
}

export function enhanceStrategyLabel(strategy?: string): string {
  return enhanceStrategyMeta(strategy).shortLabel;
}

export function mergeServerEnhanceJobs(
  prev: EnhanceJobItem[],
  serverJobs: EnhanceJobData[],
): EnhanceJobItem[] {
  const byId = new Map(serverJobs.map((j) => [j.job_id, j]));
  const next = prev
    .map((item) => {
      if (!item.jobId) return item;
      const match = byId.get(item.jobId);
      if (!match) {
        return item.data.status === "done" ? item : null;
      }
      return { ...item, data: match };
    })
    .filter((item): item is EnhanceJobItem => item !== null);
  const existingIds = new Set(next.map((item) => item.jobId));
  for (const sj of serverJobs) {
    if (
      !existingIds.has(sj.job_id) &&
      (sj.status === "interrupted" ||
        sj.status === "queued" ||
        sj.status === "processing" ||
        sj.resumable)
    ) {
      next.unshift({
        localId: `server-${sj.job_id}`,
        filename: sj.filename || `enhance_${sj.job_id.slice(0, 8)}.mp4`,
        uploadProgress: 100,
        jobId: sj.job_id,
        data: sj,
      });
    }
  }
  return next;
}

export function enhancePhaseMessage(data: EnhanceJobData): string {
  if (data.status === "queued") return "Queued for upscale…";
  if (data.status === "done") return "Upscaled video ready!";
  if (data.status === "interrupted") {
    const done = data.completed_chunks ?? 0;
    const total = data.total_chunks ?? 0;
    return total > 0
      ? `Paused at checkpoint (${done}/${total} chunks) — ready to resume`
      : "Paused at checkpoint — ready to resume";
  }
  if (data.status === "failed") {
    const err = data.error || "Upscale failed";
    return data.resumable ? `${err} (checkpoint saved)` : err;
  }
  const resumedNote = data.resumed_chunks && data.resumed_chunks > 0 ? ` (resumed ${data.resumed_chunks})` : "";
  switch (data.phase) {
    case "splitting": return "Splitting video into chunks…";
    case "assembling": return "Assembling final video…";
    default:
      if (data.phase.startsWith("enhancing")) {
        const chunk = data.phase.split(" ")[1] ?? "1/1";
        return `Upscaling chunk ${chunk} — ${data.progress}%${resumedNote}`;
      }
      return `Upscaling video… ${data.progress}%${resumedNote}`;
  }
}

export function queueResultVideo(result: unknown): Video | undefined {
  if (!result || typeof result !== "object" || !("video" in result)) return undefined;
  const video = (result as { video?: Partial<Video> }).video;
  if (
    !video ||
    typeof video.id !== "number" ||
    typeof video.url !== "string" ||
    typeof video.category !== "string" ||
    typeof video.created_at !== "string"
  ) {
    return undefined;
  }
  return {
    id: video.id,
    url: video.url,
    category: video.category,
    title: video.title,
    created_at: video.created_at,
    duration: video.duration,
    thumbnail: video.thumbnail,
  };
}

export interface VideoBadgeState {
  metaHeight?: number;
  isLowRes: boolean;
  isEnhanced: boolean;
  isSubtitled: boolean;
  isForeign: boolean;
  isEnhancing: boolean;
  isTranslating: boolean;
}

export function detectVideoBadges(
  video: Video,
  meta?: VideoDimensions,
  enhanceJobs: EnhanceJobItem[] = [],
  translateJobs: TranslateJobItem[] = [],
  actionPendingId: number | null = null,
): VideoBadgeState {
  const metaHeight = meta?.height;
  const isLowRes = metaHeight ? metaHeight < 720 : false;
  const isEnhanced = video.category === "enhanced" || Boolean(video.title?.includes("(Upscaled)"));
  const isSubtitled = video.category === "translated" || Boolean(video.title?.includes("(Subtitled)"));
  const isForeign = /[^\x00-\x7F]/.test(video.title || "");
  const titleMatch = video.title || `video_${video.id}`;

  const isEnhancing =
    actionPendingId === video.id ||
    enhanceJobs.some(
      (j) =>
        (j.filename.includes(titleMatch) || j.filename.includes(`video_${video.id}`)) &&
        j.data.status !== "done" &&
        j.data.status !== "failed" &&
        j.data.status !== "interrupted" &&
        j.data.status !== "cancelled"
    );

  const isTranslating =
    actionPendingId === video.id ||
    translateJobs.some(
      (j) =>
        (j.filename.includes(titleMatch) || j.filename.includes(`video_${video.id}`)) &&
        j.data.status !== "done" &&
        j.data.status !== "failed"
    );

  return {
    metaHeight,
    isLowRes,
    isEnhanced,
    isSubtitled,
    isForeign,
    isEnhancing,
    isTranslating,
  };
}
