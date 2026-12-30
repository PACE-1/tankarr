// Where the reader was in the Library, kept for the session: opening a series
// and coming back must not lose the search text, the page or the scroll place.

const STORAGE_KEY = "tankarr.library.place.v1";

export type LibraryPlace = { filter: string; page: number; top: number };

export function readLibraryPlace(): LibraryPlace {
  try {
    const value = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "{}") as Partial<LibraryPlace>;
    return {
      filter: typeof value.filter === "string" ? value.filter : "",
      page: Number.isInteger(value.page) && value.page! > 0 ? value.page! : 1,
      top: Number.isFinite(value.top) && value.top! > 0 ? value.top! : 0,
    };
  } catch {
    // Storage can be unavailable or contain stale data; start at the top.
    return { filter: "", page: 1, top: 0 };
  }
}

export function saveLibraryPlace(place: LibraryPlace) {
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(place));
  } catch {
    // The Library still works when session storage is blocked.
  }
}
