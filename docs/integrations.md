---
description: How Tankarr works with Suwayomi, Prowlarr, qBittorrent, SABnzbd, the Internet Archive, Komga, Kavita, Stump, Grimmory, ntfy and the public manga catalogues, what each one is used for and how to configure it.
---

# Integrations

Tankarr runs without any other service: the built-in reader and the public
metadata catalogues work out of the box. Everything else on this page is
optional and is configured in **Settings**, one tab per area. Each panel has a
test button that checks the values in the form before you save them, and saved
values apply without a restart. Values saved in Settings are stored in
Tankarr's database and take precedence over the container environment.
Saved passwords and API keys are never shown in Settings: the field is empty and
marked **Saved**. Type a new value to replace one, or use **Remove saved value**.
They are kept apart from the other settings, in `metadata.env` in the data
directory (`/config` in the Docker image), readable only by its owner. Rarely
needed fields appear after turning on **Show advanced**.

Every setting also has a `TANKARR_*` environment variable. The
[configuration reference](configuration.md) lists them all with their defaults.

| Service | What Tankarr uses it for | Settings tab |
| --- | --- | --- |
| [Suwayomi](#suwayomi) | Chapters from manga sites, through Mihon/Tachiyomi-compatible extensions | Sources |
| [Prowlarr](#prowlarr) | Searching your torrent and Usenet indexers | Indexers & torrents |
| [qBittorrent](#qbittorrent) | Downloading the torrent releases found through Prowlarr | Indexers & torrents |
| [SABnzbd](#sabnzbd) | Downloading the Usenet releases found through Prowlarr | Indexers & torrents |
| [Release push](#release-push) | Taking releases that another tool announces | Security |
| [Internet Archive](#internet-archive) | Whole volumes downloaded directly from archive.org | Indexers & torrents |
| [Readers](#readers) | Opening the library in the built-in reader, Komga, Kavita, Stump, Grimmory or another reader | Reader |
| [ntfy, webhook, Discord, Telegram, Apprise](#notifications) | Notifications | Notifications |
| [Prometheus](#monitoring-prometheus) | Metrics scraping | API key |
| [Metadata catalogues](#metadata-catalogues) | Identifying works: titles, creators, covers, counts | Metadata |
| [Import lists](#import-lists) | Adding the works of an AniList reading list | Metadata |
| [AniList progress](#reading-progress-to-anilist) | Sending finished chapters and volumes to each user's own AniList list | Metadata |
| [AI provider](#translation-fallback) | Optional machine translation of missing books and chapters | Translation |

## Suwayomi

[Suwayomi-Server](https://github.com/Suwayomi/Suwayomi-Server) is an
open-source server that runs Mihon/Tachiyomi-compatible source extensions.
Tankarr uses it only as a source engine: through Suwayomi it searches the
sources, reads their chapter lists and fetches the pages of a chapter.
Monitoring, the download queue, CBZ packaging, the checks, naming and the
import into the library stay with Tankarr. Tankarr does not use Suwayomi's own
downloader or library updates; in managed mode they are switched off.

Configure it in **Settings → Sources**, panel **Suwayomi**. The variables are
listed under [Suwayomi](configuration.md#suwayomi) in the configuration
reference.

| | Managed (default, recommended) | External |
| --- | --- | --- |
| Who runs Suwayomi | Tankarr, inside its own container, with the Java runtime included in the image | You, as a separate server |
| Setup | **Install Suwayomi** | **Server URL**, **Username** and **Password** |
| Extensions | Installed and updated by Tankarr, manageable from the panel | Whatever is installed on your server |
| Updates | Server and extensions checked once a day | Yours to manage |

### Managed mode

Choose **Managed by Tankarr (recommended)** as the **Mode** and click
**Install Suwayomi**. Tankarr downloads the Suwayomi-Server release it was
tested with from GitHub, verifies the server JAR against both the SHA-256
digest pinned in Tankarr's own source and the checksum file published with the
release, installs it and starts it. Its data lives in the `suwayomi` folder of
the data directory. Tankarr supervises the process: it restarts it with a
back-off if it exits and stops it cleanly on shutdown. The panel shows its
status, the tested version, and offers **Update / reinstall**, **Check
updates**, **Restart**, **Stop** and the server **Log**.

Once a day Tankarr checks GitHub for a newer server release and reports it in
the panel and on the System page. It installs it on its own only when
**Automatic server updates** (`TANKARR_SUWAYOMI_AUTO_UPDATE`) is on and no
download is running; otherwise press **Update to …** when you decide. The
release pinned in Tankarr moves forward with Tankarr's own releases, so a
compromised upstream release cannot reach every installation within a day. The
same daily pass updates the installed extensions that come from the configured
repository and installs new extensions for your languages as described below;
**Check updates** does the same immediately. If an updated server does not
become ready, Tankarr restores the previous server and its data, and automatic
updates skip that release until a newer one is out; the **Update to …** button
still retries it. Searches and downloads wait while an update runs.

**Java heap (MiB)** (advanced; `TANKARR_SUWAYOMI_MANAGED_HEAP_MB`, default
256, from 128 to 1024) bounds the server's memory. With many extensions
installed, 512 is a safer value; raise it if the log shows
`OutOfMemoryError`. For the memory of the whole container, see
[Requirements](installation.md#requirements).

The managed server is idle most of the time. `TANKARR_SUWAYOMI_IDLE_SHUTDOWN_MINUTES`
(default 10; `0` leaves it running) stops it when no download, search, chapter
fetch or monitor pass is using it, and starts it again when one of those needs
it. A monitor cycle holds it only for the series that are due and read through
Suwayomi, and only for `TANKARR_MONITOR_CYCLE_BUDGET_SECONDS` (default eight
minutes), so it starts once per cycle rather than once per series and is free
again before the next cycle. After a stop, automatic work waits out that same
interval before it may start the server again. Metadata refresh does not start
it to fetch a cover: those covers are fetched during the monitor cycle, while
the server is already up. A download, a search, or an action you start from
the interface still starts it immediately. After that batch, catalogue cleanup
runs and, when it is due, compaction runs; both happen while the server is
stopped and, with idle shutdown on, leave it stopped. Cleanup signs in as the
database user Suwayomi created (a blank user, or `sa` when that is the one that
opens the file) and deletes rows from the pinned server's tables by name
(`MANGA`, `CHAPTER`, `CATEGORYMANGA`, and the page, metadata and tracking rows
that point at a manga), children first. A database of several hundred
megabytes gets a larger cleanup heap and a longer pass, chapter scan and
compact, so the first pass can finish after the file has grown. A cleanup or
compaction that fails is listed under **Needs attention** on the System page
and on the monitor status. Suwayomi's
own web interface is not one of those uses: it is stopped with the server
after the timeout, so leave the timeout at `0` if you keep that interface
open. The same cleanup and the optional daily compaction
(`TANKARR_SUWAYOMI_CATALOGUE_COMPACT`) also run from the maintenance schedule
while the server is stopped.

#### Network access and login

- With a Tankarr login, which is the normal case, the managed server listens
  on port 4567 of the container's network interfaces, requires HTTP Basic
  authentication with Tankarr's own user name and password, and serves its
  bundled web interface. The credentials are written only to the server's
  `server.conf`, readable by its owner only; they never appear on the Java
  command line, and the Java process does not inherit Tankarr's `TANKARR_*`
  environment variables.
- Without a Tankarr login (possible only with `TANKARR_AUTH_REQUIRED=false`,
  on a development machine), the server listens only on the container's
  loopback interface, without authentication and without a web interface.

To open Suwayomi's own web interface, publish container port 4567 and use
**Open Suwayomi** in the panel. The button points to port 4568 on the host
name your browser uses for Tankarr, so either publish the port as `4568:4567`
or set `TANKARR_SUWAYOMI_PUBLIC_URL` to the address you published. Other
containers on the same Docker network can reach port 4567 as well, and they
also need the Tankarr login.

#### Extensions

Tankarr ships no extension repository and recommends none. Enter the index
URL of a Mihon/Tachiyomi-compatible repository you trust in **Extension
repository** (`TANKARR_SUWAYOMI_EXTENSION_STORE`); the change is applied when
the managed server restarts, and until a repository is configured the panel
has nothing to offer and **System** shows an alert. The panel lists that
repository's extensions, plus any extension already installed. After
**Install Suwayomi**, and again during the daily maintenance, Tankarr installs
every extension of the repository for your **Library languages** (Settings →
General), except:

- extensions labelled NSFW;
- extensions the repository marks as obsolete;
- extensions for sources that answer only after a browser challenge (such as a
  Cloudflare challenge or a captcha) or that need an embedded browser.

When you have chosen your sources by hand (the **Sources** field is not empty),
Tankarr leaves the installed extensions exactly as they are.

Tankarr never uninstalls an extension because it is slow, failing or obsolete.
Reliability is handled by ranking, not by removal: see
[Source ranking and health](how-it-works.md#source-ranking-and-health).

The **Extensions** list in the panel shows the repository's extensions by
language, with **NSFW**, **Update available** and **Obsolete** badges, and lets you install, update or remove any of them. An extension you
install yourself is used whatever its content label. **Test sources** searches
every enabled source for a few well-known titles and reports a verdict (good,
slow when the average answer takes more than six seconds, or unreachable), the
number of hits and the average answer time. The results also give new sources
their first place in the ranking.

**Auto-install official extensions** (`TANKARR_SUWAYOMI_AUTO_INSTALL_OFFICIAL`,
on by default, managed mode only): when a work's catalogue record names a free
official platform, for example MANGA Plus or WEBTOON, Tankarr installs that
platform's extension and maps it as a source for the work.

#### Sources that are not supported

Sources that need a challenge solver or an embedded browser are not supported.
The managed server runs without a challenge solver (its FlareSolverr support is
switched off) and without Suwayomi's embedded browser, and Tankarr does not
install extensions that depend on them. A source that answers with an
anti-bot challenge is listed on **System** under **Challenged sources** and is
ranked last. The notice follows the latest probe and checks from the last two
weeks: one old error, or an error on a mapping that is switched off, does not
keep it up, and neither does a source that is still answering on most of its
recent checks.

### Choosing sources

Click **Test & load sources** to list the installed sources for your search
languages, then choose in **Sources** which ones Tankarr may use. The automatic
selection (an empty field) uses every installed source in the language of the
series being searched, including sources installed later. A manual selection
stores Suwayomi's numeric source IDs (`TANKARR_SUWAYOMI_SOURCE_IDS`). A series
is only ever searched in the sources of its own language.

For a single series, open **Download source** on its series page, search the
installed sources and choose **Use this source** on the matching title.
Tankarr saves that source mapping and preference for this series, including
after restart and metadata refresh. The chosen source takes priority when it
offers a usable release; other eligible sources remain available when it
cannot. A source in another language is refused, and normal numbering,
language, ownership and import checks still apply. Existing library files
are kept. **Use automatic source selection** removes the preference while
retaining the verified mappings.

### External mode

Choose **External server** as the **Mode** to use a Suwayomi server you already
run. Enter its **Server URL**, the service root without `/api/graphql` (for
example `http://suwayomi:4567`), and the **Username** and **Password** already
configured in Suwayomi, both or neither. Tankarr never creates or changes the
Suwayomi account. It uses whatever extensions are installed on that server;
install, update and extension management are available only in managed mode.

## Prowlarr

[Prowlarr](https://prowlarr.com) manages your torrent and Usenet indexers.
Through it Tankarr searches for whole volumes, packs and single chapters. It
sends torrent results to [qBittorrent](#qbittorrent) and NZB results to
[SABnzbd](#sabnzbd), then imports the finished files itself.

### Configure Prowlarr

In **Settings → Indexers & torrents**, panel **Prowlarr indexers**:

1. Turn on **Use Prowlarr** and enter the **Server URL**: the address of Prowlarr as
   Tankarr reaches it, without a path, for example `http://prowlarr:9696`.
2. Paste the **API key** from Prowlarr → Settings → General → Security.
3. Click **Test & load indexers** to load the indexers and their categories.
4. **Indexers**: the automatic selection uses every indexer that is enabled in
   Prowlarr and advertises book, literature, manga or comic categories. You can
   pick indexers instead; indexers without such categories cannot be selected.
5. **Categories**: only results in these categories are used, and at least one
   must stay selected. **Select recommended** picks the default: 7000 (Books),
   7020 (EBooks) and 7030 (Comics).

The variables are listed under
[Prowlarr and Internet Archive](configuration.md#prowlarr-and-internet-archive).

### How searches and grabs work

- **Interactive Search** on a series page, for one chapter, one book or the
  whole series, and the manual search on **Wanted** show indexer results next
  to the releases of your Suwayomi sources. Each result is labelled as a
  chapter match, a volume match or a series result and has a **Grab** button.
  For a chapter or book the library already has, the button says
  **Replace file**: the old file stays until the new one is ready and then goes
  to the recycle bin. Only a file that came from an indexer release can be
  replaced this way; delete any other file first. A result that the automatic
  rules reject asks for confirmation first, with its name and the reason: the
  number can be right and the work a different one. The API refuses such a grab
  with status 409 unless the request sets `confirm_rejected`.
- The scheduled Wanted pass asks the indexers by itself for missing chapters,
  for the books that contain them, and for the missing volumes of series
  followed as books. It grabs a result on its own only when the match is
  unambiguous; anything else waits on **System → To confirm**. See
  [Wanted recovery](how-it-works.md#wanted-recovery).
- The optional translation fallback also searches the indexers for editions in
  other languages, see [Translation fallback](translation.md).

For a grab, Tankarr resolves the exact result on the server and removes any API
key from its download link. For a torrent it checks that the magnet link or the
`.torrent` file carries the expected info-hash before handing it to qBittorrent.
The Prowlarr API key never reaches the browser.

Releases from indexers are imported only into series followed in English, after
the [OCR language check](how-it-works.md#language-per-release-and-the-ocr-language-audit).

## qBittorrent

[qBittorrent](https://www.qbittorrent.org) downloads the torrent releases found
through Prowlarr. Chapters from Suwayomi never go through it.

In **Settings → Indexers & torrents**, panel **Torrent client (qBittorrent)**:

| Field | Variable | Default | Notes |
| --- | --- | --- | --- |
| **qBittorrent URL** | `TANKARR_QBITTORRENT_URL` | unset | Web UI address as Tankarr reaches it, for example `http://qbittorrent:8080` |
| **Username**, **Password** | `TANKARR_QBITTORRENT_USERNAME`, `TANKARR_QBITTORRENT_PASSWORD` | unset | Web UI login; set both |
| **Category** (advanced) | `TANKARR_QBITTORRENT_CATEGORY` | `tankarr` | Tankarr treats every torrent in this category as its own |
| **Automatic import** | `TANKARR_TORRENT_AUTO_IMPORT` | on | Import finished downloads once the numbering and language checks pass; when off, they wait in **Activity** for **Import now** |
| **After import** | `TANKARR_TORRENT_COMPLETED_ACTION` | Keep seeding | See below |
| **Orphan grace period (hours)** (advanced) | `TANKARR_TORRENT_ORPHAN_GRACE_HOURS` | 24 | See below |
| **qBittorrent link (browser)** (advanced) | `TANKARR_QBITTORRENT_PUBLIC_URL` | unset | Address a browser can open, for the shortcut on each torrent in Activity |

**Test connection** checks the address and the login.

### Paths seen by the download client

qBittorrent usually runs in its own container, where the download folder has a
different path than in Tankarr's container. Tankarr works with both, like the
remote path mappings of Sonarr and Radarr:

- `TANKARR_QBITTORRENT_SAVE_PATH` (default `/data/downloads/tankarr`) is the
  folder as qBittorrent sees it; Tankarr sends it with every torrent.
- `TANKARR_TORRENT_DOWNLOAD_DIR` (for example `/downloads`) is the same folder
  as Tankarr's container sees it. Without it, finished torrents cannot be
  imported.

Tankarr only reads these files, so a read-only mount is enough to import. With
a read-only mount, a download whose import is refused stays where it is, for
you to inspect. With a writable mount, Tankarr detaches a refused download from
qBittorrent without deleting it and moves its files into a
`.tankarr-download-recycle` folder on the download filesystem, where they are
kept for the recycle-bin retention period. See
[Paths seen by the download clients](configuration.md#paths-seen-by-the-download-clients)
and [Download clients](installation.md#download-clients) for a complete
example.

### Torrents added by hand

When Tankarr's search does not find a release, you can find it on an indexer
yourself and add it to qBittorrent in Tankarr's category. Tankarr never removes
or moves such a torrent. Activity lists it under **Torrents added by hand**
with a guess of its series: choose the series and press **Adopt**. From then on
it is an ordinary download: its progress shows in the queue, and when it
finishes it goes through the same import checks and completed-torrent action as
a release Tankarr grabbed itself. Adoption needs a series with the English
language profile. A torrent in another category is not listed: move it to
Tankarr's category first.

### Numbering in mixed packs

Tankarr preserves explicit volume and chapter markers, including `(v02)` and
`[c001]`, when removing trailing release tags such as `(2024) (Digital) [group]`.
For files with a bare number, a matching release title or containing folder such
as `Series v01-17 + c148-224` (also `Series v01-17 + 148-224`) identifies the
volume and chapter ranges. Preview and import use the same rules.

A bare number beside explicitly numbered books is left unassigned when that
context is missing, conflicting or does not cover the number. Assign its volume
or chapter in the file picker. Packs containing only bare numbers retain their
volume numbering. An archive named `Series 1 – 6` remains unassigned: split it
into individual books or deliberately assign it as an omnibus.

Library scans use the same folder hints and separate volumes and chapters into
import groups for the same series. Unassigned files require a number before
the import can start; their position in the list is not a book number.

### After import

| **After import** | What happens to the torrent |
| --- | --- |
| **Keep seeding** (`seed`, default) | It stays in qBittorrent under qBittorrent's own ratio and time rules. |
| **Remove after import** (`remove_after_import`) | Tankarr deletes it and its files from qBittorrent as soon as the books are in the library. |
| **Remove when seeding is done** (`remove_when_seeded`) | Tankarr deletes it and its files once qBittorrent stops it at its seeding limits. |

About once an hour, Tankarr deletes, with their files, the torrents it added
to its category whose download was deleted afterwards (a series removed, a
chapter unmonitored) and that are older than the orphan grace period. Tankarr
keeps a record of every torrent it hands to qBittorrent and only ever removes
those: a torrent another application or you put in the same category is left
alone and listed on the System page. Torrents outside the category are never
touched.

Moving a managed download to another client category marks that download as
failed without interrupting other downloads. Restore Tankarr's category before
using **Retry**. Retention cleanup checks all retained imports in pages, so a
long history of completed downloads does not hide older seeding jobs.

A magnet link whose metadata no peer delivers within 30 minutes
(`TANKARR_TORRENT_METADATA_TIMEOUT_MINUTES`) is removed from qBittorrent and its
download fails, so the next candidate release gets its turn. The time counts
from the moment qBittorrent starts to fetch the metadata, not while the torrent
waits in its queue, and starts again after **Retry**.

In **Activity**, **Remove release and staging files** removes a release and its
files from the download client; books already imported stay in the library.

## SABnzbd

[SABnzbd](https://sabnzbd.org) downloads the Usenet (NZB) releases found
through Prowlarr. In **Settings → Indexers & torrents**, panel
**Usenet client (SABnzbd)**:

| Field | Variable | Default | Notes |
| --- | --- | --- | --- |
| **SABnzbd URL** | `TANKARR_SABNZBD_URL` | unset | Address as Tankarr reaches it, for example `http://sabnzbd:8080` |
| **API key** | `TANKARR_SABNZBD_API_KEY` | unset | SABnzbd → Config → General → API Key |
| **Category** (advanced) | `TANKARR_SABNZBD_CATEGORY` | `tankarr` | Tankarr treats every download in this category as its own |
| **Completed folder (as SABnzbd sees it)** (advanced) | `TANKARR_SABNZBD_COMPLETE_PATH` | `/data/downloads/usenet` | SABnzbd's completed-downloads folder, as SABnzbd sees it |
| **SABnzbd link (browser)** (advanced) | `TANKARR_SABNZBD_PUBLIC_URL` | unset | Address a browser can open, for the shortcut in Activity |

`TANKARR_USENET_DOWNLOAD_DIR` (for example `/usenet`) is the completed folder as
Tankarr's container sees it; without it, finished Usenet downloads cannot be
imported. A read-only mount is enough. **Test connection** checks the address
and the key, and creates the category in SABnzbd when it is missing.

**Automatic import** and **After import** in the qBittorrent panel apply to
Usenet downloads too. With **Keep seeding**, a finished download stays in
SABnzbd's history; with either removal option, Tankarr deletes it and its files
from SABnzbd right after the import.

**Retry** resubmits a failed NZB even while its failed entry remains in SABnzbd's
history. A download still queued or successfully completed is reused instead.

## Release push

A tool that watches announcements can send each release to Tankarr the moment it
appears, instead of waiting for the next read of the feed. Tankarr judges it
like a release it found itself and answers with the decision.

1. Create a **release push key** under **Settings → Security**. It opens this
   one request and nothing else.
2. Let the tool send every release it sees:

```sh
curl -X POST http://localhost:8787/api/release/push \
  -H "X-Api-Key: $RELEASE_PUSH_KEY" -H "Content-Type: application/json" \
  -d '{"title": "Example Manga v03 (2024) (Digital)", "protocol": "torrent"}'
```

| Field | Meaning |
| --- | --- |
| `title` | The release name. Required. |
| `protocol` | `torrent` (default) or `usenet`. |
| `indexer`, `size_bytes`, `seeders`, `publish_at` | What is known of it; used to judge it. |

Tankarr ignores every link in a push, magnet links included. It looks the
release up in Prowlarr by its exact name, and only when a wanted series accepts
it. A leaked key can therefore start a wanted download from your own indexers,
but cannot supply a torrent of its own. A release that no indexer lists yet is
rejected; send it again later.

The answer holds `accepted`, `status`, `reasons` and the series (`manga_id`):

| `status` | Meaning |
| --- | --- |
| `grabbed` | Sent to the download client. |
| `waiting` | Accepted, and waiting for a better release while its delay runs. |
| `rejected` | Not wanted, or refused by a rule; `reasons` says why. |
| `failed` | Accepted, but Prowlarr or the download client did not answer as needed. |

The answer `503` means that another search or a read of the feed is under way:
send the same release again a minute later. Only missing books and chapters are
filled; owned files are never replaced by a push.

## Internet Archive

[archive.org](https://archive.org) holds scanned and digital comics as whole
volumes in CBZ, CBR and PDF. Tankarr uses it as a direct-download book source,
with no download client: it searches archive.org by the work's title (as an
exact phrase, among text items), reads each item's file list and downloads the
book file itself into the `direct-downloads` folder of the data directory. The
file then goes through the same import path as a finished torrent: identity
review, OCR language check, numbering and page quality. The downloaded copy is
removed once the book is in the library.

- Only the files the uploader provided are considered, not archive.org's own
  converted copies, and only files between 1 MB and 2 GiB.
- Tankarr asks archive.org at most once per second, once per Wanted pass for a
  series, and only for whole books, never chapter by chapter.
- Results rank below every indexer result, so archive.org is the fallback for
  books no indexer carries, typically out-of-print works.
- Like indexer releases, archive.org books are imported only into series
  followed in English.

It is on by default. In **Settings → Indexers & torrents**, panel
**Internet Archive (direct download)**, **Use the Internet Archive**
(`TANKARR_INTERNET_ARCHIVE_ENABLED`) includes archive.org in the series release
search and the Wanted book search, and **Test archive.org** runs a sample search.

## Readers

Tankarr writes a plain folder of CBZ files, so any reader that opens such a
folder works with it. **Settings → Reader** decides which reader the
**Open** and **Read** links in Tankarr point to, and whether Tankarr keeps that
reader's library in step.

| **Reader** | What Tankarr does |
| --- | --- |
| **Tankarr (built-in)** | Opens the CBZ files in its own web reader. Nothing to configure. |
| **Automatic** (default) | Komga when the Komga link is enabled, the URL template when one is set, otherwise the built-in reader. |
| **Komga** | Links to Komga and, with an API key, manages its library: scans, titles and covers. |
| **Kavita** | Links to the matching Kavita series. Kavita scans the folder on its own schedule. |
| **Stump** | Links to Stump and manages its library: scans and covers. |
| **Grimmory** | Links to Grimmory and manages its library: rescans. |
| **URL template** | Builds a series link from a template. |
| **No shortcut** | No reader links. |

**Default reading mode** (`TANKARR_READER_DISPLAY_MODE`) sets how the built-in
reader shows pages: **Automatic**, **Manga (right to left)** or
**Webtoon (vertical)**. See
[Built-in reader and bookmarks](how-it-works.md#built-in-reader-and-bookmarks).

**Tankarr Reader**, the companion app for iPhone and iPad, needs none of these
settings: it connects to Tankarr itself with your login. See
[Tankarr Reader](reader-app.md).

**Discover reader** tries the reader addresses already configured and the usual
Docker service names (`komga:25600`, `kavita:5000`, `stump:10801`, `grimmory:6060`) and fills in
the fields for the reader it finds; it never scans your network, and nothing is
saved until you save. **Test reader connection** checks the current values.
When Tankarr cannot reach the browser address from its container, set
**Reader URL from inside Tankarr** (advanced) to the service name, for example
`http://komga:25600`.

With more than one [library folder](how-it-works.md#library-folders), tell Tankarr
how the reader sees each of them in **Settings → General → Library folders**.

### Komga

Enter the **Komga URL** (the address your browser uses) and a
**Komga API key** from Komga → Account → API keys. With both, Tankarr manages
the Komga library automatically:

- it asks Komga to scan after the download queue drains, and runs a full
  safety-net scan every 360 minutes (`TANKARR_KOMGA_REFRESH_INTERVAL_MINUTES`,
  from 15 to 10080); concurrent requests are merged into one scan;
- it publishes canonical titles, metadata and the selected covers to Komga;
- it empties Komga's trash of the records its own renames and deletions left
  behind, only once the library is proven mounted and complete, and it leaves
  the trash untouched if a single record in it cannot be explained;
- it never changes reading progress.

The API key is sent in the `X-API-Key` header. Komga can also be managed with
an administrator's user name and password over HTTP Basic, configured through
the environment: `TANKARR_KOMGA_LINK_ENABLED=true`, `TANKARR_KOMGA_URL`,
`TANKARR_KOMGA_AUTH_METHOD=basic`, `TANKARR_KOMGA_USERNAME` and
`TANKARR_KOMGA_PASSWORD`. Changing a setting in the Reader panel afterwards
replaces that setup with the panel's values. See
[Reader, Komga and Stump](configuration.md#reader-komga-and-stump).

### Stump

Enter the **Stump URL**, a **Stump username** and **Stump password**, and in
**Library path inside Stump** (advanced, default `/data/comics`) the path at
which Stump's container sees the library folder. Tankarr finds series and books
by their exact folder and file paths, never by title. It asks Stump to scan
after the download queue drains and on the same safety-net interval as Komga,
and uploads the selected covers.

### Grimmory

Enter the **Grimmory URL**, a **Grimmory username** and **Grimmory password**,
and in **Library path inside Grimmory** (advanced, default `/data/comics`) the
path at which Grimmory's container sees the library folder. Grimmory has no API
keys: Tankarr logs in with the account and uses the token it returns. The
account needs the permission to manage libraries, because Tankarr asks Grimmory
to rescan every library whose folder contains that path after the download
queue drains, after deletions and on the same safety-net interval as Komga.
Grimmory runs the rescan in the background; Tankarr does not wait for it.

Create the Grimmory library with the organization mode **one book per file**
(`BOOK_PER_FILE`). Tankarr keeps every book and chapter of a series in one
folder, and in one-book-per-folder mode Grimmory attaches all of them to a
single book as alternative formats. Tankarr then counts them as indexed, but
warns on the System page. Only the book's primary file gets a book link; the
other files have none, because that book opens the primary file.

Grimmory has no series IDs: it groups books by their series name. Tankarr
matches its downloaded files to Grimmory's books by exact file path under the
library path, never by title. A file that Grimmory indexes as more than one book
(overlapping library folders) gets no link. Tankarr links each book to its
Grimmory book page, and links the series to the Grimmory series page when all
matched books share one series name. Tankarr does not publish metadata or
covers to Grimmory.

### Kavita

Enter the **Reader URL** and a **Kavita API key** from Kavita → Settings →
Account → API key. Tankarr uses the key to find the Kavita series that holds a
Tankarr series' files, matched by their paths in the library, and links to it.
It does not start Kavita scans.

In the settings of the Kavita library, open the file types and switch **Images**
off. Kavita has it on by default for a Manga library, reads the covers that
Tankarr stores beside the books as books of their own and then shows every
series twice.

### URL template

**Series URL template** builds a series link from a template, for example
`https://reader.example.com/search?q={title}`. The placeholders are `{title}`,
`{title_raw}`, `{folder}` and `{id}`.

## Notifications

Tankarr sends the same four events to every channel you configure under
**Settings → Notifications**, each panel with its own **Send test
notification** button:

| Panel | Fields | Variables |
| --- | --- | --- |
| **Events** | On chapter imported, On download failed, On decision needed, On series completed, On volume released | `TANKARR_NTFY_ON_CHAPTER_IMPORTED`, `TANKARR_NTFY_ON_DOWNLOAD_FAILED`, `TANKARR_NTFY_ON_DECISION_NEEDED`, `TANKARR_NTFY_ON_SERIES_COMPLETED`, `TANKARR_NTFY_ON_VOLUME_RELEASED` |
| **ntfy** | ntfy URL, Topic | `TANKARR_NTFY_URL`, `TANKARR_NTFY_TOPIC` |
| **Webhook** | URL, Bearer token | `TANKARR_WEBHOOK_URL`, `TANKARR_WEBHOOK_TOKEN` |
| **Discord** | Webhook URL | `TANKARR_DISCORD_WEBHOOK_URL` |
| **Telegram** | Bot token, Chat ID | `TANKARR_TELEGRAM_BOT_TOKEN`, `TANKARR_TELEGRAM_CHAT_ID` |
| **Apprise** | Server URL, Configuration key, Notification URLs | `TANKARR_APPRISE_URL`, `TANKARR_APPRISE_KEY`, `TANKARR_APPRISE_URLS` |

[ntfy](https://ntfy.sh) is active when both the server root and the topic are
set; Tankarr publishes without credentials, so use a topic that accepts
anonymous publishing. The webhook receives one JSON document per event, with
`event`, `title`, `message`, `priority`, `tags`, `at` and event `data` such as
the series and chapter, for Home Assistant, n8n or a script of your own.
Discord gets an embed, red for failures. Telegram needs a bot token from
@BotFather and the chat ID the bot posts to. An
[Apprise API](https://github.com/caronc/apprise-api) server forwards to most
other services, through a stored configuration key or the notification URLs
you give Tankarr. The three events are:

- **Chapter imported**: a verified file was written to the library (normal
  priority).
- **Download failed**: a download job reached Failed (high priority).
- **Decision needed**: new matches waiting on **System → To confirm**, and
  Wanted items that every channel has given up on ("Not obtainable"). Each item
  is announced once (normal priority).

**Send test notification** publishes a real test message with the values
currently in the form, even before you save them. A failed notification never
fails the import or the job that triggered it.

## Monitoring (Prometheus)

`GET /metrics` exposes the library and queue counts, the free space of the
data and library volumes, the last run and state of every scheduled task and
whether an update is available, in the Prometheus text format. It answers
behind the normal login: give Prometheus the API key from **Settings →
Security** as a bearer token, or the login as basic auth.

```yaml
scrape_configs:
  - job_name: tankarr
    scrape_interval: 60s
    static_configs:
      - targets: ["tankarr:8787"]
    authorization:
      credentials: <the API key>
```

Behind a URL base the path is `/<base>/metrics`. A scrape reads a few SQL
aggregates and the state the background loops already keep; it never renders
a page, so it costs milliseconds.

An [app key](configuration.md#app-keys) for metrics opens this page and nothing
else in Tankarr; it is a better choice here than the API key.

## Reader apps (OPDS)

A reader app with OPDS can browse the library, search it by title, download books
and stream single pages. The catalogue is read-only. Its address is
`http://localhost:8787/opds`, behind a URL base `/<base>/opds`.

1. Create an [app key](configuration.md#app-keys) for **reading**.
2. In the app, add an OPDS catalogue (OPDS 1.2) with this address, your user name,
   and the key as the password. The password of your account is refused here.
   The key is needed at home too, also where
   `TANKARR_AUTH_REQUIRED_FOR_LOCAL=false` or a reverse proxy skips the login:
   the app shows what the key's user may see. Only an installation without any
   login is open.

| Part | What an app gets |
| --- | --- |
| Series | Every series with a readable book that your account may see, by title, 50 on a page |
| Books | A series' books in reading order, 25 on a page, with covers |
| Download | The CBZ file as it is in the library; an interrupted download can continue |
| Page streaming | Single pages, for apps with OPDS-PSE. A WebP, AVIF or BMP page is sent as JPEG |

- Books adopted as a folder of pages can be streamed but not downloaded.
- The place where you stop in an app is not sent back to Tankarr.
- Use HTTPS when the app is not on your own network: the key travels with every
  request.
- JPEG copies are kept in `cache/opds-images` in the data directory, up to 512 MB.

## Versioned API

Applications can rely on the addresses below `/api/v1`: later versions only add
to them. The other `/api` addresses serve Tankarr's own pages and can change with
every release. Use an [app key](configuration.md#app-keys):

```sh
curl -H "X-Api-Key: $APP_KEY" "http://localhost:8787/api/v1/search?q=example"
```

| Request | Key for | Answer |
| --- | --- | --- |
| `GET /api/v1/status` | any | Tankarr's version, your user name and role, and what the key may do. |
| `GET /api/v1/search?q=` | requests | Works in the catalogue, and whether the library has them (`in_library`, `series_id`) and what became of your request (`state`). |
| `GET /api/v1/search/comics?q=` | requests | Comic runs of Comic Vine in the same form; `chapter_count` is the number of issues. `adult=true` adds runs whose text marks them as adult. Empty without a Comic Vine key and for a user with a content limit. A user has 20 new searches an hour (`429` with `Retry-After` after that); repeated ones, and those Comic Vine does not answer, are free. |
| `GET /api/v1/requests` | requests | Your own requests, the latest first; `page` and `page_size` (up to 200). |
| `POST /api/v1/requests` | requests | Asks for a title: `title_id` from the search, and if you like `scope` (`all`, `volumes`, `future`), `volumes`, `language` and `note`. A comic (`cv:…`) is requested as a whole, and one that is marked as adult needs `adult: true`. |
| `DELETE /api/v1/requests/<id>` | requests | Takes back a request that nobody answered yet. |

- A list is a page: `items`, `page` (from 1), `page_size` and `total`.
- An error is `{"detail": "<message>"}` with the HTTP status: `401` no or a wrong
  key, `403` not allowed, `404` not found, `409` not possible as things are, `422` a wrong parameter, `429` too many
  wrong keys, `502` the catalogue does not answer.
- An administrator finds the full schema at `/docs`, group **v1**.

## Metadata catalogues

Tankarr identifies works through public catalogues that need no account and no
API key. **Settings → Metadata**, panel **Metadata catalogues**, shows
**MangaBaka · Always on** with a **Test connection** button, and the
**Refresh interval (hours)** (advanced; `TANKARR_METADATA_REFRESH_INTERVAL_HOURS`,
default 168, one week). The interval is for finished works. A work that can
still change is read at least once a day, and twice a day around the release
date of one of its books. A record is replaced only after its catalogue has
answered, and a cover is downloaded again only when its address changes.

- [MangaBaka](https://mangabaka.org) is the catalogue spine. **Add New**
  searches it, and each series' record gives titles, creators, description,
  cover, type, status, counts, official platform links and the identifiers of
  the same work on the other catalogues. Author work lists are refreshed once a
  day (`TANKARR_AUTHOR_REFRESH_INTERVAL_HOURS`, default 24).
- MangaBaka also lists the published editions of a work: language, edition
  (single volume, omnibus, box set), print or digital, publisher, release date
  and ISBN. Tankarr stores them with each metadata refresh, and once a day reads
  the list of books due in the next 30 days. A date is the publisher's; a scan's
  upload date is never used in its place.
- VIZ has no API. When a catalogue links a series to its chapter page on
  [viz.com](https://www.viz.com), Tankarr reads that page as a secondary check
  on the English books and their chapters. Set `TANKARR_VIZ_ENABLED=false` to
  stop it.
- [MangaUpdates](https://www.mangaupdates.com), [AniList](https://anilist.co),
  [Kitsu](https://kitsu.app) and [MyAnimeList](https://myanimelist.net),
  the latter through the public [Jikan](https://jikan.moe) API, are read only
  by the identifiers MangaBaka provides, never searched by title. Their counts
  and statuses corroborate MangaBaka's, see
  [Catalogue consensus](how-it-works.md#catalogue-consensus). A catalogue that
  does not answer only removes one opinion.

**System → Enrich Metadata** refreshes every series immediately. See
[How Tankarr works](how-it-works.md#identity-first) for how the catalogue
decides identity, titles and covers.

## Import lists

Each sync or preview keeps the account, list filters, language and monitoring
mode it started with. Changes made while it runs take effect on the next run.

An import list adds the works of an external reading list to the library. It
is off by default. Tankarr supports one provider, AniList.

### AniList

Enter an AniList user name in **Settings → Metadata**, panel **Import lists**
(`TANKARR_IMPORT_LIST_ANILIST_USERNAME`). The user's manga list must be
public: Tankarr reads it through AniList's public API, without an account or
an API key. A private list or an unknown user stops the sync with an error.

- **Statuses** (`TANKARR_IMPORT_LIST_ANILIST_STATUSES`) chooses which entries
  are read: by default `CURRENT` (Reading) and `PLANNING`. `COMPLETED`,
  `DROPPED`, `PAUSED` and `REPEATING` can be added.
- Each entry is matched to its MangaBaka work by AniList ID, never by title.
  An entry MangaBaka does not know, or maps to more than one work, is skipped
  with the reason; add it by hand from **Add New**.
- A work not yet in the library is added like **Add New** adds it, in the
  default language and with the import list's monitor mode
  (`TANKARR_IMPORT_LIST_MONITOR_MODE`, default `future`: new releases only, no
  backlog search). A finished work cannot be monitored for new releases, so
  with `future` or `all` it is skipped.
- Every entry handled is remembered with one of these outcomes:
  - `added`: Tankarr added the work.
  - `in_library`: the work was already there, for example because another
    AniList entry of the same work added it first (two AniList IDs can map to
    one MangaBaka work; it is added once).
  - `removed`: the work was added or found, and you have since removed it from
    Tankarr. It is not added again, even though it is still on the AniList
    list. Add it by hand from **Add New** if you change your mind.
  - `skipped`: the entry could not be matched (MangaBaka does not know the
    AniList ID or maps it to several works) or Add New refused it. It stays
    skipped until you press **Retry skipped**, for example after the
    catalogue has been corrected. **Retry skipped** never touches `removed`
    entries.
  - `error`: a temporary failure (a catalogue that did not answer). It is tried
    again on the next sync without any action.
- **History is kept per AniList user name** (case-insensitive). Changing the
  user name starts with an empty history: the new account's list is matched
  from scratch, so a work you removed while importing another account's list
  can be added again if it is on the new list. Switching back to the earlier
  user name finds its history intact.
- **Preview** reads the list and matches it exactly like a sync, then shows
  what would be added, what is already in the library and what would be
  skipped, without adding or recording anything. Use it before the first sync.
  A finished work that the monitor mode refuses is only reported as skipped by
  the real sync.

The list is synced every 12 hours (`TANKARR_IMPORT_LIST_INTERVAL_HOURS`) and
on **Sync now**, which also appears as **Import lists** under
**System → Scheduled tasks**. The API:

- `GET /api/import-lists/anilist` lists every entry of the current user name
  with its outcome.
- `POST /api/import-lists/anilist/preview` returns what a sync would add
  (`would_add`) without writing anything.
- `POST /api/import-lists/anilist/sync` runs a sync and returns what it
  fetched, added, found already in the library and skipped.
- `POST /api/import-lists/anilist/retry` queues skipped entries for the next
  sync: all of them, or only `{"external_ids": ["105778"]}`.

## Reading progress to AniList

Every user can send what they finish in the built-in reader to their own
AniList manga list. It is off by default and goes one way: Tankarr reads the
entry only to compare it, and nothing from AniList changes the library.

**Set-up, once, by an administrator.** Create an application in the
[AniList developer settings](https://anilist.co/settings/developer) with the
redirect URL `https://anilist.co/api/v2/oauth/pin`. Enter its client ID and
secret in **Settings → Metadata**, panel **AniList progress**.

**Each user**, on the **Bookmarks** page under **AniList progress**:

1. Open AniList, allow the application, and paste the code it shows.
2. Press **Show what would change**. For the first sync the books before each
   bookmark count as read. Nothing is sent yet.
3. Press **Start sending**.

What is sent:

- A book counts as finished after two seconds on its last page. A chapter
  raises the chapter progress and a volume the volume progress. Books without
  a whole number are not sent; a split chapter (12.1, 12.2) is sent when its
  last part is finished and a later chapter is known.
- Updates go out about five minutes later, so several books in a row are one
  update. AniList may show them in the user's activity.
- Series are matched by the AniList ID stored for them, never by title.
- Progress is only raised. The list status stays as it is: Tankarr completes
  or reopens nothing. Titles that are not on the list, private entries and
  completed titles are left alone, and so is a number above AniList's total.
- After a failure Tankarr tries up to ten times, with growing pauses. After
  that the next finished book of the series tries again.

AniList gives access for a year and has no way to renew it. When it ends, or
when the user withdraws it, sending stops and the Bookmarks page and the reader
ask to connect again. **Disconnect** deletes the stored access; the permission
itself is withdrawn in the user's AniList settings. The access tokens are in
`anilist-tokens.json` in the data directory, readable by Tankarr's user only.
They are not part of a backup, so after a restore each user connects again.

Whoever Tankarr lets in without a login is the first administrator, and can
connect or disconnect that account too. For a user of an identity provider
sending pauses when the last sign-in is more than 30 days ago, or when your
lists no longer allow them.

## Discovery

Turn it on under **Settings → Metadata**, panel **Discovery**
(`TANKARR_DISCOVERY_ENABLED`). The **Discover** page then offers titles to add:
the rankings of MangaBaka and AniList, volumes going on sale within 30 days in
your languages, and announced titles. Each title has a page with its
description, credits, volumes with their dates, related and similar titles,
and the **Add** button of Add New. A series of the library links to the same
page through **Similar titles**. Novels are left out.

- Titles are matched to a MangaBaka work by AniList ID, never by title. One
  MangaBaka does not know cannot be added, so it is not listed.
- Answers are kept in memory: rankings for 6 hours, similar titles for a day.
  Only opening a list asks for it.
- If one catalogue does not answer, the list holds the titles of the other, or
  its own previous ones, and names it in `unavailable`. It is asked again after
  a minute.
- `TANKARR_DISCOVERY_MAX_RATING` hides titles above a content rating. AniList
  does not give one, so its titles stay hidden until MangaBaka has matched
  them, unless the limit is `pornographic`. `unrated` counts them.

The API. A list answers
`{"results": [...], "unavailable": [...], "unrated": 0}`:

- `GET /api/discover/trending`, `/api/discover/popular` and
  `/api/discover/upcoming`
- `GET /api/discover/genres/{genre}`, for example `slice_of_life`
- `GET /api/discover/titles/{id}`, one title with an ID such as `mb:377`; its
  `volumes` or `relations` are `null` when MangaBaka did not answer for them
- `GET /api/discover/titles/{id}/similar`

## Translation fallback

When no release exists in a series' language, Tankarr can machine-translate a
book or chapter from another language. It is off by default, both globally and
for each series. Configure **Settings → Translation** (an OpenAI-compatible
**AI provider API base URL**, **AI model** and **AI provider API key**, and
optionally an external processor under advanced settings), then enable the
fallback in each series' Edit dialog. OCR and lettering run on the Tankarr host
by default; the AI provider receives the recognized dialogue text and may
charge for it. The variables are listed under
[Translation](configuration.md#translation), and
[Translation fallback](translation.md) explains the whole process.

## External services Tankarr contacts

Besides the services you configure yourself (Prowlarr and, through it, your
indexers; qBittorrent; SABnzbd; your readers; your ntfy server; your AI
provider or translation processor), Tankarr contacts only these public
services. Unless noted, its requests identify themselves with the user agent
`Tankarr/<version> (+https://github.com/Renzodef/tankarr)`.

| Service | Address | When |
| --- | --- | --- |
| MangaBaka | `api.mangabaka.org` | Searches in Add New, series and author records, published editions, metadata refreshes; discovery, when enabled |
| MangaUpdates | `api.mangaupdates.com` | Metadata refreshes, by catalogue ID |
| AniList | `graphql.anilist.co` | Metadata refreshes, by catalogue ID; the AniList import list, when a user name is set; discovery, when enabled; reading progress, for users who turned it on (connecting an account also asks `anilist.co`) |
| VIZ | `www.viz.com` | Metadata refreshes of series linked to VIZ: the public chapter page, read with a browser's user agent. Off with `TANKARR_VIZ_ENABLED=false` |
| Kitsu | `kitsu.io` | Metadata refreshes, by catalogue ID |
| Jikan (MyAnimeList data) | `api.jikan.moe` | Metadata refreshes, by catalogue ID |
| Metron | `metron.cloud`, `static.metron.cloud` | Metadata refreshes of Western and European comics, when an account is set |
| Open Library | `openlibrary.org`, `covers.openlibrary.org` | Metadata refreshes, by title and author: published editions and their covers |
| Wikipedia | `en.wikipedia.org` | Metadata refreshes, by title: the lists of books and their chapters |
| MangaDex | `api.mangadex.org`, `uploads.mangadex.org` | Metadata refreshes, by title or ID: which chapters a book holds, and book covers |
| Catalogue image hosts | The image servers of MangaBaka and of the catalogues its records link to (AniList, MangaUpdates, Kitsu, MyAnimeList, Anime-Planet, Anime News Network) | Downloading the covers named in catalogue records; other hosts are refused |
| Internet Archive | `archive.org` | When enabled: searches, item file lists and book downloads |
| GitHub | `api.github.com`, `github.com` | Managed Suwayomi only: checking for and downloading Suwayomi-Server releases (at install and once a day), and the extension repository's index and packages |

The websites behind your Suwayomi extensions are contacted by the Suwayomi
server, managed or external, when it searches and downloads for Tankarr.
**Discover reader** contacts only the reader addresses you configured and the
Docker service names listed under [Readers](#readers).
