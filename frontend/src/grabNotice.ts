import { t } from "./i18n";
import type { TorrentDownload } from "./types";

/** What a grab started, named after the client that took it. */
export function grabNotice(title: string, job: Pick<TorrentDownload, "protocol">): string {
  // Internet Archive files are fetched by Tankarr itself, over HTTP.
  if (job.protocol === "http") return t("Download of {title} started.", { title });
  if (job.protocol === "usenet") return t("{title} sent to SABnzbd.", { title });
  return t("{title} added to qBittorrent.", { title });
}
