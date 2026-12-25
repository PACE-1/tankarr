// Where the reader was on the Discover page: its filters for the link back from
// a title, and its scroll positions, kept with the browser's history entry.

let address = "#/discover";

export function discoverAddress(): string {
  return address;
}

type Place = { top: number; rows: Record<string, number>; link: { row: string; href: string } | null };

/** Set the address of the page without a new history entry. */
export function keepAddress(value: string) {
  address = value;
  window.history.replaceState(window.history.state, "", value);
}

function rows(page: HTMLElement): [string, HTMLElement][] {
  return [...page.querySelectorAll<HTMLElement>("[data-row]")].flatMap((section) => {
    const strip = section.querySelector<HTMLElement>(".discover-strip");
    return strip ? [[section.dataset.row!, strip] as [string, HTMLElement]] : [];
  });
}

export function savePlace(page: HTMLElement, clicked: EventTarget | null) {
  const link = clicked instanceof Element ? clicked.closest("a[href]") : null;
  const row = link?.closest<HTMLElement>("[data-row]")?.dataset.row;
  const place: Place = {
    top: page.closest(".content")?.scrollTop ?? 0,
    rows: Object.fromEntries(rows(page).map(([row, strip]) => [row, strip.scrollLeft])),
    link: link && row ? { row, href: link.getAttribute("href")! } : null,
  };
  window.history.replaceState({ discoverPlace: place }, "");
}

export function savedPlace(): Place | null {
  return (window.history.state as { discoverPlace?: Place } | null)?.discoverPlace ?? null;
}

export function restorePlace(page: HTMLElement, place: Place) {
  for (const [row, strip] of rows(page)) {
    strip.scrollLeft = place.rows[row] ?? 0;
    if (row !== place.link?.row) continue;
    // The keyboard goes on from the title that was opened.
    [...strip.querySelectorAll<HTMLElement>("a[href]")]
      .find((link) => link.getAttribute("href") === place.link?.href)
      ?.focus({ preventScroll: true });
  }
  const content = page.closest(".content");
  if (content) content.scrollTop = place.top;
}
