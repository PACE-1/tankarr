// The catalogue's words for status, genre and publisher, in the interface's language.
import { humanize } from "./components";
import { msg, t } from "./i18n";

const STATUSES: Record<string, string> = {
  ongoing: msg("Continuing"),
  ended: msg("Ended"),
  hiatus: msg("Hiatus"),
  abandoned: msg("Discontinued"),
};

/** Every genre of MangaBaka. */
const GENRES: Record<string, string> = {
  action: msg("Action"),
  adult: msg("Adult"),
  adventure: msg("Adventure"),
  avant_garde: msg("Avant Garde"),
  award_winning: msg("Award Winning"),
  boys_love: msg("Boys Love"),
  comedy: msg("Comedy"),
  doujinshi: msg("Doujinshi"),
  drama: msg("Drama"),
  ecchi: msg("Ecchi"),
  erotica: msg("Erotica"),
  fantasy: msg("Fantasy"),
  gender_bender: msg("Gender Bender"),
  girls_love: msg("Girls Love"),
  gourmet: msg("Gourmet"),
  harem: msg("Harem"),
  hentai: msg("Hentai"),
  historical: msg("Historical"),
  horror: msg("Horror"),
  josei: msg("Josei"),
  lolicon: msg("Lolicon"),
  mahou_shoujo: msg("Mahou Shoujo"),
  martial_arts: msg("Martial Arts"),
  mature: msg("Mature"),
  mecha: msg("Mecha"),
  music: msg("Music"),
  mystery: msg("Mystery"),
  psychological: msg("Psychological"),
  romance: msg("Romance"),
  school_life: msg("School Life"),
  "sci-fi": msg("Sci-Fi"),
  seinen: msg("Seinen"),
  shotacon: msg("Shotacon"),
  shoujo: msg("Shoujo"),
  shoujo_ai: msg("Shoujo Ai"),
  shounen: msg("Shounen"),
  shounen_ai: msg("Shounen Ai"),
  slice_of_life: msg("Slice of Life"),
  smut: msg("Smut"),
  sports: msg("Sports"),
  supernatural: msg("Supernatural"),
  suspense: msg("Suspense"),
  thriller: msg("Thriller"),
  tragedy: msg("Tragedy"),
  yaoi: msg("Yaoi"),
  yuri: msg("Yuri"),
};

const PUBLISHERS: Record<string, string> = {
  original: msg("Original publisher"),
  english: msg("English"),
  other: msg("Other"),
};

export function statusLabel(status: string): string {
  return STATUSES[status] ? t(STATUSES[status]) : humanize(status);
}

export function genreLabel(genre: string): string {
  const label = GENRES[genre.toLowerCase().replaceAll(" ", "_")];
  return label ? t(label) : humanize(genre);
}

/** Each publisher once, with every kind of edition it is listed for. */
export function publisherNames(publishers: { name: string; type: string }[]): string[] {
  const kinds = new Map<string, Set<string>>();
  for (const { name, type } of publishers) {
    const known = kinds.get(name) ?? new Set<string>();
    if (type) known.add(PUBLISHERS[type.toLowerCase()] ? t(PUBLISHERS[type.toLowerCase()]) : type);
    kinds.set(name, known);
  }
  return [...kinds].map(([name, types]) => types.size ? `${name} (${[...types].join(", ")})` : name);
}
