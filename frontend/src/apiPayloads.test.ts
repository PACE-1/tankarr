import { expect, it } from "vitest";
import payloads from "./apiPayloads.json";
import type {
  AuthStatus, Chapter, HistoryPayload, Job, Manga, MangaDeletionPreview, MonitorStatus,
  ReleaseBlock, SeriesUnits, TorrentDownload, UserList, WantedEntry,
} from "./types";

/** JSON imports lose literal types, so "forms" | "basic" is compared as string. */
type Json<T> = T extends string ? string
  : T extends number ? number
  : T extends boolean ? boolean
  : T extends (infer Item)[] ? Json<Item>[]
  : T extends object ? { [Key in keyof T]: Json<T[Key]> }
  : T;

// ``tsc -b`` is the real check: a type that promises a field the API does not
// send, or another kind of value, does not compile. The replies are recorded
// and kept current by tests/test_api_payloads.py.
const typed: {
  login: Json<AuthStatus>;
  authStatus: Json<AuthStatus>;
  library: Json<Manga[]>;
  series: Json<Manga>;
  units: Json<SeriesUnits>;
  chapterFiles: Json<Chapter[]>;
  deletePreview: Json<MangaDeletionPreview>;
  jobs: Json<Job[]>;
  torrents: Json<TorrentDownload[]>;
  history: Json<HistoryPayload>;
  releaseBlocklist: Json<ReleaseBlock[]>;
  wanted: Json<WantedEntry[]>;
  monitorStatus: Json<MonitorStatus>;
  users: Json<UserList>;
} = payloads;

it("records the replies the pages depend on", () => {
  expect(typed.login).toEqual(typed.authStatus);
  // The series page must not read files from the compact payload.
  expect(typed.series).not.toHaveProperty("chapters");
  expect(typed.chapterFiles.some((chapter) => chapter.downloaded && chapter.volume === "1")).toBe(true);
  const slots = [...typed.units.unassigned_chapters, ...typed.units.books.flatMap((book) => book.chapters)];
  expect(slots.flatMap((slot) => slot.releases).map((release) => release.page_quality?.verdict)).toContain("degraded");
  expect(typed.history.records.map((record) => record.kind).sort()).toEqual(["job", "torrent"]);
});
