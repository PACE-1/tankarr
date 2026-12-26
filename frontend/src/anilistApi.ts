import { request } from "./api";
import type { AniListPreview, AniListStatus } from "./types";

/** Apart from api.ts, so that the pages that need it load it, not the first page. */
export const anilistApi = {
  finishedReaderBook: (releaseId: string) =>
    request<void>(`/api/reader/books/${encodeURIComponent(releaseId)}/finished`, { method: "PUT" }),
  anilistProgress: () => request<AniListStatus>("/api/anilist-progress"),
  connectAniList: (code: string) =>
    request<AniListStatus>("/api/anilist-progress/connection", { method: "POST", body: JSON.stringify({ code }) }),
  disconnectAniList: () => request<AniListStatus>("/api/anilist-progress/connection", { method: "DELETE" }),
  previewAniList: () => request<AniListPreview>("/api/anilist-progress/preview", { method: "POST" }),
  switchAniList: (enabled: boolean) =>
    request<AniListStatus>("/api/anilist-progress", { method: "PUT", body: JSON.stringify({ enabled }) }),
};
