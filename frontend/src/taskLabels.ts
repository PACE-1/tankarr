// Names, descriptions and intervals of the scheduled tasks, in the interface's
// language. The server sends them in English (`ScheduledTask` in tankarr/app.py);
// a text that is not listed here stays in English.
import type { SystemTask } from "./types";
import { msg, t, tn } from "./i18n";

export const TASK_TEXTS = [
  msg("Release monitor"),
  msg("Checks monitored series for new chapters and queues them."),
  msg("Wanted recovery"),
  msg("Searches every channel for the releases still missing from the library."),
  msg("Feed sync"),
  msg("Reads the newest releases of the indexers and grabs the wanted ones."),
  msg("Metadata refresh"),
  msg("Asks the catalogues again about every series whose record has aged."),
  msg("Import lists"),
  msg("Adds the works of the AniList list that are not in the library yet."),
  msg("Download clients"),
  msg("Follows the downloads handed to qBittorrent, SABnzbd and archive.org and imports the finished ones."),
  msg("Torrent orphan sweep"),
  msg("Removes Tankarr's own torrents whose download was deleted; reports foreign ones."),
  msg("Nightly maintenance"),
  msg("Backup, then the recycle-bin purge and the library repair check while nothing is downloading."),
  msg("Every night between 03:00 and 06:00"),
  msg("Komga refresh"),
  msg("Scans the linked Komga library and reapplies Tankarr's metadata and covers."),
  msg("Update check"),
  msg("Asks GitHub whether a newer Tankarr release exists."),
  msg("Managed Suwayomi maintenance"),
  msg("Updates the managed Suwayomi server and its extensions when a release is out."),
  msg("Manual"),
];

/** The same steps as `describe_interval` in tankarr/tasks.py. */
export function scheduleLabel(task: Pick<SystemTask, "schedule" | "interval_seconds">): string {
  const seconds = task.interval_seconds;
  if (!seconds || seconds <= 0) return t(task.schedule);
  if (seconds % 86400 === 0) return tn(seconds / 86400, "Every day", "Every {count} days");
  if (seconds % 3600 === 0) return tn(seconds / 3600, "Every hour", "Every {count} hours");
  if (seconds % 60 === 0) return tn(seconds / 60, "Every minute", "Every {count} minutes");
  return t("Every {count} seconds", { count: seconds });
}
