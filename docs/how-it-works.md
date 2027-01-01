---
description: How Tankarr identifies manga and comics, numbers chapters, chooses between chapters and volumes, recovers missing releases and keeps the library safe.
---

# How Tankarr works

A few rules run through everything Tankarr does:

- **A work is identified by a catalogue, never by a download site.** Sources are
  mapped to a work after it exists, so a badly named or badly numbered mirror
  cannot decide what a series is.
- **The language belongs to each release**, not to the series. A Japanese manga
  can be followed in English, Italian or any language a translation exists in.
- **What the rules cannot settle is shown, not guessed.** Ambiguous matches wait
  for your confirmation, and Wanted says what was tried and why an item is
  still missing.
- **Files leave the library only through recoverable steps.** Every removal is
  journalled so an interruption can be recovered, and files you retire by hand
  go to a recycle bin first.

This page explains these rules one area at a time. To connect the services
mentioned here, see [Integrations](integrations.md); every option is listed in
the [configuration reference](configuration.md).

## Identity first

### The catalogue names the work

**Add New** searches one catalogue, [MangaBaka](https://mangabaka.org), by
title, or accepts a pasted MangaBaka series URL. It never searches a download
site. A work already in your library is marked **In library**. Works rated erotica or
pornographic are hidden; an administrator can tick **Show adult content**. The series is
created from its catalogue identity, and download sources are mapped to it
afterwards, in the background.

MangaBaka is an aggregate record: one identity carries the titles, creators,
description, cover, type, status, year, counts, official platform links and the
identifiers of the same work on MangaUpdates, AniList, MyAnimeList and Kitsu.
Tankarr searches by title once and reads everything else by identifier.
Records are cached in Tankarr's database and artwork in the `metadata/artwork`
folder of the data directory. Stale records are refreshed weekly by default;
**System → Enrich Metadata** refreshes them immediately. Creator names link to
author pages built from the same catalogue.

MangaBaka does not carry most Western comics. With a
[Comic Vine](https://comicvine.gamespot.com/api/) key set
(`TANKARR_COMICVINE_API_KEY`), **Add New** also lists comic runs, with cover and
description. **Add** creates the run, pins its Comic Vine identity and searches
for the issues at once. A requester finds the same runs under **Find a title** and
[requests](configuration.md#users-and-roles) one as a whole; approving it does the
same as **Add**. A year in the search
("Batman 2016") picks the run that began in it. A **Collected edition** is a line
of books that reprints the issues of another run.

Indexers and archive.org are only searched for English. When you follow comics in
another language, **Add New** says so and lets you add the run in English
instead; in the other language it is found only when one of your own sources has
it. Comic Vine names no language. Tankarr knows the larger English-language
publishers, shows their runs first, and records English as the original
language of these only.

The issues of a run are those that Comic Vine lists, not a count from 1: Civil
War II is #0 to #8, and a title that went back to its old numbering can run from
#789 to #801. Issues with other labels ("1.MU", "½") are part of the count but
are not searched for. When Comic Vine gives no complete list, a run that does not
start at #1 is added with nothing monitored. Lowering the expected count takes
the first issues of the list, raising it goes on after the last one.

Comic Vine has no age ratings. Tankarr hides a run as adult when its name,
description or publisher says so; a run whose record says nothing is shown. A
user with a content limit finds, requests and sees no runs of Comic Vine,
because nobody rated them. A Western comic that the manga catalogue lists has a
rating: one rated `safe` is visible to a user with the limit `safe`, like any
manga. When
the library already has another run of the same name and year, the new one gets a
title of its own and starts with nothing monitored, because release names do not
tell the two apart.

For a run it does not list, **Add New → Add a comic by hand**
creates the series from its title, creators, first year and number of issues,
and every issue up to that number becomes Wanted. Raise the expected count on
the series page when more issues come out. With a [Metron](https://metron.cloud)
account set, pin the comic under **Metadata sources** for the titles, dates and
covers of its issues.

### Mapping download sources

Once the series exists, Tankarr looks for it on your sources and scores every
candidate with independent evidence. A match on the primary title counts more
than a match on an alternate title. Creators, original publication year, type
and stable counts corroborate the match, contradictions weaken it, and the
position in a site's search results is ignored. A source is mapped
automatically only when its score clears a high threshold with a clear margin
over the next candidate. A close call waits on **System → To confirm**, where
**Accept** maps the source and **Reject** hides it for good.

### Pinned identities

**Metadata sources** on the series page shows the catalogue identities attached
to a series and lets you pin exact ones. **Save & enrich** validates the pins
and refreshes the series. A pinned identity survives every refresh; clearing it
restores the automatic matching.

### Titles in three layers

A series keeps three titles:

1. the title the download source uses, which stays the matching identity;
2. the canonical title from the catalogue, where an explicitly English title
   outranks an unlabelled romanization;
3. your own title, set as **Series title** in the series' Edit dialog, which
   always wins and is never replaced by a refresh.

Changing the displayed title renames the series' folder and files and updates
the metadata embedded in them.

### Covers

Tankarr collects cover candidates from the catalogue and from the mapped
sources, and prefers the catalogue's cover unless it is unusable. **Choose
cover** on the series page pins any candidate or returns to automatic, and the
choice survives refreshes. The selected image is rendered as a 1000×1500 RGB
JPEG of at most 900 KB, scaled to fit without stretching or cropping, and
published as `cover.jpg` in the series folder, as a poster next to each book
(`Book name.cbz` gets `Book name.jpg`) and to a managed Komga or Stump.

The series audit and `GET /api/metadata/audit` report missing Reader artwork
and list owned book numbers without readable cover files. A catalogue link or
a first-page preview alone cannot supply the Reader. The audit checks local
files and image headers. It cannot judge the contents of an illustration.

New numbered book imports must have both covers before the library records
are committed. Tankarr keeps existing artwork and looks for a poster beside
the archive, then tries the first image of an ordinary book. When assembling
chapters, supply a book poster first because the first page may be a story
page. If artwork preparation fails, correct the cover and retry the import.
Individual chapters do not require a separate book cover.

A single book can have its own cover. **Choose cover** on that book uploads
one, and **Remove custom cover** returns to the automatic choice. The same
poster can be supplied as a file beside the book, using the base name Tankarr
already writes (`Series - v004 [en].cbz` and `Series - v004 [en].jpg`). Either
choice outranks the catalogue cover and the archive's first page, and a
metadata refresh does not replace it. A book assembled from chapters keeps
that poster as well: refresh will not substitute an internal story page while
the poster or the manual cover is present.

`POST /api/manga/{id}/volumes/{volume}/artwork-upload` stores the image with
the same checks as a series cover (JPEG, PNG, WebP, GIF or AVIF, at most
20 MiB). `DELETE` on that path removes the custom cover.

## Acquisition channels and the order they are tried

| Channel | What it delivers | Language | When it is used |
| --- | --- | --- | --- |
| Suwayomi sources | Chapters, and some volumes, from manga sites and official platforms | Declared by each source; only sources in the series' language are searched | Release poll, Wanted pass, interactive search |
| Prowlarr indexers, through qBittorrent or SABnzbd | Whole volumes, packs and chapters | English series only, checked with OCR | Wanted pass (unambiguous matches only), interactive search |
| Internet Archive | Whole volumes | English series only, checked with OCR | Wanted book search, interactive search |
| Library Import | Files you already own | The language you choose | When you import |
| Translation fallback | Machine translation from another language | The series' language | Optional global setting, when no native release can be obtained |

The order follows the cost of each channel:

1. **New chapters.** The release poll refreshes the mapped sources of every
   monitored series and queues the new chapters it finds.
2. **Missing chapters.** The Wanted pass takes each missing chapter down a
   ladder: the mapped sources and the Suwayomi catalogue first, then Prowlarr
   for that chapter, then Prowlarr for the book that contains it. See
   [Wanted recovery](#wanted-recovery).
3. **Missing books.** For series followed as books, the Wanted pass searches
   Prowlarr and archive.org for the missing volumes. Usenet releases rank
   first, torrents need seeders, and archive.org ranks below every indexer.
4. **Translation.** When global translation fallback is enabled and no
   release in its language can be obtained, Tankarr can translate one from
   another language, see [Translation fallback](translation.md).

When several configured sources carry the same chapter, Tankarr ranks equivalent
candidates by the source preference profile, explicit source order and measured
health. A publisher feed cannot cap the chapters offered by another source.

Replacing a file you already own is opt-in. **Upgrade to preferred sources
automatically** replaces a chapter only with a strictly preferred source in the
same language and numbering, keeping the old file until its replacement is
verified. Ordinary monitoring skips content already owned or queued.

## Language per release and the OCR language audit

A series is followed in one language, chosen when you add it from your
**Library languages** (Settings → General). Tankarr records the language on each
release, so different series can follow different languages. How the language
is established depends on the channel:

- **Suwayomi sources** declare their language structurally. Tankarr searches
  the series' language first. With translation enabled, it can also search
  configured sources in other languages.
- **Library Import** uses the language you choose at import time.
- **Indexer and archive.org releases** are only a claim: a release name or an
  indexer category says nothing reliable about the pages. These channels are
  therefore limited to series followed in English, and every book is checked
  before import.

The check samples three pages, at about 18%, 50% and 82% of the book, and reads
them with [Tesseract](https://github.com/tesseract-ocr/tesseract) OCR in English,
together with Tesseract's script detection. When those three pages are
inconclusive and show no foreign letters, for example because they are silent
action pages, Tankarr reads up to four more pages between them. At least two
of these pages must independently confirm English dialogue for OCR to confirm
the book. On noisy low-resolution scans, a sampled page also counts when it
holds at least four distinct common English words of three or more letters,
such as "you", "what" and "know". A line repeated on several sampled pages,
such as a scanlation credit or watermark, is excluded from both the first
check and the extra samples. If repeated credits provide the only evidence
of English, the book stays in review even in an English release pack.
Non-Latin letters on any extra page require manual review, even if
the release is tagged English or the other books confirm English.

| Evidence | Result |
| --- | --- |
| Text in a non-Latin alphabet on the initial sample that triggers a script refusal | Refused |
| Non-Latin letters on any additional page | Requires manual review |
| The release or a file name is tagged with another language, such as `[raw]` or `(French)` | Refused |
| The OCR reads mostly short fragments rather than dialogue | Requires review unless strong English OCR evidence from the same release corroborates it |
| An uncorroborated non-Latin script guess, with inconclusive OCR | Requires manual confirmation or strong English OCR corroboration from the same release; an English tag alone cannot approve it |
| The OCR confirms English dialogue | Imported |
| The OCR is inconclusive, and the release says it is English and nothing contradicts it | Imported on the strength of that statement |
| The OCR is inconclusive, but some pages show English words | Imported |
| No page shows English and the release does not state its language | Requires manual confirmation |

A release states that it is English with a tag such as `[English]`, with an
indexer category of English translations, with an archive.org item filed as
English, or with the name of the publisher of the English edition in a tag.
That Tankarr searched for English releases is no statement. Short English words
such as "is" and "to" are no evidence either: the OCR reads them into pages in
other alphabets as well.

A pack can share an English verdict with an inconclusive file only when at
least two files and 80% of the pack independently confirm English dialogue
through OCR. The file must have readable samples, no foreign letters and no
corroborated foreign script. A contradictory language marker anywhere in the
pack prevents this shared decision. Evidence records the original file
decision and how many files confirmed English. Dialogue confirmation needs
distinct multi-letter English words, so repeated one-letter OCR fragments
cannot count as dialogue. Prowlarr also checks explicit raw tags and flags.

A script guess on pages the OCR could not read is not treated as evidence.

**Requires manual confirmation** is a question, not a refusal. A wordless or
hand-lettered book looks the same to the OCR as a scan in an alphabet the English
model does not read: in both it finds next to nothing. Tankarr therefore keeps
the finished download, whatever the action for completed downloads is, does not
blocklist the release, and stops searching for the books it was grabbed for.
**Confirm the language and import** in **History** or on the series page brings it
in. Removing the download on the series page answers "no": that release is then
blocklisted and the search goes on. A release that states its language is not
held for lack of text.

A refused import stays in **Activity** with its reason and evidence and is not
retried automatically. Its files stay on the download mount when that mount is
read-only; otherwise they are moved to a recycle folder on the download
filesystem. The Docker image includes Tesseract; when running from source,
install it yourself.

### Manual imports report the language, they never wait for it

`POST /api/manga/{id}/manual-import` imports the pages you mapped whatever the
OCR says. Covers, a colophon or sound effects in another language are common in
books that are otherwise in English. Damaged files and books already taken by
another file are still refused. `confirm_language` is no longer needed; when it
is `true` the language counts as confirmed by you.

Tankarr keeps one language check per book: the expected and the detected
language, the share of pages that agree, the pages it looked at, and where the
answer comes from. Imports take a sample of pages and count the common words of six
European languages, so a Portuguese book does not pass for an English one. A book that
came in on its label alone stays in doubt. When every page of a volume is
read for its [chapter index](configuration.md#reading-every-page), that answer
replaces the sample. A book in doubt is marked on the series page and listed in
**Audit files** and in `GET /api/metadata/audit` under `book_language`. This is
only a report: nothing is removed, replaced or searched again.

## Chapters or volumes

### One form per series

A series page shows either a shelf of books or a list of chapters, never both:

- a running work, a webtoon, or a work whose number of books nobody knows is
  shown as chapters;
- a finished or paused work with a known number of books is shown as books;
- a shelf that holds only books and no chapter file is shown as books even
  while the work is running, except for webtoons.

For downloading, Tankarr follows what the sources can deliver in full. A
running work follows chapters unless only books exist. When both chapters and
books can complete a finished work, **Preferred unit** in
**Settings → Sources → Download sources** decides; the default is
**Whole volumes (books)**.

**Follow volumes when chapters cannot finish the series**
(`TANKARR_AUTO_UNIT_STRATEGY`, on by default) makes that choice before a grab
is queued. It switches a series to books only when three things are true: the
catalogue (or the edition count you set) names how many books the work has,
mapped sources offer every one of those books, and chapter releases do not
offer every chapter. The series language is tried first. A book in another
language counts only while translation fallback is on, and only when the
series language cannot finish that unit. A title that is only a volume
(`Volume 3`, `第3卷`) is a book even when the source numbered it as a chapter.
The switch stores its reason on the series, leaves chapter releases that have
no file unmonitored, and cancels queued chapter grabs. Files already in the
library stay. A unit you set on the series is not changed, and a webtoon stays
on episodes. A finished work whose books are already on disk follows books
even if chapter releases also exist, so Wanted stops asking for chapter files
that were never downloaded.

### When a book is on sale

MangaBaka lists the published editions of a work with their dates. For the
language a series is managed in, Tankarr turns them into dates per volume:

- A volume with a coming date is **Announced**. It is not missing, not Wanted
  and not queued before that day, and becomes Wanted on the day by itself.
- A volume beyond the last one on sale, such as a book that exists only in
  Japan, shows **In catalogue**. You can still search it by hand. It becomes
  Wanted when it is on sale or a source offers it in your language.
- For a running series followed by volume, every volume on sale is expected,
  whether or not a source lists it yet.
- Omnibuses and box sets have their own numbers and never count as volumes.
- Without any dated volume in the language, nothing changes: the catalogue's
  volume count decides, and the date stays unknown.

**Calendar** shows these dates by month, with a list of what comes next. Each
volume is Announced, Wanted, Grabbed, Imported or, when the series does not ask
for it, Released. It lists single volumes in each series' own language.

These dates come from publishers. The date a scan was uploaded is shown as
**Uploaded** in Wanted and is never used as a release date.

### Which chapter is in which book

Book membership comes from evidence: the sources' own volume tags, a map you
save with **Set book boundaries**
([Book boundaries](operator-workflows.md#book-boundaries)), or the pages
themselves. A catalogue's chapter and volume totals alone never decide which
book contains a chapter. When a book has no map, the shelf spreads the chapters
evenly between its known neighbours so the page stays readable, but that
estimate is only a display: it never changes file metadata, never counts as
coverage, and never authorizes assembling or removing anything.

Tankarr also reads book lists from Wikipedia, VIZ and MangaDex. A list is used
only when its page or section carries exactly this work's title, so a sequel
never takes its parent's list. A list that skips chapters, or that contradicts
VIZ or the catalogue's chapter total, stays a hint. The automatic cleanup never
removes a chapter file on the word of such a list alone: the chapter's pages
must also be found inside the book.

Once an owned book provably contains a chapter, the chapter file is a
duplicate. **Remove duplicate chapter files automatically** (on by default)
deletes such files during the monitor's cycle, up to 10 series per cycle,
unless a comparison of the pages vetoes it. On the series page,
**Retire duplicate chapter files** on a book moves them to the recycle bin
instead. A book whose chapters are all on disk and exactly mapped is shown as
**From chapters** and can be assembled into a single volume CBZ, see
[Assemble books](operator-workflows.md#assemble-books).

A book shown as **From chapters** is not missing, so Wanted does not search for
it. **Replace chapters with books** (`TANKARR_BOOK_UPGRADE_ENABLED`, off by
default) treats those chapters as placeholders: each Wanted pass searches the
indexers and archive.org for up to 3 such series, each at most once a day. It
skips the same books as the missing-volume search (a download in progress, a
queued volume, a book automatic assembly will build) and books you ignore.
With this option on, only duplicate cleanup retires loose chapters automatically.
It checks each volume separately. Every chapter must occur exactly once as a
continuous run of identical image files in reader order. A cover or extra pages
between chapters are fine. Re-encoded scans, missing pages, ambiguous matches
or unreadable files keep all source chapters for that volume. The bookmark
moves to the same page only after the files pass verification. Turning off
duplicate cleanup keeps both copies.

Optional extras that no book contains, such as an omake, do not create shelf
rows, missing-chapter counts or automatic download jobs. Pages bundled into
a normal volume remain in that archive. An explicitly numbered season-opening episode
or a decimal label established as a main chapter by an exact reading map
still belongs to the main sequence; see
[Chapter numbers and extras](operator-workflows.md#chapter-numbers-and-extras).

## Canonical chapter index and cross-source numbering

Tankarr keeps three things apart: the chapter slots a work is expected to have,
the releases each source offers, and the files in your library. A slot joins
the catalogue's idea of how long the work is with what the sources can deliver.
A decimal special never fills a missing whole chapter, and a catalogue total
that does not reveal the actual numbering never creates chapter numbers out of
nothing.

Sources do not always number chapters the way the work does. Webtoon platforms
number episodes, so notices and season breaks push the episode number away from
the chapter number, and aggregators keep their own running index. When most of
a source's episode titles carry the real chapter number ("250. Title",
"Chapter 250", "(ch. 250)") and those numbers form one coherent run, Tankarr
renumbers that source from its titles. Episodes behind a paywall (marked with a
lock) or dated in the future are not download candidates, and a listing of
three pages or fewer, such as an announcement or a "coming soon" card, is not
treated as the chapter. For how additional content such as prologues and extras
is counted, see
[Chapter numbers and additional content](operator-workflows.md#chapter-numbers-and-additional-content).

## Source-based watching

Every unfinished monitored work follows the latest chapters actually available
from its configured sources. When the publisher's page lists newer chapters in
the series' language than any source or file has, those chapters are missing too:
with **all** or **future** monitoring they appear in Wanted and the indexers are
asked for them. A decimal number counts unless the whole chapter is numbered too. The original edition's newest
chapter never counts for this. There is no official-edition ceiling and no
automatic removal of files beyond a publisher's latest chapter; the calendar of
volume dates never limits which chapters are followed. Numbered titles and content evidence still reconcile different source
indexes; extras, duplicate content, unavailable listings and blocked sources
remain subject to the usual checks.

MangaBaka's publication state takes precedence over download-source labels.
When MangaBaka marks a work complete, Tankarr uses the existing completed-work
rules: catalogue totals, chapter/volume coverage and recovery of missing content.
Owned files are preserved. Translation fallback remains a global setting.

## Catalogue consensus

MangaBaka names the work and hands over its identifiers on MangaUpdates,
AniList, Kitsu and MyAnimeList (through the public Jikan API). Those catalogues
are read by identifier, never searched by title, so every record is the same
work by construction. Their chapter and volume counts and publication statuses
are then compared, and each count gets a confidence:

| Confidence | Meaning |
| --- | --- |
| agreed | Two or more catalogues are within a chapter or ten percent of each other |
| lone | Exactly one catalogue knows the count |
| conflict | Several catalogues know it and none of them agree |
| unconfirmed | No catalogue knows it |

Only an agreed count can set the acquisition limit of a finished work or
declare it complete. The value kept is MangaBaka's when it is inside the
agreeing group, otherwise the group's own. A catalogue that is unreachable only
removes one opinion. The English edition is a separate question: MangaBaka's
note on the English publisher, such as "2 Vols - Complete", gives the volume
count that a series followed as books expects, which can differ from the
original's.

## Monitoring profiles and schedules

Each series has a monitoring profile, chosen in **Add New** and changeable in
the series' Edit dialog:

| Profile | What Tankarr downloads |
| --- | --- |
| All | Every available chapter, then new releases as they appear |
| Future | Only chapters published after the series was added |
| Existing | The chapters available today, without following new ones |
| When completed | Nothing until the work is completed, then every available chapter |
| None | Nothing automatically; you download by hand |

A change counts at once, also for a search that is already running: it grabs
nothing more for a series that is no longer monitored or was removed. What was
handed to a download client before that goes on; discard it under **Activity → Queue**.

**When completed** is for works you want to read only once they are finished.
While the work is running or on hiatus the series stays out of Wanted and
nothing is searched or downloaded; files you already have are left alone. When
the reference catalogue (MangaBaka first) marks it as completed, the next
monitor cycle changes the profile to **All**, adds the series to Wanted and
sends one notification; the next Wanted search downloads it. A cancelled or abandoned work does not count as
completed. A publication status you set by hand wins over the catalogue: with
**Ongoing** or **Hiatus** set by hand, the series keeps waiting.

For a finished work, following new chapters continues until the translation
reaches the declared final chapter.

Two independent schedules drive the automation. Both can be switched off and
tuned in **Settings → General**:

- **Release monitoring** (`TANKARR_MONITOR_INTERVAL_SECONDS`, default 1800, every
  30 minutes): each cycle refreshes only the series that are due, and stops
  once it has used `TANKARR_MONITOR_CYCLE_BUDGET_SECONDS` (default 480, eight
  minutes). Every unfinished series, including hiatus and undated works, uses
  the same global interval. Completed works are checked weekly; backlog recovery
  remains independent. Never-checked series are due immediately, and a restart
  continues with the oldest due checks. One
  series that does not answer within `TANKARR_MONITOR_SERIES_TIMEOUT_SECONDS`
  (default 90) is recorded and left for six hours. All and Future series have
  new chapters queued; Existing and None series only have their metadata
  refreshed, weekly. Series imported locally are not polled.
  The managed Suwayomi server is held only while series that read through it
  are refreshed. Covers that metadata refresh deferred are fetched in that
  same hold. Catalogue cleanup and compaction then run while it is
  stopped. Refreshing a series fetches that series only; it does not add
  other catalogue rows. The file still grows while chapter lists are
  rewritten, and compaction after the batch returns that space. Cleanup
  deletes unneeded rows from the pinned server's tables by name, children
  before the manga row. A cleanup or compaction that fails is reported on
  the System page. Metadata refresh does not start Suwayomi on its own, and
  after a stop the monitor waits out the idle-shutdown interval before
  starting it again.
- **Scheduled Wanted recovery** (`TANKARR_WANTED_SEARCH_INTERVAL_SECONDS`,
  default 21600, every 6 hours): retries what is still missing. One pass looks
  at no more than 25 series (`TANKARR_WANTED_SEARCH_BUDGET`), the most overdue
  first. A series whose pass finds nothing is looked at again later and later:
  after 6 hours, 1 day, 3 days, 7 days, then 30 days. Queuing a release,
  finding a new source, a chapter or book that has only now become missing, or
  searching by hand resets that series to the start. A pass whose searches
  failed is repeated within a day.
- **Feed sync** (`TANKARR_FEED_SYNC_ENABLED`, off by default; every 15
  minutes when on): asks Prowlarr once for the newest releases of every
  indexer, whatever the size of the library, and grabs what Wanted is missing
  by the same rules as a Wanted search. Each indexer is read back to the last
  release seen before, over at most five requests. When an indexer has moved
  on further than that, or was away, releases were missed: the wanted series
  are then searched by name, three per cycle, until all have been. An indexer
  that Prowlarr has suspended is left alone and named under **System → Tasks**.
  A release that two wanted series could claim is not taken.


## Wanted recovery

**Wanted** lists every monitored chapter or book that is still missing. Each
missing slot is taken down a ladder of channels, in increasing cost:

1. **Sources**: the mapped sources and the Suwayomi catalogue, just refreshed.
   If a release exists, it is queued.
2. **Indexer, chapter**: Prowlarr is asked for that chapter by name. A comic is
   asked for the way comics are named: `Series 012`, under the names the
   catalogue gives the run and without a leading "The". Annuals are a series of
   their own (`Series Annual`), as Metron catalogues them.
3. **Indexer, book**: Prowlarr is asked for the book that contains it, because
   a chapter nobody released on its own is often inside a volume. A chapter
   that no published book holds yet starts no book search: the publisher lists
   it as uncollected, or it comes after the last chapter of a chapter map that
   reaches the newest book. When neither is known, every book not on disk is
   asked for.

Every rung records what it answered in a per-slot ledger, so Wanted can tell
the slots apart: a release is on its way; the indexers offer something that
needs your confirmation (**Needs review**); no source and no indexer carries the
release (**Not obtainable**); or no channel has been asked yet. **Not
obtainable** needs both the sources and at least one indexer rung to have come
back empty; a single channel is never enough. **Why still wanted?** on each
item shows the recorded attempts, their answers and what you can do. An item
that is not obtainable can be ignored. A chapter that no source lists has no
release to ignore, so Wanted offers **Stop monitoring series** instead and asks
for confirmation.

Interactive Search also shows the **History** of the book or chapter it was
opened for: which releases automatic searches found or rejected and why, and
what was grabbed, failed, imported or replaced by a better copy. It starts with
the version that introduced it; earlier downloads are not in it. What searches
found or rejected is dropped 180 days after they last saw it, the rest is kept.

An indexer result is grabbed automatically only when it is unambiguous: the
work's title appears as a contiguous phrase, the release names the chapter
number the slot asks for, the release can be downloaded (a torrent needs
seeders), and no other result names a different work with that title.
Everything else becomes a match to confirm on **System → To confirm**, where
**Accept** grabs the release. For series followed as books, a volume is grabbed
automatically only when every word of the title is in the release name and the
release names exactly that volume, at most 10 grabs per cycle.

Comics restart: the same title can have an issue 12 from several runs. An issue
is therefore grabbed automatically only when its release name opens with the
title and carries a year that fits the run. A year before the series began is
another run. A release without a year, or dated long after a monthly comic (a
yearly one, for annuals) would have reached that number, is a match to confirm.
A finished comic of at most six issues may be slower: when a search for one of
its issues finds no copy dated in time, a later one is grabbed.
An older or slower series is taken as well once the search or the catalogue
shows its pace: its earlier numbers go up year by year from the start of the
run, over at least four years, and nothing shows a restart.
A range of issues or a collected edition is never taken for one issue.
European albums are numbered like books. When the catalogue lists the albums of
a series as issues, `Series v01` is a match to confirm for issue 1, and becomes
issue 1 when you take it. Tankarr sees such a series by its dates (five months
or more between two numbers, or a whole edition on one day), or by a search that
holds several numbered books and no single issue. A hardcover with the number
of the issue (`Series 001 (2004) HC`) is a match to confirm too.
The number can follow the title bare, or as `#5`, `No 5`, `nr 5`, `n.5`,
`issue 5` or `prog 5`.
A run of a single issue needs no number in the release name, but it does need
the year. For a run that collects another one ("Absolute Batman" of 2025, the
books of the monthly of 2024) only books are taken, such as `Series v02`,
`Series Vol. 2` or `Series TPB`, and never a single issue.
A file under 1 MiB holds no issue, and one named after a variant cover holds only
that under 10 MiB; previews are refused as well. A file under 3 MiB or over
400 MiB is a match to confirm when its title, number and year fit. Among the copies that fit, a variant,
a director's cut, a facsimile or a very small file is only taken when there is
nothing better.
When the catalogue dates the issue itself, that date decides instead: a
release named after another year is a match to confirm, also when it is only one
year later, because the next run can begin within months. An issue sold in the
last quarter may carry the next year, as covers do. An issue without a date is
placed between the dated issues before and after it.
Without any date, a search result that shows a restart (number 2 of 2015 beside
number 1 of 2016) makes the later releases a match to confirm.
When Comic Vine lists two runs of one name and year, an issue that both have in
the year of the release is a match to confirm.

An automatic import refuses a comic file with fewer than four pages: it is a
cover or a sample. Import it by hand if it is complete. Files already in the
library are not checked again.

The indexers are asked with care. A chapter costs at most three indexer
searches per pass (an issue of a comic eight), a channel that answered "nobody
has it" is not asked again for seven days, and a series gets about 40 indexer searches per pass. The same
question is never asked twice in one pass, and books are not asked for by number
when the indexers have nothing at all under the title. Slots
never asked come first and, within them, the newest chapters, so a long backlog
moves forward a few chapters per pass instead of repeating the same searches.
An indexer that Prowlarr has suspended, or that fails during the search, is
reported and the slot is asked again; it does not count as "nobody has it"
unless that indexer has been failing for more than a week. The same goes for an
indexer whose query limit in Prowlarr is used up: Prowlarr answers for it with
an empty list, so Tankarr reads the limit and the query count from Prowlarr.
A full pass over 25 series can send up to about 1,000 searches. For indexers with
a small daily limit, set that limit on the indexer in Prowlarr, and either set
`TANKARR_PROWLARR_DAILY_SEARCHES` (**Settings → Indexers & torrents**), at
which automatic searches wait, or lower `TANKARR_WANTED_SEARCH_BUDGET`, the
number of series per pass. A narrower wording of a query, with the year for
example, is skipped when the wider one got a complete answer: under 10 results,
or less than half of the most that indexer has given at once.
Interactive search shows how many results were left out and why: for example a
torrent without an info hash or magnet link, or one over the result limit. The
limit applies to torrents and Usenet separately.

The indexer rungs apply only to series followed in English; for other
languages they are recorded as unavailable.

With **On decision needed** turned on in the notification settings, each new
match to confirm and each item that becomes **Not obtainable** is announced
once, see [Notifications](integrations.md#notifications).

## Source ranking and health

Tankarr sorts sources into classes: publishers' official platforms, groups that
publish their own series, curated scanlation catalogues, aggregators, and
sources it does not know. The class decides the order for fresh chapters and
for the backlog, as described in
[Acquisition channels](#acquisition-channels-and-the-order-they-are-tried).

Within a class, a health ledger decides. Every download outcome feeds a moving
average of each source's success rate (weighted 80%) and speed (20%); a
failure caused by a passing problem, such as a dropped connection, weighs less
than a hard one. A source nobody has measured starts in the middle, and a
record that receives no news slides back towards the middle, halfway every 30
days. A source with at least five attempts and a score under 0.25 is placed
behind every healthy source, and it climbs back by itself when it starts
working again. A source can also be demoted for a single series.

Demotion is an ordering, never an exclusion: when a demoted source is the only
one carrying a release, it is still tried. Tankarr never uninstalls a source
for being slow, failing or obsolete; only removing an extension yourself takes
a source away.

## Unreadable imports found and replaced

A source can serve a CBZ that unzips, validates and imports while being
unreadable: thumbnail-sized tiles, or one episode chopped into fragments.
Nothing in the archive says so, so Tankarr looks at the geometry of the pages:

- **Length.** Every page is rescaled to a common width of 800 pixels and the
  heights are summed, which makes chapters comparable across sources that serve
  different resolutions. Once a series has at least eight measured chapters, a
  chapter carrying less than 35% of the series' first quartile is a fragment,
  not a short chapter. If another source's copy of the same chapter measures
  about the same, within 20%, the chapter is simply short and is accepted.
  A refused copy can support this comparison only when its own failure was
  length alone; an unknown refusal cannot serve as evidence of a sound copy.
- **Shape.** A page more than five times taller than it is wide cannot be read
  on a screen without panning, and a page narrower than 400 pixels is a
  thumbnail, whatever the series.

Decimal chapters, such as a two-page extra, have no expected length and are not
judged on it. New downloads are checked before they are packaged, so a refused
chapter never reaches the library; **Download anyway** in **History** accepts a
short chapter. This accepts length shortfalls only: unreadable shape,
thumbnail resolution and black-card refusals remain refused even when another
source carries the same measured length. A background audit
(`TANKARR_PAGE_QUALITY_RECOVERY_ENABLED`, on by default)
measures the chapters already in the library and replaces the unreadable ones
when another source has them. When no other source has the chapter, the file is
kept: a verdict alone never deletes anything.

## Library dates

**Sort: Date Added** uses the creation date of the series. **Sort: Last updated**
starts with the most recent chapter or book added to each series in its selected
language. Reverse the direction to see the oldest updates first. Series without
a known arrival stay at the end in both directions.

The chapter and book rows show when the file entered the library. Catalogue
refreshes, renames and edits to metadata keep the original date. Removing a
file removes its date from the calculation. A new download after removal gets
a new date.

Earlier versions recorded the first appearance of imported files. For downloads
that were listed before acquisition, the migration uses the earliest completed
job's timestamp as an estimate. Moving a file could have changed that timestamp.
If there is no record, the date stays unknown. The API exposes
`library_added_at` on releases, `last_library_update` on series and the
corresponding `library_added_estimated` and `last_library_update_estimated` flags.

## Safe library management

### Naming and portable metadata

Tankarr writes the library as

```text
{Series} ({Authors})/{Series} - v{Volume} c{Chapter} [{Language}].cbz
```

Numbers are padded to three digits and a token without a value is left out, so
a chapter becomes `Series - v001 c001 [en].cbz` and a book
`Series - v027 [en].cbz`. A series without known creators goes into
`Series (Unknown Author)`. Each part of a name is shortened when needed so that
file names stay within the usual 255-byte limit.

`TANKARR_LIBRARY_FOLDER_TEMPLATE` and `TANKARR_LIBRARY_FILE_TEMPLATE` change
this layout, for example to `{Series}` and `{Series} {Volume} {Chapter}
({Language})`. A file template must keep `{Volume}`, `{Chapter}` and
`{Language}`, so two releases of a series can never share a name.

Changing a template renames nothing by itself; the library keeps its current
layout until you apply the change. Stump and URL reader links follow the
applied folder. Changes to a cover or poster invalidate the preview. `GET /api/library/naming/preview` lists
every proposed book and artwork move and every collision: two series that
would share a folder, a destination that already exists, or artwork that would
overwrite other artwork. A preview with a collision cannot be applied.
`POST /api/library/naming/apply` with the preview's `snapshot` applies an
unchanged preview. Artwork moves with its books; if any move fails, every
file is moved back to its original name and the rename can be retried. A new,
empty library uses the configured templates from the start.

Every CBZ carries a
`ComicInfo.xml` with the canonical series and book data, the series folder holds
`cover.jpg`, and each book can have a poster next to it with the same name.

After a whole volume arrives, Tankarr fills missing library artwork from
a poster next to the book or, if absent, the first image in the CBZ. A
series without artwork gets a separate automatic copy. Existing covers
take precedence. Check the preview when a book opens on a credits page
or a spread. You can upload the correct cover for that volume separately.
This runs on import, without rescanning the rest of the library.

When Tankarr writes ComicInfo, it includes available writer, penciller, inker,
colorist, letterer, cover artist, editor and translator credits. Volumes and
comic issues use their own credits when supplied. Manga chapters use series
credits so a volume cover artist is not attributed to every chapter.
AniList credits for a translated edition, such as `Translator (English)` or
`Touch-up Art & Lettering (English)`, become translator, letterer and editor
credits only when the edition language matches the series language and the
AniList record names this exact work. They never make the person a series
author or an interior artist.
Each name appears once per role. Upgrading does not start a bulk rewrite.
On the next metadata refresh, Tankarr rewrites a book's CBZ if its generated
`ComicInfo.xml` changes. For example, a local import may initially list only
the writer and gain a penciller credit after the first catalogue match.

**System → Organize Library** brings existing files into this layout.

### Library folders

`TANKARR_LIBRARY_DIR` is the main library. **Settings → General → Library
folders** can add more, for example one for comics on another disk. Every
series lives in exactly one folder, with all its files and covers. An
installation without additional folders works as if this did not exist.

- **Where a new series goes.** Each additional folder can take one or more
  kinds of series (manga, manhwa, manhua, comics, novels); one kind goes to one
  folder. This is used once, when a series is added: by hand, from an import
  list or by a file import. Everything else goes to the main library. The Add
  dialog can choose another folder. Changing the kind of a series later does
  not move it.
- **Without a main library.** When the folders take all five kinds and no
  series is left in the main library, the main library is unused: the reader is
  not asked about it, so it needs no library there. Series of unknown kind then
  go to the manga folder. Tankarr still keeps the directory itself, which may
  stay empty anywhere it can write, for example the default inside the
  container. To move it, copy its `.tankarr-library-id` file to the new place.
- **What can be a folder.** An existing, writable folder that is not inside the
  main library, the data folder, a download folder or another library folder,
  and does not contain one. In Docker, mount it into the container first. Its
  path cannot be changed afterwards. A folder that is also a
  [read-only library](#a-library-folder-on-the-same-storage) needs **Save new
  series next to a read-only library**.
- **A folder that is away.** Tankarr writes a `.tankarr-library-id` marker into
  each folder. When the marker is missing, because the disk is not mounted, the
  folder counts as *not available*, never as empty: its series keep their
  files and progress, nothing becomes Wanted, nothing is cleaned up, and the
  reader is not told that books are gone. Its downloads wait and are tried
  again; the other folders keep working. System shows an alert. A folder whose
  disk is full holds up only its own downloads in the same way; they are tried
  again after five minutes, or as soon as there is more room.
- **Recycle bin.** Every folder has its own, on its own disk.
- **Readers.** Set how the reader sees the folder in the same place: its path
  for Stump and Grimmory, the library ID for Komga. A folder without this is
  not reported to the reader.
- **Moving a series.** **Move to another folder** on the series page moves all
  its books and covers. They are copied to a hidden folder on the new disk,
  read back and compared by size and SHA-256; then the books and their records
  change folder together, and the originals are deleted last. After a crash or
  a restart the move goes on or is undone. A download of the series that is
  running is waited for, and a book that changed during the copy is copied
  again. A cover that is already there with the same bytes is accepted. A full
  disk, any other file that is already there or a symbolic link stops the move
  with nothing changed; a folder that is away only delays it. A poster in
  the new folder whose book is gone goes to that folder's recycle bin. An original
  that cannot be proven identical to its copy stays on disk. Files that Tankarr
  does not know, such as your notes, stay in the old folder. A reader sees the
  books at a new place and may not carry reading progress over.
- **Removing a folder** is refused while it holds series, an unfinished move or
  an unfinished deletion. Its files and recycle bin stay on disk.

The folders are stored in the database, so a backup includes the list, not the
files.

### Imports

Imports are atomic and hash-checked: a file is packaged and validated in a
staging area and published into the library without overwriting anything, and
its content hash is recorded. Untrusted archives are opened within limits on
their expanded size (16 GiB), page count (20,000), subprocess memory (1 GiB)
and free disk space (512 MiB kept in reserve), all adjustable in
**Settings → General** (advanced).

### Recycle bin and deletions

Files retired from the library, for example with **Audit files** or
**Retire duplicate chapter files**, go to a recycle bin. So does a file that a
new download replaces, by hand or automatically, so a replacement that turns
out worse can be [undone by hand](#bring-a-file-back). If the old file is not the one Tankarr imported (you
edited it), the replacement is refused and your file stays. Retired files are kept for the
**Recycle bin retention (days)** set in **Settings → Data** (seven by default,
`TANKARR_RECYCLE_BIN_RETENTION_DAYS`) and then removed by the nightly
maintenance. Every removal, recycled or not, is journalled: files are first
moved into a quarantine with a manifest, so an interruption is recovered on the
next start instead of leaving a half-finished deletion.

#### Bring a file back

There is no button for this. While the retention period lasts:

1. In the library folder, find the hidden folders named `.tankarr-delete-`
   followed by an identifier. The `manifest.json` in each one lists the original
   name of every file (`original`) and its name there (`staged`, for example
   `000000.quarantined`).
2. Copy the file to a place outside the library and give the copy its original
   name. Leave the hidden folder as it is.
3. If a newer file has taken its place, retire that one first with
   **Audit files**.
4. Add the copy with **Library Import**.

**System → Untracked library files** lists files on disk that no series claims,
usually left by a series removed without its files. **Move to recycle bin**
asks for confirmation with the folders, file count and size. If the files
changed since they were listed, nothing is removed and the list is refreshed.

### Removing a series

**Delete** on a series page removes the series and its chapter index from
Tankarr immediately. The dialog shows how many files are on disk and their
size. The option **Permanently delete this series' managed library files in
every language** is off until you select it, and stays unavailable while the
files cannot be counted:

- The database removal and a durable cleanup request are committed in one
  transaction. Removing the files and bringing a managed reader up to date then
  happen in the background, and resume after a restart.
- The files are deleted, not moved to the recycle bin.
- Keeping the files creates no cleanup request: they stay on disk and remain
  available in your reader.
- A series with active downloads cannot be removed until they finish or are
  cancelled.
- The cleanup never removes a file that changed after the request, a file shared
  with another series, or the files of a series you have added again. It stops
  instead, leaves the files in place and tries again later.
- Storage errors are retried with a growing delay, up to once an hour, and are
  recorded in the application log.

For API clients, `DELETE /api/manga/{id}?delete_files=true` answers with
`cleanup_pending` and a `deletion_id` as soon as the database has committed,
without a filesystem preview. Clients that need the older synchronous behaviour
can fetch `/api/manga/{id}/delete-preview` and pass its `snapshot` as
`confirmation_snapshot` together with `background=false`; the removal is then
refused if anything changed since the preview.

## Resilient queue

- Download jobs survive restarts. A chapter interrupted by a restart goes back
  into the queue, and a torrent or Usenet import resumes.
- A failed download can be retried from **History** with **Retry download**.
  History is searched, filtered and paged on the server, so an old failure
  stays reachable: filter by **Failed**.
  On the next automatic volume search, Tankarr skips torrent and Usenet
  releases whose hash is still in the series’ download history, including
  jobs that failed because of the release itself, were refused or were removed
  by you. It can select another eligible release even if the failure is
  older than the most recent 500 downloads. Removing the job clears that
  history entry.
- Only a failure of the release itself blocks it. A full disk, an unavailable
  library folder or a locked database pauses new downloads instead. They stay
  queued, **System** shows the fault, and they start again by themselves once
  it is fixed.
- A file fault that concerns a single download is retried up to five times with
  growing pauses, while other chapters continue. After that the job shows
  **Needs review** in **History**; fix the cause and use **Retry download**.
  A file Tankarr did not write at the planned name needs review at once.
- An outage of a source, qBittorrent, SABnzbd or Prowlarr does not block a
  release. Automatic searches may take the same torrent or Usenet release again
  after one hour, then two, and after a third failure once a week. If SABnzbd
  did not answer whether it took the NZB, use **Retry download** yourself.
- When a source refuses a request without saying why, the block on that chapter
  release ends after seven days. A file that was fetched and proved damaged
  stays blocked.
- An indexer release whose download failed in a way a retry would not fix is
  blocklisted: SABnzbd reporting the job failed (missing articles, a failed
  unpack), a magnet whose metadata never arrived, an import that Tankarr
  refused, or a download that did not hold the issue, chapter or book it was
  grabbed for. Automatic searches skip a
  blocklisted release even after its job is discarded, and a Usenet entry also
  covers the same post on another indexer (same normalized title and exact positive size). Torrents
  match by hash only. Interactive search still lists the release with its
  **Blocklisted** badge (hover for the reason). You can override the block with
  an interactive grab. **Release blocklist** at the bottom of **History** lists
  the entries, removes one or clears them all (API: `GET` and `DELETE
  /api/release-blocklist`).
  An accepted **Retry download** or `DELETE /api/release-blocklist/{info_hash}`
  clears the release, including matching Usenet posts on other indexers.
  A refused retry keeps the block in place.
- `downloads_paused`, set through `PUT /api/settings`, holds pending chapter
  downloads across restarts: active chapters finish, local imports continue,
  and setting it back to `false` resumes the queue. The automatic searches have
  their own switches, **Release monitoring** and **Scheduled Wanted recovery**
  in Settings → General.
- Download concurrency adapts to the host. **Maximum page concurrency** and
  **Maximum simultaneous chapters** (Settings → General, advanced) are ceilings;
  within them Tankarr follows source latency and errors, CPU, memory pressure
  and temperature.

## Built-in reader and bookmarks

The built-in web reader opens the library's CBZ files directly, so it needs no
second catalogue and no scan: a book can be read as soon as it is imported.
Open a book from its row on the series page.

The display mode is chosen in this order: your own **View** for the series in
the reader's toolbar, then the series' own setting in its Edit
dialog, then **Default reading mode** in **Settings → Reader**, then the
catalogue (a webtoon scrolls vertically, a manga is paged), then the page shape
(tall strips scroll vertically). A series can set its own page direction.
Automatic direction uses the catalogue's stated direction, then the type and
original language of the work. Manga is usually right to left, while paged
manhwa, manhua and Western comics are usually left to right. With only a known
original language, an English or Italian comic reads left to right and a
Japanese comic reads right to left, even when the downloaded edition is in
another language. With no direction, recognised type or known original
language, the reader defaults to right to left. The reader's toolbar switches
between paged and vertical display for the current session and between
**Fit page** and **Fit width**.

Turning pages records nothing, unless you [send your progress to
AniList](integrations.md#reading-progress-to-anilist). **Save bookmark** in the
reader records one resume point per series and
[user](configuration.md#users-and-roles), the book and the page, and the series
page then offers **Continue reading**. The **Bookmarks** page lists them all,
together with those saved in [Tankarr Reader](reader-app.md), the app for iPhone
and iPad.

**Maximum page width** in **Settings → Reader** (advanced, off by default)
makes large pages load faster on a slow connection. A page wider than the limit
is scaled down and sent as WebP; a page within the limit is sent as WebP only
when its file is over 1 MB. The original page is sent when the copy would not be
smaller, when the page is animated, over 40 megapixels or damaged, and when
many pages are already waiting. Pages are converted one at a time, and the
copies are kept in a cache of at most 512 MB that drops the pages not shown for
the longest time. A changed book gets new copies. The book files and their
hashes stay as they are.

## External readers

Komga, Kavita, Stump, Grimmory and any reader that opens a folder of CBZ files
can read the library directly. Tankarr can manage Komga, Stump and Grimmory,
asking them to scan after downloads and publishing covers to Komga and Stump,
without ever touching reading progress. See [Readers](integrations.md#readers).

## Library Import

**Library Import** adds files you already own. Choose files or a folder from
your browser, or **Scan drop folder** to read the import folder mounted at
`/import` (`TANKARR_IMPORT_DIR`), which Tankarr only reads. Tankarr groups CBZ,
ZIP, CBR/RAR, PDF, DRM-free fixed-layout image EPUB files and folders of images
into series. For each group you pick the **Target series**, an existing one or
**Create new local series**, whether to **Import as** chapters or volumes, and
the language of a new series. RAR archives are recognised by their content even
with a wrong extension and read with `bsdtar` (libarchive), `unar`, `unrar` or
7-Zip; PDFs are rendered with Poppler; fixed-layout image EPUBs are extracted
in OPF spine order without modifying the source file (reflowable text books,
DRM-protected files and ambiguous multi-image pages are rejected).

Files and folders the scan leaves out are listed under **Skipped** with the
reason, and one damaged file does not stop the scan. A folder of numbered pages
stays one book when it also holds a smaller folder such as `extras`; that
folder is listed as skipped. Hidden files and the metadata that macOS and NAS
systems add, such as `._001.jpg`, `__MACOSX` and `@eaDir`, are never treated as
pages. Text, metadata and database files kept next to books are not listed.

A volume whose scan runs backwards is put in reading order only when its last
page shows the picture of the catalogue cover and its first page does not.
Otherwise the page order is left as it is.

Every file is normalized to a CBZ with `ComicInfo.xml` and published through
the same atomic, hash-checked import as a download. A new local series has no
remote source, so it is never polled.

## Read-only libraries

A collection you already keep organized somewhere else can be adopted in place
instead of imported. **Library Import → Read-only libraries** takes the folder
as Tankarr sees it, for example a share mounted read-only into the container:

```yaml
volumes:
  - /path/to/comics:/collections/comics:ro
```

Tankarr only reads that folder. It never copies, moves, renames, repackages or
edits a file in it, writes no identity marker or `ComicInfo.xml`, and changes
no permission or modification time. A read-only library cannot overlap the
main library, the data folder or a download folder. The page warns when the
folder is writable by Tankarr's user; mounting it read-only is the hard
guarantee.

- **Scan** previews what was found: series, numbered volumes and loose
  chapter files, duplicate candidates (two files for one volume or chapter, or
  a book the series already owns), files whose number cannot be read and
  unsupported formats. Nothing is recorded by a scan.
- Each group is mapped explicitly to an existing series, a new local series,
  or a catalogue work that is not in the library yet: **Add a work from the
  catalogue** searches the catalogue and adds the chosen work as a new series,
  as Add Series would, without a first search. When several series match a
  name, for example two editions of one work, the preview says so and waits
  for your choice. Duplicates are reported, never chosen for you.
- **Match new series in the catalogue** searches the catalogue for every group
  that matches no series in the library, up to 200 per request and a few
  searches at a time, and summarizes how many were matched, need a choice or
  were not found. A work is pre-selected only when exactly one result's title
  or alternative title equals the group's name, ignoring case, accents,
  punctuation and spacing. Otherwise up to five results are listed for you to
  choose from, and the group cannot be adopted until you choose a work or
  another target. A result that is already in the library is marked; an exact
  match of that kind selects the existing series instead of adding the work
  again. The preview says whether a group has several exact matches or none.
  A search that fails is reported for its group only. A group that is not
  found or whose search fails is left without a target: choose one, such as
  **Create new local series**, or deselect it before adopting. A target you
  chose yourself is kept when you match again. Matching records nothing:
  every proposal can be changed, and nothing is adopted until you press
  **Adopt**.
- **Adopt** records each volume and each loose chapter as owned at its
  original path. New series are created unmonitored, and adopting starts no
  search, grab or download. **Monitor the adopted series** is off by default;
  turned on, every target series that is not monitored is switched to monitor
  all its books, and the next monitor pass looks for the ones missing from
  both libraries. Repeating a scan or an adoption changes nothing that is
  already recorded.
- A large folder is scanned and adopted in the background: the panel shows
  how far it got and **Cancel** stops it at the next file or book. A small
  folder answers at once. A cancelled adoption keeps the books it already
  recorded; adopting again picks up the rest.
- Adopted volumes and chapters count as owned for Wanted and duplicate
  checks, so they are not downloaded again. A series can mix adopted books
  with books Tankarr manages: once monitoring is on, a book missing from both
  is acquired into the managed library as usual.
- Deleting, replacing or organizing files never reaches an adopted book.
  Deleting a series with its files removes only its managed files.
- If the folder is not mounted, its books are shown as unavailable and keep
  counting as owned; nothing is deleted or rewritten, and they come back when
  the folder does. An adopted file that was renamed or moved inside the folder
  is shown as changed by the next scan; adopt its series again to follow it to
  the new path, with its bookmarks. **Forget this library** removes the folder and its adopted
  books from Tankarr; the files stay where they are.

### A library folder on the same storage

New series can be saved next to an existing collection: mount the collection
read-only for the read-only library, and the same host folder writable for an
additional [library folder](#library-folders). Turn on **Save new series next to
a read-only library** when you add that folder.

The same files then have two paths. Tankarr compares the storage, not the path,
and applies these rules in every folder:

- An adopted book is never retired, renamed, rewritten, overwritten or deleted,
  even if a record of a series names it by mistake.
- Inside a read-only library, no file is listed under **Untracked library
  files**, recycled by automatic cleanup or claimed by an import, whether it is
  adopted or not. Empty folders stay too.
- Artwork there is only replaced, moved or removed when Tankarr wrote it. A
  cover that was there before stays, and stays behind when a series is moved
  away or deleted.
- Books that Tankarr downloads into the folder are managed as usual.
- While a read-only library is not mounted, Tankarr leaves every untracked file
  in every folder alone, because it cannot tell whose it is.
- Files of a read-only library that an earlier version put in the recycle bin
  are not purged. Take them out by hand.

With network storage, mount the share once on the host and bind both paths of the
container from that one mount:

```yaml
volumes:
  - /path/to/comics:/collections/comics:ro
  - /path/to/comics:/media/comics
```

Two separate mounts of a share have nothing in common that Tankarr can rely on.
It compares the server and the exported path, which covers two NFS mounts of one
server and two mounts of one SMB share. It cannot compare NFS with SMB, two names
or addresses of one server, or two SMB shares. A library folder and a read-only
library on such mounts are treated as if they could hold the same files, even when
they do not: no untracked file is listed or cleaned up in that library folder, and
artwork that Tankarr has no record of writing beside a read-only library is neither
replaced nor removed. Adopted books are recognised there by name, size and date.
To lift this, use one mount as above. A library folder or a read-only library on a
local disk is not affected.

The read-only library cannot be forgotten while a library folder relies on it.
A hard link to an adopted book counts as that book. Files in a library folder
that lie in no read-only library are not covered: they are untracked files.

Read-only libraries adopt CBZ, ZIP, CBR/RAR, PDF and folders of images. The
built-in reader opens adopted CBZ/ZIP books and folders of pages straight from
their original path, read-only, next to the managed books of the same series,
with the same bookmarks. RAR and PDF books are not opened there: the reader
would have to unpack or render them first, and Tankarr does not keep such
copies of a read-only book. A book whose folder is not mounted, or whose file
is gone, opens as unavailable instead of failing.

Komga, Stump and Grimmory do not see adopted books through Tankarr. Tankarr keeps those
readers in sync with the managed library only. Showing an adopted book there
would mean placing a copy or a link to it inside the managed library, where
organizing, replacing and deleting files could then reach it, or creating and
driving a reader library on the read-only folder, whose scans and metadata
features Tankarr does not control. To read a collection there, add its folder
to Komga, Stump or Grimmory yourself as a separate library, mounted read-only.

## Audit files

**Audit files** on a series page helps you find and remove a bad downloaded
book or chapter, or reject a source that keeps supplying bad files for that
series.

### Using Audit files

Use **Audit files** when a downloaded book or chapter looks wrong in the
reader: for example, it contains only a few pages, ends with a black page, uses
an unexpected page layout, or comes from the wrong source. It is a
troubleshooting tool for one series, not a routine step after every download.
Open the series page and select **Audit files** under **More**.

For a finished series managed as volumes, owning every book with a complete
confirmed chapter map establishes the end of that edition. Unowned source
offers beyond that boundary stay out of the library list. Audit files reports
their count. Owned chapters, active downloads and official offers stay visible.
The audit also flags loose chapters whose current page comparison matches
every page against a volume already in the library.

The list shows the downloaded files of the series. Each entry shows its book or
chapter number, source, language, page count, recorded quality verdict and any
detected anomalies, with previews of the first and last page that load as you
scroll. **Only files with anomalies** filters the list and **Refresh audit**
updates it. An anomaly is a reason to inspect a file, not proof that its
content is wrong. The preview shows only the first and last page, so open the
book in the reader to check the middle. Opening or refreshing the audit never
removes files or changes sources.

If a **particular file** is bad, select it and choose **Retire selected files**.
You can select several files, or **Select visible files**. Tankarr then shows
exactly which files are affected; tick the confirmation and click **Move files
to recycle bin**. Their bytes move to the recycle bin and the releases are
marked as no longer downloaded. The source is not rejected: if monitoring still
wants the release, Tankarr may download it again from the same source.

If an **entire source entry** is wrong for this series, choose **Reject this
source** on one of its files. The review shows all the files it supplied.
Confirming with **Reject source and retire files** retires those files, removes
the source mapping and its releases, and records the rejection so that
automatic mapping does not add the same entry back. Only that exact entry is
rejected: other sources stay available for the series.

Both actions need their own preview and confirmation. If a file or the source
changes after the preview, refresh the audit and review it again. Retirement is
blocked while the series has active downloads. Retired files stay in the
recycle bin for the configured retention period (seven days by default), then
the nightly maintenance removes them. See also
[Inspect series files](operator-workflows.md#inspect-series-files).

## Sign-in and access control

Tankarr always has a login. With no credentials in **Settings → Security** or
in `TANKARR_AUTH_USERNAME` and `TANKARR_AUTH_PASSWORD`, the first start creates
the user `admin` with a random password, prints it once to the container output
(`docker logs`, not the log file) and keeps it in `generated-login.json` in the
data directory, readable only by its owner, until you save a login in Settings or set the two variables.
`TANKARR_AUTH_REQUIRED=false` turns the login off and is meant only for a
development machine that nothing else can reach.

The default method, `forms`, shows a login page and keeps a signed session
cookie; `basic` uses the browser's credential prompt, and API clients can use
HTTP Basic authentication with either method. The health checks
`/api/health` and `/api/ready` answer without signing in, so container health
checks work. Requests that would change something and that come from another
site are refused, and failed sign-ins are slowed down per client address. See [Authentication](installation.md#authentication)
and the [configuration reference](configuration.md#authentication).
