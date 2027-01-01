---
description: Every Tankarr environment variable - its default, allowed values, and where to change it on the Settings page.
---

# Configuration reference

Tankarr is configured with environment variables whose names start with
`TANKARR_`. Most of them can also be changed on the **Settings** page of the
web interface. This page lists every variable, its default and what it does.

## How configuration works

Tankarr reads its environment variables when it starts. When it runs from
source it also reads a `.env` file in its working directory; a variable set in
the real environment wins over the same variable in that file. The `.env` file
that Docker Compose reads next to `docker-compose.yml` is a different thing:
Compose only uses it to fill in the `${...}` references of the Compose file, so
a variable reaches Tankarr only if the Compose file passes it under
`environment:`.

Write booleans as `true` or `false` and lists as comma-separated values. To
keep a default, leave the variable out: an empty value is not the same as an
unset one. An empty path means the working directory, and an empty number or
choice stops Tankarr at startup.

Values saved on the Settings page are stored in the database
(`tankarr.sqlite3` in the data directory) and from then on take precedence over
the environment, also after a restart. Clearing a field on the page saves an
empty value; it does not bring back the environment value.

Secrets (passwords, API keys and tokens) saved on the Settings page are not
stored in the database. They go to a separate file, `metadata.env` in the data
directory (`/config/metadata.env` in the container), created with mode 0600 so
that only the user Tankarr runs as can read it. A secret in that file takes
precedence over the environment. Clearing the field removes it from the file,
and the environment value, if any, applies again after the next restart.
Secrets are never sent back to the browser, whether they come from the
environment or from the secrets file: the page only shows that one is set.
Backups contain the secrets.

Changes saved on the Settings page apply immediately, without a restart.
Environment variables are read only at startup: after changing one, restart
Tankarr. With Docker, recreate the container so that it receives the new
environment, for example with `docker compose up -d`. Rows marked **Restart
required** have no field on the Settings page.

In the tables, "Settings → General" names the tab of the Settings page where a
variable can be changed. "(advanced)" means the field appears only after
switching on **Show advanced** at the top of the page; other words in
parentheses say when the field is shown.

The Settings page saves through the settings API, `PUT /api/settings`, which
uses the variable names in lower case without the prefix (`downloads_paused`
for `TANKARR_DOWNLOADS_PAUSED`). The API also accepts some settings that have no
field on the page: `downloads_paused`, `provider_priority`,
`page_quality_recovery_enabled`,
`suwayomi_language`, `suwayomi_public_url`,
`setup_completed_at`, `komga_link_enabled`, `komga_url`, `komga_internal_url`, `komga_library_id`,
`komga_auth_method`, `komga_api_key`, `komga_username`, `komga_password` and
`komga_refresh_interval_minutes`. Values saved through the API apply
immediately and are stored like the ones saved on the page. Tankarr saves some
of them itself: installing the managed Suwayomi server switches Suwayomi on,
the setup checklist records its completion, and choosing Komga on the Reader
tab sets up the Komga link.

Addresses saved on the Settings page for Suwayomi, Prowlarr, qBittorrent and
the Reader vision model,
and Komga addresses that use plain `http://`, must be a root address (no path)
on your own network: a host name without dots (such as the Docker service name
`prowlarr`), `localhost`, a name ending in `.local`, `.lan` or `.home.arpa`, or
a private, loopback, link-local or Tailscale (`100.64.0.0/10`) IP address. The
environment variables are not limited to local addresses.

## Container defaults

The Docker image sets these variables. Keep them, and map your own folders
onto the container paths with volumes (see [Installation](installation.md)):

```sh
TANKARR_HOST=0.0.0.0
TANKARR_PORT=8787
TANKARR_DATA_DIR=/config
TANKARR_LIBRARY_DIR=/library
TANKARR_IMPORT_DIR=/import
TANKARR_FRONTEND_DIR=/app/frontend/dist
```

The image also reads four variables that Tankarr itself never sees:

| Variable | Default | Description |
| --- | --- | --- |
| `PUID`, `PGID` | `1000`, `1000` | User and group the application runs as when the container starts as root: the owner of your folders. See [File permissions](installation.md#file-permissions). |
| `UMASK` | `022` | Permissions mask of the files Tankarr writes; `002` makes them group-writable. |
| `TZ` | `Etc/UTC` | Time zone of log timestamps and the nightly maintenance window. |

## Docker Compose variables

The `docker-compose.yml` in the repository uses a few variables of its own.
Compose substitutes them when it creates the container, from your shell or
from the `.env` file next to the Compose file; Tankarr never reads them.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_HOST_CONFIG_DIR` | `./data` | Host folder mounted at `/config`. |
| `TANKARR_HOST_LIBRARY_DIR` | `./data/library` | Host folder mounted at `/library`. |
| `TANKARR_HOST_IMPORT_DIR` | `./data/import` | Host folder mounted read-only at `/import`. |
| `TANKARR_HOST_TORRENT_DIR` | `./data/downloads/tankarr` | Host folder mounted read-only at `/downloads`: the folder where qBittorrent saves Tankarr's torrents. |
| `TANKARR_HOST_USENET_DIR` | `./data/downloads/usenet` | Host folder mounted read-only at `/usenet`: SABnzbd's completed folder. |
| `TANKARR_BIND_ADDRESS` | `127.0.0.1` | Host address the web port is published on. The default accepts connections only from the Docker host itself; `0.0.0.0` publishes it on every interface. |
| `TANKARR_IMAGE_TAG` | `latest` | Tag of `ghcr.io/renzodef/tankarr` to run: `latest`, a version such as `1.2` or `1.2.3`, or `branch-<name>` for a branch under test. See [Upgrading](upgrading.md). |

The same file publishes the web interface on the host port given by
`TANKARR_PORT` (default `8787`).

## Automatic chapter retirement

These controls apply to the automatic rule that retires loose chapters once
all expected books are owned. Explicit book assembly still proves every source
page and always recycles its inputs. Both controls are environment-only;
restart Tankarr after changing them.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_RETIRE_REDUNDANT_CHAPTERS` | `verified` | `off` disables the automatic rule. `verified` requires a positive content match (at least 80% of pages), one uniquely numbered book, agreement with the chapter map, and coverage of at least 90% of its mapped loose chapters. Unreadable or unverified files stay. `on` explicitly selects the legacy map-only policy and is not recommended. |
| `TANKARR_RETIRE_RECYCLE` | `true` | Keep automatically retired chapters in the recycle bin for the configured retention period. `false` permits permanent deletion; it is not recommended. |

## Server and storage

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_HOST` | `0.0.0.0` | Address the web server listens on. `0.0.0.0` accepts connections on every interface, `127.0.0.1` only from the same machine. While it is anything other than `127.0.0.1`, `::1` or `localhost`, the Settings page refuses to remove the login. Restart required. |
| `TANKARR_PORT` | `8787` | Port of the web interface and the API. Restart required. |
| `TANKARR_LOG_LEVEL` | `info` | Detail of the application log: `debug`, `info`, `warning` or `error`. The console (`docker logs`) and the log file share it; the file, `logs/tankarr.log` in the data directory, rotates at 5 MB and keeps five predecessors, and System → Logs tails and downloads it with known secrets masked. `debug` also writes one line per HTTP request. Applies at once. Settings → General (advanced). |
| `TANKARR_URL_BASE` | *empty* | Path Tankarr is served under behind a reverse proxy, for example `/tankarr`: the interface answers at `/tankarr/`, the API at `/tankarr/api/...`, and outside the base only the health checks (`/api/health`, `/api/ready`) answer, so a container runtime need not know it. The proxy must forward the path unchanged. Empty serves everything from the root. Restart required. |
| `TANKARR_DATA_DIR` | `data`; image: `/config` | Directory for Tankarr's own data: the database, the secrets file, covers, caches, staging space for downloads, login sessions, the managed Suwayomi server and, unless `TANKARR_BACKUP_DIRECTORY` is set, the backups. A relative path starts from the working directory. Must be writable. Restart required. |
| `TANKARR_LIBRARY_DIR` | `data/library`; image: `/library` | The library Tankarr writes, one folder per series. Point your reader at the same folder. Must be writable. Restart required. More folders can be added in Settings → General → Library folders; see [Library folders](how-it-works.md#library-folders). |
| `TANKARR_LIBRARY_FOLDER_TEMPLATE` | `{Series} ({Authors})` | Name of each series folder. Tokens: `{Series}` (required) and `{Authors}`. Changing it renames nothing by itself: review the proposed moves and collisions, then apply them; see [Naming and portable metadata](how-it-works.md#naming-and-portable-metadata). Restart required. |
| `TANKARR_LIBRARY_FILE_TEMPLATE` | `{Series} - {Volume} {Chapter} [{Language}]` | Name of each CBZ, without the extension. Tokens: `{Series}`, and the required `{Volume}` (for example `v027`), `{Chapter}` (for example `c012.5`) and `{Language}`. A token without a value is left out with its brackets. Text around the tokens is limited to 40 bytes and cannot contain `/ \ : * ? " < > |` or braces. Restart required. |
| `TANKARR_IMPORT_DIR` | *unset*; image: `/import` | Folder that **Library Import** scans for files you already own; read access is enough. Without it, Library Import only takes files uploaded from the browser. Restart required. |
| `TANKARR_FRONTEND_DIR` | *unset*; image: `/app/frontend/dist` | Folder with the built web interface (`index.html` and `assets/`). Unset: `frontend/dist` in the source tree Tankarr runs from. If the folder does not exist, only the API is served. Restart required. |

## Languages

Languages are written as codes. Supported codes: `ar`, `bg`, `bn`, `ca`, `cs`,
`da`, `de`, `el`, `en`, `es`, `es-la`, `fa`, `fi`, `fil`, `fr`, `he`, `hi`,
`hu`, `id`, `it`, `ja`, `ja-ro`, `ko`, `ko-ro`, `lt`, `mn`, `ms`, `my`, `nl`,
`no`, `pl`, `pt`, `pt-br`, `ro`, `ru`, `sr`, `sv`, `th`, `tr`, `uk`, `vi`,
`zh`, `zh-hk`, `zh-ro`.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_SEARCH_LANGUAGES` | `en` | The reading languages available when adding a series, comma-separated, for example `en,it`. Catalogue searches and translation source languages are independent of this list. In managed mode, Suwayomi extensions are installed for these languages unless `TANKARR_SUWAYOMI_SOURCE_IDS` lists sources. Settings → General. |
| `TANKARR_DEFAULT_LANGUAGE` | `en` | Language preselected for searches and new series. It must be one of the search languages, otherwise Tankarr does not start. Settings → General. |

## Monitoring and Wanted

The release monitor checks monitored series for new chapters. The Wanted
search looks again, on its own schedule, for monitored chapters and books that
are still missing from the library. A series whose Wanted searches keep finding
nothing is looked at less often: after 6 hours, then 1, 3, 7 and 30 days. A
queued release, a newly found source or a newly missing book resets that, and a search you start
yourself ignores it.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_MONITOR_ENABLED` | `true` | Run the release monitor. When `false`, the scheduled Wanted search does not run either. Settings → General. |
| `TANKARR_MONITOR_INTERVAL_SECONDS` | `1800` | Global pause between monitor cycles, in seconds: 5 to 86400 (Settings accepts 60 to 86400). All unfinished series, including hiatus and undated works, use this interval regardless of their newest release date. MangaBaka publication status takes precedence; completed works are checked weekly. Never-checked series are due immediately. Checks are sequential and resume oldest first after a restart. Settings → General (advanced). |
| `TANKARR_MONITOR_CYCLE_BUDGET_SECONDS` | `480` | How long one monitor cycle may spend refreshing series, in seconds: 30 to 3600. Further series that are already due wait for later cycles, oldest first, with unfinished series going first. Once three quarters of the budget is used, the rest is left for series that are not publishing, unless none of those are waiting. 480 is 8 minutes, inside the default 30-minute pause, so the managed Suwayomi server can stop and catalogue cleanup can run. Restart required. |
| `TANKARR_MONITOR_SERIES_TIMEOUT_SECONDS` | `90` | How long one series may take to refresh, in seconds: 5 to 300. A series that does not answer is recorded as a failure and left for at least six hours, instead of stalling the cycle. Restart required. |
| `TANKARR_WANTED_SEARCH_ENABLED` | `true` | Run the Wanted search on a schedule. The upgrade and cleanup passes described under [Sources and acquisition preferences](#sources-and-acquisition-preferences) run at the end of every Wanted pass. Settings → General. |
| `TANKARR_WANTED_SEARCH_INTERVAL_SECONDS` | `21600` | Time between scheduled Wanted passes, in seconds: 900 to 604800 (21600 is 6 hours). Settings → General (advanced). |
| `TANKARR_WANTED_SEARCH_BUDGET` | `25` | Most series one Wanted pass looks at, most overdue first; the others wait for the next pass. Also applies to passes you start yourself. 1 to 500. Restart required. |
| `TANKARR_FEED_SYNC_ENABLED` | `false` | Read the newest releases of the Prowlarr indexers and grab the ones Wanted is missing, without waiting for the Wanted search. Needs the release monitor and Prowlarr. Settings → General. |
| `TANKARR_FEED_SYNC_INTERVAL_SECONDS` | `900` | Time between two reads of the feed, in seconds: 900 to 21600 (900 is 15 minutes). After a failure the pause doubles, up to 6 hours. Settings → General (advanced). |
| `TANKARR_FAILED_DOWNLOAD_RETRY_ENABLED` | `false` | Search for another release as soon as an indexer download fails, instead of at the next Wanted search. After three failed releases of the same book or chapter within a day it is left to the Wanted search. A full disk, an unreachable client or a download you removed yourself starts no search. Settings → General. |
| `TANKARR_USENET_DELAY_MINUTES` | `0` | How long a new Usenet release waits for a better one, in minutes from its posting: 0 to 20160 (14 days). When the first waiting release of a book or chapter is due, the best one is taken. Waiting releases are listed under Activity, where each can be grabbed or dropped. `0` grabs at once. Settings → General (advanced). |
| `TANKARR_TORRENT_DELAY_MINUTES` | `0` | The same for torrents. Give torrents a delay and Usenet none to prefer Usenet when both appear within that time. Settings → General (advanced). |
| `TANKARR_RELEASE_REVISION_UPGRADES_ENABLED` | `false` | Replace an owned book or chapter when the same group posts a corrected version of it (`v2`, `repack`, `proper`). Needs the indexers' feed (`TANKARR_FEED_SYNC_ENABLED`). The old file goes to the recycle bin when the new one is imported. Only files whose release Tankarr recorded at import. Settings → General (advanced). |
| `TANKARR_TORRENT_STALLED_TIMEOUT_MINUTES` | `0` | Give up a torrent that qBittorrent reports as stalled and that has made no progress for this long, in minutes: 0 to 43200. The torrent and its unfinished files are removed from qBittorrent and the release is blocklisted. Counting starts again when Tankarr starts. `0` waits forever. Settings → General (advanced). |

## Sources and acquisition preferences

These settings decide which release Tankarr takes when several sources offer
the same chapter or book, and what it may do with files you already have. A
chapter published in the last 21 days counts as new; anything older is
backlog. All configured sources remain eligible; publisher editions do not limit the latest chapter.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_RELEASE_PREFERENCE_PROFILE` | `balanced` | Which kind of source comes first: `balanced` keeps Tankarr's normal order for new chapters and backlog, `official` puts publisher platforms first, `curated` puts curated scanlation catalogues first. Language and numbering rules always apply, and the source lists below take precedence. Settings → Sources. |
| `TANKARR_SOURCE_PRIORITY_FRESH` | *empty* | Optional source order for new chapters, comma-separated, for example `suwayomi:mangaplus,suwayomi:weebcentral`. Each entry is a provider (`suwayomi`), `provider:source-id` or `provider:source-name`, using letters, digits, `-` and `_`. A source name of 4 or more characters also matches longer names that start with it. Unlisted sources come after the listed ones, in their usual order. Settings → Sources. |
| `TANKARR_SOURCE_PRIORITY_BACKFILL` | *empty* | The same for backlog chapters and for upgrades. Empty: the order of `TANKARR_PROVIDER_PRIORITY`. Settings → Sources. |
| `TANKARR_SOURCE_UPGRADE_ENABLED` | `false` | Replace a chapter you own when a strictly preferred source offers the same chapter in the same language and numbering. The old file stays until the replacement is verified, then goes to the recycle bin. A queued upgrade is changed or cancelled when the ranking changes. Runs during each Wanted pass. Settings → Sources. |
| `TANKARR_BOOK_UPGRADE_ENABLED` | `false` | Treat chapters as placeholders: keep hunting Prowlarr and archive.org for a book whose chapters are all on disk. The chapter files stay until the duplicate cleanup proves from the pages that the book holds them. Up to 3 series per Wanted pass, each at most once a day. English series only. Settings → Sources. |
| `TANKARR_PAGE_QUALITY_RECOVERY_ENABLED` | `true` | During each Wanted pass, compare imported chapters with the page size of the rest of the series and download a replacement for those that carry only a fraction of it, when another source has the chapter. Nothing is deleted without a replacement. Restart required. |
| `TANKARR_DUPLICATE_CLEANUP_ENABLED` | `true` | When the map of chapters to volumes, checked against the pages, proves that a chapter file is already inside a book you own, move the chapter file to the recycle bin during the next Wanted pass (at most 10 series per pass). When `false`, duplicates are only reported on the series page. Settings → Sources. |
| `TANKARR_PREFERRED_UNIT` | `volumes` | `volumes` or `chapters`: fallback preference when the media and edition do not determine the format. A finished work with a reliable volume edition follows volumes; an explicit series choice takes precedence. Settings → Sources. |
| `TANKARR_ENFORCE_COMPLETE_VOLUMES` | `false` | A rule rather than a preference: no acquisition path (add-time search, source refresh, scheduled and manual Wanted searches, slot searches, failover, retries, chapter recovery, indexer searches) queues a chapter release or a release in another language than the series'. Whole volumes and packs of identified volumes are still queued; a missing volume stays Wanted until one is offered. Queued chapter jobs never start. The series page shows the policy. Settings → Sources. |
| `TANKARR_ASSEMBLE_BOOKS_AUTOMATICALLY` | `false` | Global automatic assembly for every monitored series followed as volumes. Requires confirmed book boundaries and all input chapters. Legacy per-series assembly flags are ignored. Turning this off prevents new automatic assemblies; an in-progress publication finishes safely. Manual preview/assembly remains available. |
| `TANKARR_AUTO_UNIT_STRATEGY` | `true` | Automatically follow a finished work in volumes when its edition count is reliable, including Japanese scrolling publications with a book edition. Other webtoons stay on chapters. An explicit series format takes precedence; chapter monitoring is preserved for confirmed-map recovery. On an automatic switch, queued ordinary chapter grabs are cancelled, while manual and assembly-fallback jobs are preserved. Settings → Sources. |

## Suwayomi

Suwayomi runs the Mihon/Tachiyomi-compatible extensions that Tankarr uses as chapter
sources. In `managed` mode Tankarr downloads, runs and updates the official
Suwayomi-Server inside its own container (the image includes Java). In
`external` mode it connects to a Suwayomi server you run yourself.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_SUWAYOMI_ENABLED` | `false` | Use Suwayomi as a chapter source. Installing the managed server from Settings → Sources switches this on. Settings → Sources. |
| `TANKARR_SUWAYOMI_MODE` | `managed` | `managed` or `external`. A managed server listens only inside the container unless Tankarr has a login; then it also serves its own web interface on container port 4567, protected by the same user name and password. Settings → Sources. |
| `TANKARR_SUWAYOMI_MANAGED_HEAP_MB` | `256` | Maximum Java heap of the managed server, in MiB: 128 to 1024. With a large extension catalogue, 512 is a safer value; raise it if the log shows `OutOfMemoryError`. Saving a new value restarts the managed server. Settings → Sources (advanced, managed mode). |
| `TANKARR_SUWAYOMI_MANAGED_METASPACE_MB` | `384` | Maximum Java Metaspace for the managed server, in MiB: 128 to 1024. Metaspace stores Java class metadata and is separate from the Java heap. Raise it if the log shows `OutOfMemoryError: Metaspace`. Saving a new value restarts the managed server. Settings → Sources (advanced, managed mode). |
| `TANKARR_SUWAYOMI_AUTO_UPDATE` | `false` | Managed mode: install newer Suwayomi-Server releases automatically during the daily maintenance. Off: Tankarr installs the release it was tested with (pinned, with its SHA-256, in `tankarr/suwayomi_runtime.py`), reports newer releases on the System page and in the panel, and upgrades only when you press **Update**. Extensions are updated only from the configured repository either way. Settings → Sources (managed mode). |
| `TANKARR_SUWAYOMI_AUTO_INSTALL_OFFICIAL` | `true` | Managed mode: when a work's catalogue record names a free official platform (for example MANGA Plus, WEBTOON, Tapas, Comikey or Manga UP!), install that platform's extension so it becomes a source for the work. Settings → Sources (managed mode). |
| `TANKARR_SUWAYOMI_URL` | `http://suwayomi:4567` | Root address of your own Suwayomi server, without `/api/graphql`. Used only in external mode. Settings → Sources (external mode). |
| `TANKARR_SUWAYOMI_USERNAME` | *unset* | User name configured on your Suwayomi server, in external mode. Set it together with the password. Settings → Sources (external mode). |
| `TANKARR_SUWAYOMI_EXTENSION_STORE` | *empty* | Index URL (https) of the Mihon/Tachiyomi-compatible extension repository the managed server installs extensions from, usually ending in `index.min.json`. Tankarr ships no repository and recommends none: choose one you trust. Empty: no extensions can be installed and **System** shows an alert. Applied when the managed server restarts. Settings → Sources (managed mode). |
| `TANKARR_SUWAYOMI_PASSWORD` | *unset* | Password of that user. Secret; stored in the secrets file. Settings → Sources (external mode). |
| `TANKARR_SUWAYOMI_PUBLIC_URL` | *unset* | Address a browser uses for the **Open Suwayomi** link on Settings → Sources, for example `http://nas.local:4567`. Unset: in managed mode, port 4568 on the host name the browser uses for Tankarr; in external mode, `TANKARR_SUWAYOMI_URL`. Restart required. |
| `TANKARR_SUWAYOMI_LANGUAGE` | `en` | Language of the sources that **Test & load sources** lists and counts, and the language assumed for a source that does not report one. Searches use the language of the series, not this value. Restart required. |
| `TANKARR_SUWAYOMI_SOURCE_IDS` | *empty* | Comma-separated numeric IDs of the Suwayomi sources to use, as listed by **Test & load sources**. Empty: every installed source in the language being searched, including sources installed later; in managed mode Tankarr then also installs the store's extensions for the search languages, except NSFW, obsolete ones and a few that cannot work inside its container. Settings → Sources. |
| `TANKARR_SUWAYOMI_SEARCH_TIMEOUT_SECONDS` | `30` | Time limit for one search on one Suwayomi source, and for each source probe, in seconds: 2 to 120. Restart required. |
| `TANKARR_SUWAYOMI_IDLE_SHUTDOWN_MINUTES` | `10` | Managed mode: stop Suwayomi after this many minutes with no download, source search, chapter fetch or monitor pass using it, and start it again when one of those needs it. `0` keeps the server running for the life of the process (the previous behaviour, and the right choice if you use Suwayomi's own web interface for longer than the timeout). The status stays available while it is stopped and shows Idle; opening extensions or starting a download starts it and waits until it is ready. Restart required. |
| `TANKARR_SUWAYOMI_CATALOGUE_CLEANUP_ENABLED` | `true` | Managed mode: periodically delete Suwayomi catalogue rows Tankarr does not track (not in the library, not a monitored source, not touched recently, and not marked downloaded or read inside Suwayomi). External mode is left alone. The server is stopped for the pass and, when idle shutdown is on and nothing is waiting, left stopped. Restart required. |
| `TANKARR_SUWAYOMI_CATALOGUE_CLEANUP_INTERVAL_HOURS` | `6` | Hours between catalogue cleanup passes: 1 to 168. A pass that finds the server busy waits 15 minutes and tries again. A pass that finished inside this interval is not repeated, including the one the release monitor runs after its Suwayomi batch. Restart required. |
| `TANKARR_SUWAYOMI_CATALOGUE_MAX_AGE_HOURS` | `24` | How long a Suwayomi manga that Tankarr recently looked at is kept, in hours: 1 to 2160. Older rows that nothing else protects are removed. Restart required. |
| `TANKARR_SUWAYOMI_CATALOGUE_COMPACT` | `true` | During daily maintenance, rewrite the managed database file when it is larger than 64 MiB and has grown by at least 32 MiB since the last compaction (or has never been compacted). Ordinary monitor passes do not trigger standalone compaction; cleanup passes that delete rows can still compact them. The file does not shrink on its own after deletes. A stable file is left alone. Compaction runs while the server is stopped and, with idle shutdown on, does not start it again. Restart required. |

## Prowlarr and Internet Archive

Prowlarr gives Tankarr access to your torrent and Usenet indexers. Torrent
releases are sent to qBittorrent, NZB releases to SABnzbd. archive.org is
searched and downloaded directly.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_PROWLARR_ENABLED` | `false` | Search your indexers through Prowlarr for books and chapters: in Interactive Search on series and Wanted, and in the automatic Wanted recovery, which grabs only unambiguous matches. Needs the API key. Settings → Indexers & torrents. |
| `TANKARR_PROWLARR_URL` | `http://prowlarr:9696` | Root address of Prowlarr as Tankarr reaches it, without a path. Settings → Indexers & torrents. |
| `TANKARR_PROWLARR_API_KEY` | *unset* | Prowlarr API key, from Prowlarr → Settings → General → Security. Secret; stored in the secrets file. Settings → Indexers & torrents. |
| `TANKARR_PROWLARR_INDEXER_IDS` | *empty* | Comma-separated Prowlarr indexer IDs to search. Empty: every indexer enabled in Prowlarr; the category filter still applies. Settings → Indexers & torrents. |
| `TANKARR_PROWLARR_CATEGORIES` | `7000,7020,7030` | Comma-separated Newznab category IDs to search. Results in other categories are ignored. The default covers Books, Books/EBook and Books/Comics. Settings → Indexers & torrents. |
| `TANKARR_PROWLARR_DAILY_SEARCHES` | `0` | Most searches sent to the indexers in any 24 hours, for indexers that allow only so many a day: 0 to 100000, 0 is no limit. One search goes to every indexer, so use the smallest limit among them and leave room for [feed sync](#monitoring-and-wanted), whose reads (about 96 a day at 15 minutes) are not counted here. At the limit automatic searches wait and are repeated later; a search you start yourself in Interactive Search still goes through and counts. Settings → Indexers & torrents (advanced). |
| `TANKARR_PROWLARR_PREFERRED_TERMS` | *empty* | Rank titles with more distinct matching terms first within the same volume coverage and protocol, before digital and publisher bonuses. See [title filters](#automatic-release-title-filters). |
| `TANKARR_PROWLARR_REQUIRED_TERMS` | *empty* | Require every listed term. See [title filters](#automatic-release-title-filters). |
| `TANKARR_PROWLARR_BLOCKED_TERMS` | *empty* | Exclude a release if any listed term matches, even a preferred one. See [title filters](#automatic-release-title-filters). |
| `TANKARR_INTERNET_ARCHIVE_ENABLED` | `true` | Use archive.org as a source of whole volumes (CBZ, CBR, PDF), searched by title in the series release search and the Wanted book search. Tankarr downloads the file itself, without a download client, and applies the same identity, language and page-quality checks as to any release. archive.org ranks below every indexer. Settings → Indexers & torrents. |

### Automatic release title filters

Set these optional environment variables and restart Tankarr to filter automatic
Prowlarr chapter and volume searches, including packs. Interactive searches,
manual grabs and other providers are unchanged. Existing match, language and
seeder checks still apply. The defaults leave selection unchanged.

Use comma-separated literal words or phrases, up to 2,000 characters per
setting. Matching ignores case and requires a boundary on both sides.
Spaces, punctuation and underscores count as boundaries. For example, `raw`
matches `[RAW]` but not `drawing`. List each spelling and inflection you want
to match. For example, `Color` alone misses `Colored` and `Colour`. To block all
three, use `Color,Colored,Colour`. This also excludes titles such as
`Colour Pages Restored`, even for a black-and-white edition. Regular expressions
are not evaluated.

```dotenv
TANKARR_PROWLARR_PREFERRED_TERMS=Digital,Group A
TANKARR_PROWLARR_REQUIRED_TERMS=CBZ
TANKARR_PROWLARR_BLOCKED_TERMS=Raw,Draft
```

This example skips releases without `CBZ` in the title, even when the file
itself is a CBZ. Leave required terms empty if titles omit the format.

## qBittorrent

qBittorrent downloads the torrent releases found through Prowlarr. Tankarr uses
it only when the address, the user name and the password are all set. The
polling, import and after-import settings in this table also apply to SABnzbd.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_QBITTORRENT_URL` | *unset* | Root address of the qBittorrent Web UI as Tankarr reaches it, for example `http://qbittorrent:8080`. Settings → Indexers & torrents. |
| `TANKARR_QBITTORRENT_PUBLIC_URL` | *unset* | Address a browser can open, for example `http://nas.local:8080`, for the qBittorrent link on each torrent in Activity. Unset: no link. Root address only. Restart required. |
| `TANKARR_QBITTORRENT_USERNAME` | *unset* | qBittorrent Web UI user name. Set it together with the password; it cannot contain `:`. Settings → Indexers & torrents. |
| `TANKARR_QBITTORRENT_PASSWORD` | *unset* | qBittorrent Web UI password. Secret; stored in the secrets file. Settings → Indexers & torrents. |
| `TANKARR_QBITTORRENT_CATEGORY` | `tankarr` | qBittorrent category of Tankarr's torrents: letters, digits, `.`, `_` and `-`, at most 50 characters. Tankarr creates it with `TANKARR_QBITTORRENT_SAVE_PATH` as its save path and refuses an existing category with a different save path. Every torrent in this category is treated as Tankarr's own. Settings → Indexers & torrents (advanced). |
| `TANKARR_QBITTORRENT_SAVE_PATH` | `/data/downloads/tankarr` | Folder where qBittorrent saves Tankarr's torrents, as qBittorrent sees it: an absolute path other than `/`. See [Paths seen by the download clients](#paths-seen-by-the-download-clients). Restart required. |
| `TANKARR_TORRENT_DOWNLOAD_DIR` | *unset* | The same folder as Tankarr sees it, for example `/downloads`. Without it, finished torrents cannot be imported. Restart required. |
| `TANKARR_TORRENT_POLL_INTERVAL_SECONDS` | `10` | How often Tankarr checks the downloads it handed to qBittorrent, SABnzbd or archive.org, in seconds: 2 to 300. Restart required. |
| `TANKARR_TORRENT_AUTO_IMPORT` | `true` | Import finished torrent, Usenet and archive.org downloads automatically once the numbering and OCR language checks pass. When `false`, finished downloads wait in Activity for you to import them. Settings → Indexers & torrents. |
| `TANKARR_TORRENT_COMPLETED_ACTION` | `seed` | What happens after import. `seed`: leave the torrent to qBittorrent's own ratio and time rules, and the Usenet download in SABnzbd's history. `remove_after_import`: delete the torrent or Usenet download and its files as soon as the books are in the library. `remove_when_seeded`: delete a torrent with its files once qBittorrent stops it at its seeding limits; Usenet downloads are deleted right after import. Settings → Indexers & torrents. |
| `TANKARR_TORRENT_ORPHAN_GRACE_HOURS` | `24` | A torrent Tankarr added to its category whose download was deleted afterwards is removed with its files once it is older than this, in hours: 1 to 720. Checked about once an hour. Torrents Tankarr did not add are never removed; Activity lists them so they can be adopted into a series. Settings → Indexers & torrents (advanced). |
| `TANKARR_TORRENT_METADATA_TIMEOUT_MINUTES` | `30` | A magnet link whose metadata no peer delivers within this many minutes is removed from qBittorrent and its download fails, so that the next candidate release, for example a Usenet book, gets its turn. The time starts when qBittorrent begins to fetch the metadata and again after a retry. 5 to 1440. Restart required. |

## SABnzbd

SABnzbd downloads the Usenet (NZB) releases found through Prowlarr. Tankarr
uses it when both the address and the API key are set.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_SABNZBD_URL` | *unset* | Address of SABnzbd as Tankarr reaches it, for example `http://sabnzbd:8080`. Settings → Indexers & torrents. |
| `TANKARR_SABNZBD_PUBLIC_URL` | *unset* | Address a browser can open, for example `http://nas.local:8080`, for the SABnzbd link on each Usenet download in Activity. Unset: no link. Root address only. Restart required. |
| `TANKARR_SABNZBD_API_KEY` | *unset* | SABnzbd API key, from SABnzbd → Config → General. Secret; stored in the secrets file. Settings → Indexers & torrents. |
| `TANKARR_SABNZBD_CATEGORY` | `tankarr` | SABnzbd category of Tankarr's downloads. Tankarr creates it when it is missing, with a folder of the same name inside SABnzbd's completed folder. Every download in this category is treated as Tankarr's own. Settings → Indexers & torrents (advanced). |
| `TANKARR_SABNZBD_COMPLETE_PATH` | `/data/downloads/usenet` | SABnzbd's completed-downloads folder as SABnzbd sees it. See [Paths seen by the download clients](#paths-seen-by-the-download-clients). Settings → Indexers & torrents (advanced). |
| `TANKARR_USENET_DOWNLOAD_DIR` | *unset* | The same folder as Tankarr sees it, for example `/usenet`. Without it, finished Usenet downloads cannot be imported. Restart required. |

### Paths seen by the download clients

qBittorrent and SABnzbd usually run in their own containers, where the download
folder has a different path than in Tankarr's container. Tankarr therefore
works with two paths for each client, the same idea as the remote path mappings
of Sonarr and Radarr:

- `TANKARR_QBITTORRENT_SAVE_PATH` is the folder as qBittorrent sees it. Tankarr
  sends it with every torrent, and qBittorrent writes there.
  `TANKARR_TORRENT_DOWNLOAD_DIR` is the same folder as Tankarr sees it.
- `TANKARR_SABNZBD_COMPLETE_PATH` is SABnzbd's completed-downloads folder as
  SABnzbd sees it. `TANKARR_USENET_DOWNLOAD_DIR` is the same folder as Tankarr
  sees it.

When a client reports a finished download, Tankarr replaces the client's path
with its own and imports the files from there. A download reported outside the
client's path is refused. Tankarr only reads these files, so a read-only mount
is enough for importing.

For example, with both clients mounting `/path/to/downloads` at
`/data/downloads`, and SABnzbd's completed folder set to
`/data/downloads/usenet`:

```yaml
services:
  qbittorrent:
    volumes:
      - /path/to/downloads:/data/downloads
  sabnzbd:
    volumes:
      - /path/to/downloads:/data/downloads
  tankarr:
    environment:
      TANKARR_QBITTORRENT_SAVE_PATH: /data/downloads/tankarr
      TANKARR_TORRENT_DOWNLOAD_DIR: /downloads
      TANKARR_SABNZBD_COMPLETE_PATH: /data/downloads/usenet
      TANKARR_USENET_DOWNLOAD_DIR: /usenet
    volumes:
      - /path/to/downloads/tankarr:/downloads:ro
      - /path/to/downloads/usenet:/usenet:ro
```

A torrent that qBittorrent reports at `/data/downloads/tankarr/Series v01-05`
is read from `/downloads/Series v01-05`. A Usenet download that SABnzbd stores
at `/data/downloads/usenet/tankarr/Series.v06` (inside the `tankarr` category
folder) is read from `/usenet/tankarr/Series.v06`.

## Downloads, imports and limits

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_DOWNLOADS_PAUSED` | `false` | Pause the chapter download queue: chapters already downloading finish, and queued jobs wait, also across restarts, until this is `false` again. Downloads handed to qBittorrent or SABnzbd, library imports and external translation processors are not affected. Restart required. |
| `TANKARR_DOWNLOAD_CONCURRENCY` | `12` | Most pages downloaded at the same time for one chapter: 1 to 12. Tankarr lowers the effective value itself when latency, source errors, memory pressure or temperature call for it. Settings → General (advanced). |
| `TANKARR_DOWNLOAD_PIPELINE_MAX` | `0` | Most chapters processed at the same time: 0 to 64. `0` lets Tankarr decide from the live CPU, memory, network and source load; a positive value only sets a ceiling. Settings → General (advanced). |
| `TANKARR_REQUEST_TIMEOUT_SECONDS` | `30` | Timeout of HTTP requests to Suwayomi, Prowlarr, qBittorrent, archive.org and the metadata catalogues, in seconds. Each Prowlarr indexer has this long to answer; one that takes longer is left out and named in the search results. Restart required. |
| `TANKARR_IMPORT_MAX_EXPANDED_BYTES` | `17179869184` (16 GiB) | Largest uncompressed size accepted for one import, in bytes: 1048576 (1 MiB) to 1099511627776 (1 TiB). Larger imports are refused. The Settings page shows this value in MiB. Settings → General (advanced). |
| `TANKARR_IMPORT_MAX_PAGES` | `20000` | Most pages accepted in one import: 1 to 100000. Settings → General (advanced). |
| `TANKARR_IMPORT_SUBPROCESS_MEMORY_MB` | `1024` | Memory limit of the helper process that unpacks an archive during an import, in MiB: 128 to 16384. It is a ceiling, not a concurrency setting. Settings → General (advanced). |
| `TANKARR_IMPORT_DISK_RESERVE_BYTES` | `536870912` (512 MiB) | Free disk space, in bytes, that an import must leave untouched; an import that would use it is refused. 0 to 1099511627776 (1 TiB). The setup checks also flag a data, library, import or download folder with less free space than this. The Settings page shows this value in MiB. Settings → General (advanced). |

## Backups and recycle bin

Nightly maintenance runs between 03:00 and 06:00 local time (set `TZ` for the
container). It writes a backup, also while downloads or imports are active, and
removes recycle bin entries older than the retention period once nothing is
downloading or importing.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_BACKUP_DIRECTORY` | *unset* | Folder for the nightly backups (`tankarr-*.zip`, with the database, the settings and the secrets). Unset: `backups` inside the data directory. Use a folder on another disk so that a backup survives the loss of the data disk, and keep it private. Restart required. |
| `TANKARR_BACKUP_RETENTION_COUNT` | `7` | Number of automatic backups to keep: 1 to 365. Older ones are removed. Settings → Data. |
| `TANKARR_AUTOMATIC_LIBRARY_CLEANUP_ENABLED` | `false` | Settings → Data. After a successful nightly backup, remove empty top-level folders and unlinked, unmonitored local series with no files, jobs or reading activity that have been unchanged for at least seven days. Untracked CBZs must be observed unchanged for at least seven days before entering the recycle bin. Non-empty folders containing other files stay available for manual review. |
| `TANKARR_RECYCLE_BIN_RETENTION_DAYS` | `7` | Days a deleted or replaced file stays in the recycle bin before nightly maintenance removes it for good: 1 to 365. Library files wait in hidden `.tankarr-delete-*` folders inside the library. Settings → Data. |

## Authentication

Tankarr always has a login. A login saved under **Settings → Security** comes
first, then `TANKARR_AUTH_USERNAME` and `TANKARR_AUTH_PASSWORD`. With neither,
the first start creates the user `admin` with a random password, prints it once
to the console (`docker logs`, not the log file) and keeps it in
`generated-login.json` in the data directory (mode 0600) until you save a login on the Settings page or set the two variables.

Failed sign-ins are logged with the client address and slowed down after five
attempts from the same address, up to one attempt per minute. Attempts are
counted per address and never for a name alone, so nobody who knows your name
can lock you out from elsewhere. A sign-in takes back only the failed attempts
of its own account. An application that keeps sending the same outdated password
or key is only slowed down itself.

When several people reach Tankarr through a reverse proxy, let Tankarr see their
own addresses (`FORWARDED_ALLOW_IPS`); otherwise they all count as one.

Other applications (dashboards, scripts, a mobile client) authenticate with the
**API key** instead of the login: they send it in the `X-Api-Key` header, or as
a bearer token (`Authorization: Bearer <key>`, what a Prometheus scrape can
send). The
key is created on the first start in `api-key` in the data directory (mode
0600) and shown under **Settings → Security**, where it can be regenerated; the
old key stops working at once. It grants the same access as the login, and a
wrong key is slowed down like a wrong password.

[Tankarr Reader](reader-app.md), the app for iPhone and iPad, uses the login of
any account and not the API key.

```sh
curl -H "X-Api-Key: $API_KEY" http://localhost:8787/api/system/health
```

The release calendar can be read by a calendar application at
`/api/calendar.ics?key=<key>`. Such applications can send neither a login nor a
header, so this address carries its own key. The feed is off until you create
the address on the **Calendar** page. Its key is kept in `calendar-feed-key` in
the data directory (mode 0600), reads the titles, volume numbers and release
dates of your library and nothing else, not even which volumes you own, and can
be replaced or removed at any time. An address can end up in the logs of a
reverse proxy: treat it as private and prefer an address that only your own
network or VPN can reach. A calendar service on the internet needs a public one.

A tool that announces releases gets its own **release push key** instead. It
opens one request, `POST /api/release/push`, and nothing else: it cannot read
anything or change a setting. There is none until you create it under
**Settings → Security**, where it can also be replaced or deleted. It is stored
in `release-push-key` in the data directory (mode 0600). See
[Release push](integrations.md#release-push).

### App keys

The API key above can do everything. For one application, create an **app key**
instead: administrators under **Settings → Security**, requesters on their
**App keys** page. A key does only what you tick, and never more than your own
account may do at that moment:

| A key for | Opens | Who can create it |
| --- | --- | --- |
| Reading | The library, covers, the built-in reader and your own bookmarks, as a requester sees them; the [OPDS catalogue](integrations.md#reader-apps-opds) | everybody |
| Requests | Catalogue search and your own requests in the [versioned API](integrations.md#versioned-api) | everybody |
| Metrics | `GET /metrics` | administrators |
| Release push | `POST /api/release/push` | administrators |

- The key is shown once, when you create it. Tankarr stores only a digest.
- It is sent like the API key: in the `X-Api-Key` header or as a bearer token,
  never in an address. Only the OPDS catalogue also takes it as a password.
- Deleting it stops it at once. So does blocking or deleting its user; another
  role or content limit applies to the next request. A new password that an
  administrator sets for a user deletes that user's keys. A new password under
  **Settings → Security** changes no keys: check the list there.
- The keys of a user from an identity provider work for 30 days after the last
  sign-in, because a provider does not tell Tankarr when it removes somebody.
  Signing in again is enough to keep them. A sign-in that the provider allows
  but your lists refuse stops them, and the user's sessions, at once.
- An administrator sees and can delete everybody's keys, without the key itself.
- A wrong or deleted key is refused even where
  `TANKARR_AUTH_REQUIRED_FOR_LOCAL=false` needs no login. It does not count as a
  failed sign-in.

### Users and roles

The login above is the first administrator. It cannot be deleted, blocked or
demoted, so an administrator always remains. Add more people on the **Users**
page:

| | Administrator | Requester |
| --- | --- | --- |
| See the library and search the catalogue | yes | yes, without file paths and sources |
| Read, with own bookmarks and reading view | yes | yes |
| Use [Tankarr Reader](reader-app.md) | yes | yes, within the content limit |
| Request titles, see and withdraw own requests | adds them directly | yes |
| Approve or decline requests | yes | no |
| Add, delete, import, queue | yes | no |
| Own [app keys](#app-keys) | yes | for reading and requests |
| Settings, backups, logs, users | yes | no |
| API key, the settings for the login, downloading a backup | only the first administrator | no |

- Two people who sign in with a password cannot have the same user name, also
  not with other capitals, spaces or forms of a letter. If
  `TANKARR_AUTH_USERNAME` gives the first administrator the name of a user,
  Tankarr starts and says so in the log. Both can still sign in with their own
  password; if the passwords are the same too, that login opens only the user's
  account.
- Everybody has their own bookmarks, reading view per series and dismissed
  alerts.
- A new password, another role or a blocked sign-in ends that user's sessions
  at once.
- A **content limit** hides series above a content rating from a requester, and
  series that no catalogue has rated. The ratings come from the catalogues and
  can be wrong: check before you hand an account to a child. For a title that is
  not in the library yet only MangaBaka's rating is known; another catalogue's
  stricter one hides the series once it is there. Comic Vine rates nothing, so a
  user with a limit finds, requests and sees none of its runs. Western comics
  that the manga catalogue rates follow their rating like any other title.
- Where a user may approve requests automatically, set a request limit as well.
  Of an AniList list at most 20 titles at a time are approved automatically; an
  administrator answers the others.
- Requests let in without a login are the first administrator: an address let
  in by `TANKARR_AUTH_REQUIRED_FOR_LOCAL=false`, everybody the `external`
  method lets in, and an installation without a login. Only the
  [OPDS catalogue](integrations.md#reader-apps-opds) asks for a key even then. Leave that setting on
  `true` when requesters use your network: without signing in they would be
  administrators.
- The API key, the login and a backup, which contains the login, would make
  anybody the first administrator. That is why other administrators do not get
  them. They do see the release push key and the calendar address: replace those
  after you demote or delete one.
- A backup holds the users of its day. After restoring an old one, look at the
  **Users** page: a deleted user or an old password may be back. In safe mode you
  can already block or delete a user and set a new password. A restore deletes
  all app keys: create new ones for your applications.
- Deleting a user of an identity provider does not keep them out: if your lists
  still allow them, their next sign-in creates a new account without a content
  limit or request limit. Block the user instead.

### Settings for the login

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_AUTH_REQUIRED_FOR_LOCAL` | `true` | `false` lets requests from private and loopback addresses in without a login, like "Disabled for local addresses" in the other *arr applications. Behind a reverse proxy set `TANKARR_AUTH_TRUSTED_PROXIES`, so the forwarded client address is used; forwarding headers from an address Tankarr does not trust never count as local. Settings → Security. |
| `TANKARR_AUTH_TRUSTED_PROXIES` | *empty* | Comma-separated addresses or networks (`172.18.0.2`, `10.0.0.0/8`) of the reverse proxies whose forwarded client address is believed. Required by the `external` method, which accepts requests from these addresses only. Settings → Security. |
| `TANKARR_AUTH_METHOD` | `forms` | `forms`: a login page with a session cookie that lasts 12 hours, or 30 days with **Remember me**. `basic`: the browser's own credential prompt. `external`: a reverse proxy (Authelia, Authentik, Caddy `forward_auth`) signs users in and Tankarr accepts requests from `TANKARR_AUTH_TRUSTED_PROXIES` only, showing the name from the `Remote-User` header; every such request is the first administrator, and accounts and roles do not apply. API clients can always use HTTP Basic authentication or the API key. Settings → Security. |
| `TANKARR_AUTH_USERNAME` | *unset* | Login user name; it cannot contain `:`. Set it together with the password: setting only one of the two stops Tankarr at startup. Changing it signs out existing browser sessions. Settings → Security. |
| `TANKARR_AUTH_REQUIRED` | `true` | `false` lets an installation without credentials run with no login at all. Only for a development machine that nothing else can reach. Restart required. |
| `TANKARR_AUTH_PASSWORD` | *unset* | Login password, at least 8 characters when set on the Settings page. The managed Suwayomi server uses the same user name and password. Secret; stored in the secrets file. Settings → Security. |
| `TANKARR_OIDC_ENABLED` | `false` | Enable optional OpenID Connect alongside local forms login. Requires `forms`, authentication enabled, HTTPS, and an explicit subject or group allowlist. Restart required. |
| `TANKARR_OIDC_ISSUER_URL` | *empty* | Exact HTTPS issuer published by your identity provider, including any trailing slash. Discovery uses its `.well-known/openid-configuration`. |
| `TANKARR_OIDC_CLIENT_ID` | *empty* | Client ID registered for Tankarr at the identity provider. |
| `TANKARR_OIDC_CLIENT_SECRET` | *empty* | Client secret. Keep it in the deployment environment or secret manager. Never sent to the browser. |
| `TANKARR_OIDC_REDIRECT_URI` | *empty* | Exact public HTTPS callback URL registered at the provider: `https://tankarr.example.com/api/auth/oidc/callback`, including the URL base if configured. |
| `TANKARR_OIDC_SCOPES` | `openid profile email` | Space-separated scopes; `openid` is required. Add `groups` if your provider requires it to include the group claim. |
| `TANKARR_OIDC_ALLOWED_SUBJECTS` | *empty* | Comma-separated exact `sub` claims allowed to sign in. At least one subject or group must be allowed. What they may do: see [Roles](#roles-from-the-identity-provider). |
| `TANKARR_OIDC_ALLOWED_GROUPS` | *empty* | Comma-separated exact entries in the signed `groups` claim allowed to sign in. Either this list or the subject list can grant access. |
| `TANKARR_OIDC_ADMIN_GROUPS` | *empty* | Comma-separated exact entries in the signed `groups` claim whose members are administrators; everybody else who may sign in is a requester. Setting it gives every identity its own account. Membership also allows signing in. Restart required. |
| `TANKARR_OIDC_OWNER_SUBJECTS` | *empty* | Comma-separated exact `sub` claims that sign in as the first administrator, the login with your existing bookmarks. Setting it gives every other identity its own account. It also allows signing in. Restart required. |
| `TANKARR_OIDC_DISABLE_LOCAL_LOGIN` | `false` | `true` hides the username/password form and rejects `POST /api/auth/login`. Requires OpenID Connect to be enabled and valid; otherwise Tankarr refuses to start, so a bad setting cannot lock the browser out. The API key and HTTP Basic authentication keep working for scripts and other applications. `TANKARR_AUTH_REQUIRED_FOR_LOCAL=false` still admits the local network without the identity provider, so leave it `true` when the provider should be the only browser entry. Set this back to `false` and restart to restore the form. The password under **Settings → Security** can still be changed by someone who is already signed in; that change does not create a browser session. Restart required. |

### OpenID Connect

Register Tankarr as a confidential OpenID Connect client in Authentik,
Authelia, Keycloak, or another conforming provider. Use Authorization Code,
PKCE S256, and client-secret authentication. Register the exact redirect URL
above, set the issuer, client credentials and an allowlist, then enable OIDC.
The login page offers **Sign in with OpenID Connect** and keeps the local
username/password form available if the provider is down. Set
`TANKARR_OIDC_DISABLE_LOCAL_LOGIN=true` to leave only the OpenID Connect
button. The form is rejected on the server as well, including a correct
password, a password saved later under **Settings → Security**, and the
login Tankarr generated on its first start. Those passwords still work for
HTTP Basic authentication, and the API key is unchanged. Revert the option
and restart to bring the form back.

Only signed ID tokens with a matching issuer, audience, expiry, nonce and an
allowed subject or group create a Tankarr session.
Provider tokens remain on the server only during login. A flow expires after
ten minutes and a restart requires starting it again. **Log Out** revokes the
Tankarr session; it does not sign out the identity provider. See the
[OIDC design](design-oidc.md) for the trust and session model.

#### Roles from the identity provider

With only the `ALLOWED` lists, every approved identity is the first
administrator, as in earlier versions. Give people their own accounts by
setting one of these:

- `TANKARR_OIDC_ADMIN_GROUPS`: members of these groups are administrators, all
  others are requesters. The groups decide again at every sign-in, so the role
  cannot be changed on the **Users** page.
- `TANKARR_OIDC_OWNER_SUBJECTS`: your own `sub`. You keep the first
  administrator's bookmarks. Without admin groups everybody else starts as a
  requester and you change the role on the **Users** page.

Set `TANKARR_OIDC_OWNER_SUBJECTS` to your own identity in both cases, or you
get a new account without your bookmarks. A role taken away at the provider
counts from the next sign-in; block the user on the **Users** page to end the
session at once.

When you set one of the two for the first time, Tankarr deletes the app keys of
the first administrator: until then everybody from the provider could create
them. Create new ones for your own applications. Everybody could read the API
key as well, so regenerate it under **Settings → Security**.

Taking a `sub` out of `TANKARR_OIDC_OWNER_SUBJECTS` deletes the app keys of the
first administrator at the next start, because a key does not say who created
it. Regenerate the API key then too. Adding a `sub` deletes nothing.

## Reader, Komga and Stump

Tankarr has a built-in reader. It can instead link series and books to an
external reader that reads the same library folder: Komga, Kavita, Stump,
Grimmory, or any web reader through a URL template. Tankarr also keeps Komga
(through the Komga link below), Stump or Grimmory (once its account is set)
scanned and up to date.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_READER_AUTO_INDEX` | `false` | Settings → Reader → Automatic chapter indexing. Process existing and new CBZ volumes locally, one at a time. Use assembly records and embedded chapter bookmarks before local English or Italian OCR. Turning this off stops the queue and keeps saved indexes. When Tankarr rewrites only ComicInfo.xml, it preserves confirmed navigation and single-volume decisions if the original archive digest and page count match. External file changes still need verification. |
| `TANKARR_READER_PAGE_OCR` | `true` | Settings → Reader → Read every page of unresolved volumes. Requires automatic indexing and the `ocr` extra, which the container includes. See [reading every page](#reading-every-page). |
| `TANKARR_READER_INDEX_WORKERS` | `false` | Settings → Reader → External chapter review workers. Allow trusted workers to propose chapters for unresolved volumes. Requires automatic indexing. See [running workers](#running-chapter-review-workers). |
| `TANKARR_READER_CONFIRM_OCR` | `false` | Settings → Reader → Publish confirmed OCR matches. Requires automatic indexing. Applies to [reading every page](#reading-every-page) and to [external workers](#running-chapter-review-workers). |
| `TANKARR_READER_VISION_URL` | empty | Settings → Reader → Local vision model server. Root address of an Ollama server on the local network, for example `http://192.0.2.10:11434`. Requires automatic indexing. Pages of unresolved volumes are sent only to this address. See [local vision model](#local-vision-model). |
| `TANKARR_READER_VISION_MODEL` | `qwen3-vl:4b-instruct` | Settings → Reader → Vision model. Name of a vision model installed on that server. Hosted (`cloud`) variants are rejected. |
| `TANKARR_READER_CONFIRM_VISION` | `false` | Settings → Reader → Publish indexes confirmed by the vision model. See [local vision model](#local-vision-model) for the conditions. |
| `TANKARR_READER_KIND` | `auto` | Reader that series and book links open: `tankarr` (built-in), `komga`, `kavita`, `stump`, `grimmory`, `url` (the series URL template) or `none`. `auto` means Komga when the Komga link is enabled, otherwise the URL template when one is set, otherwise the built-in reader. Settings → Reader. |
| `TANKARR_READER_DISPLAY_MODE` | `auto` | Default mode of the built-in reader: `manga` (pages, right to left unless the series says otherwise), `webtoon` (one continuous vertical strip) or `auto` (chosen per series from its metadata, then from the shape of its pages). A choice made on a series wins. Settings → Reader. |
| `TANKARR_READER_PAGE_MAX_WIDTH` | `0` | Send pages wider than this many pixels to the built-in reader as smaller WebP copies: 320 to 8000, for example `1600`. A two-page spread may be twice as wide. Copies are made when a page is first shown and kept in `cache/reader-pages` in the data folder, up to 512 MB. The books are never changed. `0` always sends the original page. Settings → Reader (advanced). |
| `TANKARR_READER_URL` | *unset* | Address of the external reader as your browser reaches it, starting with `http://` or `https://`, for example `http://nas.local:25600` (Komga), `http://nas.local:5000` (Kavita), `http://nas.local:10801` (Stump) or `http://nas.local:6060` (Grimmory). Settings → Reader (Komga, Kavita, Stump or Grimmory). |
| `TANKARR_READER_INTERNAL_URL` | *unset* | Address Tankarr uses for the reader's API when the browser address does not work from inside Tankarr's container, typically the Docker service name, for example `http://kavita:5000`. Settings → Reader (advanced). |
| `TANKARR_READER_API_KEY` | *unset* | API key of Komga (Account → API keys) or Kavita (Settings → Account). Secret; stored in the secrets file. Settings → Reader (Komga or Kavita). |
| `TANKARR_READER_USERNAME` | *unset* | Stump or Grimmory account Tankarr uses to look up series and books. For Grimmory the account needs the permission to manage libraries, so Tankarr can start rescans. Settings → Reader (Stump or Grimmory). |
| `TANKARR_READER_PASSWORD` | *unset* | Password of that Stump or Grimmory account. Secret; stored in the secrets file. Settings → Reader (Stump or Grimmory). |
| `TANKARR_READER_LIBRARY_PATH` | `/data/comics` | Path of Tankarr's library folder inside the Stump or Grimmory container. Stump series and books are matched by exact folder and file path, never by title. Grimmory books are matched by exact file path, and Tankarr rescans the Grimmory libraries whose folder contains this path. Settings → Reader (advanced, Stump or Grimmory). |
| `TANKARR_READER_SERIES_URL_TEMPLATE` | *unset* | Series link for the `url` reader, starting with `http://` or `https://`, for example `https://reader.example.com/search?q={title}`. Placeholders: `{title}`, `{folder}` and `{id}` are URL-encoded, `{title_raw}` is inserted as it is. Settings → Reader (URL template). |

### Komga link

The Komga link is Tankarr's own connection to a Komga library. Choosing
**Komga** on Settings → Reader with an address and an API key fills in these
values and switches the link on; choosing another reader there switches it off.
Values saved that way take precedence over the variables below.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_KOMGA_LINK_ENABLED` | `false` | Keep a Komga library in step with Tankarr: targeted scans after imports, a periodic full scan, and Tankarr's titles, metadata and covers. Reading progress in Komga is left alone. While the link is on, Tankarr sets the Komga library to hash files, to keep its trash after a scan, and not to scan on its own schedule or at startup. Needs `TANKARR_KOMGA_URL` and the credentials of the chosen method, otherwise Tankarr does not start. Restart required. |
| `TANKARR_KOMGA_URL` | *unset* | Root address of Komga, without a path, used for its API and for browser links, for example `http://nas.local:25600`. Restart required. |
| `TANKARR_KOMGA_INTERNAL_URL` | *unset* | Address Tankarr uses for Komga's API when `TANKARR_KOMGA_URL` does not work from inside its container, for example `http://komga:25600`. Root address only. Restart required. |
| `TANKARR_KOMGA_LIBRARY_ID` | *unset* | ID of the Komga library to manage, at most 100 characters without spaces. May stay unset when Komga has exactly one library. Restart required. |
| `TANKARR_KOMGA_AUTH_METHOD` | `auto` | How Tankarr signs in to Komga: `api_key`, `basic` (user name and password) or `auto` (the API key when one is set, otherwise the user name and password when both are set). Restart required. |
| `TANKARR_KOMGA_API_KEY` | *unset* | Komga API key, sent as the `X-API-Key` header. Secret; stored in the secrets file. Restart required. |
| `TANKARR_KOMGA_USERNAME` | *unset* | Komga user name for the `basic` method. Set it together with the password; it cannot contain `:`. Restart required. |
| `TANKARR_KOMGA_PASSWORD` | *unset* | Komga password for the `basic` method. Secret; stored in the secrets file. Restart required. |
| `TANKARR_KOMGA_REFRESH_INTERVAL_MINUTES` | `360` | Interval of the full library scan that Tankarr starts in Komga, Stump or Grimmory as a safety net for changes made outside Tankarr, in minutes: 15 to 10080. Imports start their own scans right away. Restart required. |
| `TANKARR_KOMGA_RECONCILE_TIMEOUT_SECONDS` | `600` | How long Tankarr waits for a Komga or Stump scan to show the expected books (Grimmory rescans in the background and is not waited for), in seconds: 1 to 3600. Restart required. |

## Metadata

MangaBaka identifies each work and provides its counts, description and
official links. The MangaUpdates, AniList, Kitsu and MyAnimeList records it
links to are read by ID only, as second opinions on the numbers. The catalogue
addresses are listed under [Advanced](#advanced).

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_METADATA_ENABLED` | `true` | Look up series in the metadata catalogues. Settings → Metadata shows it as always on and offers the switch only while it is off; set it to `false` only to stop every catalogue request. Restart required. |
| `TANKARR_METADATA_REFRESH_INTERVAL_HOURS` | `168` | How long the metadata of a finished series is kept before the catalogues are asked again, in hours: 1 to 8760 (168 is one week). A series that can still change is read at least every 24 hours, and every 12 hours within two days of a book's release date. New series are looked up within minutes. Settings → Metadata (advanced). |
| `TANKARR_VIZ_ENABLED` | `true` | Read the public chapter page of a series on viz.com when a catalogue links to it. VIZ is a secondary check: it confirms how many English books are out, gives the chapters of each book, and lists the chapters no book collects yet. `false` stops every request to VIZ; dates and volumes still come from MangaBaka, and a book map VIZ gave earlier stays until another source replaces it. Restart required. |
| `TANKARR_AUTHOR_REFRESH_INTERVAL_HOURS` | `24` | How often each author's list of works is refreshed from MangaBaka, in hours: 1 to 720. Restart required. |
| `TANKARR_COMICINFO_AGE_RATING` | `false` | Write `AgeRating` `Adults Only 18+` into the ComicInfo of a series only when every linked catalogue that rates it marks it as explicit adult content (MangaBaka `pornographic`, AniList adult). Mixed or milder ratings write nothing, because catalogues disagree on them for mainstream works. Off by default: turning it on rewrites the ComicInfo of the affected books when their metadata is next refreshed, and turning it off removes the field the same way. Readers such as Komga can use the field for age restrictions. Restart required. |

## Import lists

Opt-in: nothing is imported while the AniList user name is empty. See
[Import lists](integrations.md#import-lists) for what a sync does.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_IMPORT_LIST_ANILIST_USERNAME` | *empty* | AniList user whose manga list is imported. The list must be public. Empty disables the import list. Settings → Metadata. |
| `TANKARR_IMPORT_LIST_ANILIST_STATUSES` | `CURRENT,PLANNING` | Comma-separated AniList list statuses to import: `CURRENT`, `PLANNING`, `COMPLETED`, `DROPPED`, `PAUSED`, `REPEATING`. Settings → Metadata. |
| `TANKARR_IMPORT_LIST_MONITOR_MODE` | `future` | Monitor mode of the series an import list adds: `future` (new releases only), `all`, `existing`, `on_completion` (nothing until the work is completed) or `none`. `all` and `existing` also search the backlog. Settings → Metadata. |
| `TANKARR_IMPORT_LIST_INTERVAL_HOURS` | `12` | How often the import list, and the AniList list of each user, is read, in hours: 1 to 168. Settings → Metadata (advanced). |
| `TANKARR_DISCOVERY_ENABLED` | `false` | Lists of trending, popular, upcoming and similar titles, and suggestions from what a user reads, read from MangaBaka and AniList when somebody opens them. While it is off neither is asked. Settings → Metadata. |
| `TANKARR_DISCOVERY_MAX_RATING` | `suggestive` | The strongest content rating discovery shows, in MangaBaka's words: `safe`, `suggestive`, `erotica` or `pornographic`. The server applies it. A title without a rating is shown only with `pornographic`. Settings → Metadata. |

## Reading progress to AniList

Off until both values are set. Each user then connects their own AniList
account on the **Bookmarks** page; see
[Reading progress to AniList](integrations.md#reading-progress-to-anilist).

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_ANILIST_CLIENT_ID` | *empty* | Client ID of an AniList application with the redirect URL `https://anilist.co/api/v2/oauth/pin`. Empty turns the feature off for everybody. Settings → Metadata. |
| `TANKARR_ANILIST_CLIENT_SECRET` | *empty* | Client secret of the same application. Settings → Metadata. |

## Notifications

Tankarr sends its events to every channel that is configured, unless the
channel leaves an event out: an ntfy
topic, a generic webhook, a Discord channel, a Telegram chat and an Apprise
server, which reaches most other services. Imports and decisions use normal
priority, failures high priority. A failed notification never fails the import
or the job that triggered it. It is tried again for about two hours, also after
a restart. Failures are logged by type and HTTP status only, never with the
URL, which may hold a token.

A user can be told about their own requests: approved, declined, or ready to
read. An administrator has to allow it first (`TANKARR_PERSONAL_NOTIFICATIONS`);
then each user sets their own channel under **My requests**. That is an ntfy topic
on the server the administrator chose, or a Discord webhook. Tankarr never
requests any other address for a user. A message holds the title, the answer and
the reason, and passes through that service.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_NTFY_ON_CHAPTER_IMPORTED` | `true` | Notify when a chapter or book has been written to the library. Applies to every channel. Settings → Notifications. |
| `TANKARR_NTFY_ON_DOWNLOAD_FAILED` | `true` | Notify, with high priority, when a download job fails. Applies to every channel. Settings → Notifications. |
| `TANKARR_NTFY_ON_DECISION_NEEDED` | `true` | Notify once for each new match review and for each Wanted item that every source has given up on ("Not obtainable"). Applies to every channel. Settings → Notifications. |
| `TANKARR_NTFY_ON_SERIES_COMPLETED` | `true` | Notify when the catalogue marks a series monitored as **When completed** as completed and Tankarr adds it to Wanted. Applies to every channel. Settings → Notifications. |
| `TANKARR_NTFY_ON_VOLUME_RELEASED` | `true` | Notify once when a volume of a monitored series goes on sale in its language and becomes Wanted. The date comes from the publisher; nothing is sent for the books that were already out when a series is first looked up. Applies to every channel. Settings → Notifications. |
| `TANKARR_NTFY_ON_REQUEST_CREATED` | `false` | Notify when a user requests a title, and when a request that is approved automatically needs an administrator after all. At most 30 an hour for each user. Applies to every channel. Settings → Notifications, once there is a requester. |
| `TANKARR_NTFY_SKIP_EVENTS` | *empty* | Comma-separated events that ntfy leaves out: `chapter_imported`, `download_failed`, `decision_needed`, `series_completed`, `volume_released`, `request_created`. Settings → Notifications (advanced). |
| `TANKARR_WEBHOOK_SKIP_EVENTS` | *empty* | The same for the webhook. |
| `TANKARR_DISCORD_SKIP_EVENTS` | *empty* | The same for Discord. |
| `TANKARR_TELEGRAM_SKIP_EVENTS` | *empty* | The same for Telegram. |
| `TANKARR_APPRISE_SKIP_EVENTS` | *empty* | The same for Apprise. |
| `TANKARR_PERSONAL_NOTIFICATIONS` | `false` | Let every user set an ntfy topic or a Discord webhook of their own for news about their requests. While it is off nothing is sent and stored addresses are not used. Settings → Notifications, once there is a requester. |
| `TANKARR_PERSONAL_NTFY_URL` | `https://ntfy.sh` | The ntfy server for the topics of users. Users are shown this address and cannot choose another, but they choose the topic: on your own server set access rules, or they can write to topics of others. Settings → Notifications. |
| `TANKARR_NTFY_URL` | *unset* | Root address of the ntfy server, for example `https://ntfy.sh` or `http://nas.local:8081`. On iOS it must match the default server of the ntfy app exactly. Settings → Notifications. |
| `TANKARR_NTFY_TOPIC` | `tankarr` | Topic to publish to; subscribe to the same topic in the ntfy app. Settings → Notifications. |
| `TANKARR_WEBHOOK_URL` | *unset* | Address that receives one JSON document per event (`event`, `title`, `message`, `priority`, `tags`, `at`, `data`, `application`, `version`) by POST, for Home Assistant, n8n or a script of your own. Settings → Notifications. |
| `TANKARR_WEBHOOK_TOKEN` | *unset* | Sent as `Authorization: Bearer <token>` with every webhook request. Secret; stored in the secrets file. Settings → Notifications. |
| `TANKARR_DISCORD_WEBHOOK_URL` | *unset* | Webhook URL of a Discord channel (Channel settings → Integrations → Webhooks). Events arrive as embeds, red for failures. Secret; stored in the secrets file. Settings → Notifications. |
| `TANKARR_TELEGRAM_BOT_TOKEN` | *unset* | Token of a Telegram bot created with @BotFather; set together with the chat ID. Secret; stored in the secrets file. Settings → Notifications. |
| `TANKARR_TELEGRAM_CHAT_ID` | *unset* | Chat, group or channel the bot posts to (a number, negative for groups). Settings → Notifications. |
| `TANKARR_APPRISE_URL` | *unset* | Root address of an [Apprise API](https://github.com/caronc/apprise-api) server, for example `http://apprise:8000`. Set together with a configuration key or notification URLs. Settings → Notifications. |
| `TANKARR_APPRISE_KEY` | *unset* | Key of a configuration stored on the Apprise server; Tankarr posts to `/notify/<key>`. Settings → Notifications. |
| `TANKARR_APPRISE_URLS` | *unset* | Comma-separated Apprise notification URLs (`mailto://…`, `pover://…`, …) sent with each request when no configuration key is set. Secret; stored in the secrets file. Settings → Notifications. |

## Translation

Optional machine translation of missing chapters or books from another
language. Enable it once here for all monitored series; see
[Translation](translation.md) for how it works.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_TRANSLATION_ENABLED` | `false` | Allow translation fallback globally for every monitored series with missing books or chapters, including newly added series. There is no per-series switch. While it is on, a release in the series language is still preferred; if none is usable, a source in any other language may be mapped and translated into the series language. While it is off, sources that do not offer the series language are refused. It only runs when the AI provider URL, model and API key are set. Settings → Translation. |
| `TANKARR_TRANSLATION_BACKEND` | `auto` | Select `auto` for basic local OCR or the configured HTTP processor, `mit` for the bundled MIT worker, or `hook` for an executable. Settings → Translation. |
| `TANKARR_TRANSLATION_HOOK_CONCURRENCY` | `2` | Maximum concurrent hook attempts (1–16). Set to the capacity of external workers. Hooks must enforce their own worker limits; this setting does not increase local MIT or HTTP processor concurrency. Settings → Translation. |
| `TANKARR_TRANSLATION_HOOK` | *unset* | Executable filename for hook mode. Settings → Translation. |
| `TANKARR_TRANSLATION_HOOK_DIRECTORY` | *unset* | Administrator-controlled directory containing hook executables. Compose uses `/hooks` by default. Restart required. |
| `TANKARR_TRANSLATION_MIT_WORKER` | bundled worker | Absolute path to the MIT worker when installed separately from the Tankarr checkout or image. Restart required. |
| `TANKARR_TRANSLATION_VISION_URL` | *unset* | OpenAI-compatible multimodal API base URL for MIT and compatible workers. Settings → Translation. |
| `TANKARR_TRANSLATION_VISION_MODEL` | *empty* | Independent model for OCR and balloon lettering guidance. Settings → Translation. |
| `TANKARR_TRANSLATION_VISION_API_KEY` | *unset* | Optional vision API credential. Secret. Settings → Translation. |
| `TANKARR_MIT_ENGINE_ROOT` | `<data dir>/mit/engine` | Path to the pinned MIT checkout on the worker. |
| `TANKARR_MIT_ENGINE_REVISION` | *unset* | Full upstream Git commit. If the checkout path is missing, the first MIT job fetches this commit. |
| `TANKARR_MIT_ENGINE_PYTHON` | *unset* | Interpreter in an existing MIT environment. Skips provisioning. |
| `TANKARR_MIT_VENV` | `<data dir>/mit/venv` | Persistent virtual environment initialized by the first MIT job. |
| `TANKARR_MIT_SETUP_PYTHON` | application Python | Interpreter used to build the MIT environment. Compose uses the image's system Python 3.11. |
| `TANKARR_MIT_CONFIG` | *unset* | Engine configuration JSON file on the worker. |
| `TANKARR_MIT_GPU` | `false` | Use a GPU in the MIT worker. Requires a compatible GPU environment. |
| `TANKARR_TRANSLATION_SOURCE_LANGUAGES` | `auto` | Deprecated compatibility setting. Source languages are selected automatically from every language supported by the processing backend. This global value does not restrict acquisition. |
| `TANKARR_TRANSLATION_AI_URL` | *unset* | Base URL of an AI provider with an OpenAI-compatible chat API, including its API path when the provider needs one. HTTP or HTTPS, without credentials, query or fragment. Settings → Translation. |
| `TANKARR_TRANSLATION_AI_MODEL` | *empty* | Model identifier at that provider. Settings → Translation. |
| `TANKARR_TRANSLATION_AI_API_KEY` | *unset* | API key of the AI provider. An external processor, when configured, receives it too. Secret; stored in the secrets file. Settings → Translation. |
| `TANKARR_TRANSLATION_PROCESSOR_URL` | *unset* | Address of an external translation processor for OCR and lettering. When set, it replaces the local processing on the Tankarr host. Settings → Translation (advanced). |
| `TANKARR_TRANSLATION_PROCESSOR_TOKEN` | *unset* | Bearer token Tankarr sends to the external processor, if the processor requires one. It is not the AI provider key. Secret; stored in the secrets file. Settings → Translation (advanced). |

The optional MIT vision helper allows up to ten minutes of network read inactivity
for a full-page vision request, accommodating CPU inference. Connecting to the
vision provider still times out after ten seconds. Job cancellation stops the
worker process even while a vision request is pending.

For flat-color balloons, vision guidance groups compatible background fragments
before placing the translated text. This keeps multiple OCR columns in the same
balloon and handles vivid and pastel fills. Complete oval outlines take priority
over fragments that extend into nearby artwork. Panel-sized vision boxes are
checked against OCR geometry, and omitted text receives separate guidance. Lines
wrap inside the detected contour, including narrow and irregular balloons. The
tighter complete contour is preferred when a wider color mask reaches artwork.
Other regions retain the MIT
renderer; output should still be checked on representative pages of each style.

Hook jobs that report a busy or unavailable worker yield priority to other jobs
for up to one minute. Concurrent hooks are bounded by
`TANKARR_TRANSLATION_HOOK_CONCURRENCY` (default two). Tankarr keeps retrying when
no alternative work is available; a retry uses the same job attempt. Released
slots are refilled while longer books continue processing. Newly queued work
and unavailable-worker retries are reconsidered at least every 15 seconds while
hooks are active, without starting the same job twice.

## Advanced

Internal settings and service addresses that rarely need changing.

| Variable | Default | Description |
| --- | --- | --- |
| `TANKARR_PROVIDER_PRIORITY` | `suwayomi` | Order of the direct chapter-download providers. `suwayomi` is currently the only one; an unknown name stops Tankarr at startup. It is also the backlog order when `TANKARR_SOURCE_PRIORITY_BACKFILL` is empty. Restart required. |
| `TANKARR_LEGACY_LIBRARY_ROOTS` | *empty* | Comma-separated absolute paths where an earlier setup of this installation kept its library, for example a host path used before moving to Docker. Files recorded under them are looked up at the same relative path inside the current library directory; `/library` is always treated this way. Restart required. |
| `TANKARR_SETUP_COMPLETED_AT` | *unset* | When the first-run setup checklist was completed: an ISO 8601 timestamp with a time zone, stored in UTC. The checklist writes it; while it is unset and a required check fails, the web interface opens the checklist. |
| `TANKARR_UPDATE_CHECK_ENABLED` | `true` | Ask GitHub once a day whether a newer Tankarr release exists and show it on the System page, under About and in Needs attention. Nothing is downloaded or installed, and the request carries only the running version in its user agent. `false` disables it, for hosts without internet access. Restart required. |
| `TANKARR_RESTORED_SAFE_MODE` | `false` | Safe mode of a restored backup. Restoring writes `restored-settings.json` into the new data directory with this set to `true`, and with the monitor, the Wanted search, automatic import and duplicate cleanup saved as off; that file fills in whatever the environment does not set. In safe mode no background automation runs and the web interface and API refuse changes, so the restored installation can be checked first. Restart with `false` to leave it. Restart required. |
| `TANKARR_MANGABAKA_API_URL` | `https://api.mangabaka.org/v1` | Base URL of the MangaBaka API, the catalogue that identifies works. Restart required. |
| `TANKARR_MANGAUPDATES_API_URL` | `https://api.mangaupdates.com/v1` | Base URL of the MangaUpdates API. Restart required. |
| `TANKARR_ANILIST_API_URL` | `https://graphql.anilist.co` | AniList GraphQL endpoint. Restart required. |
| `TANKARR_MYANIMELIST_API_URL` | `https://api.myanimelist.net/v2` | Currently unused: MyAnimeList data is read through the public Jikan API, whose address is fixed. |
| `TANKARR_COMICVINE_API_KEY` | (empty) | [Comic Vine API key](https://comicvine.gamespot.com/api/). Lists comic runs in **Add New**, with covers and descriptions. Requesters without a content limit find and request them too. Comic Vine allows 200 requests an hour for each kind; each requester has 20 new searches an hour, and all of them together 40; a search that Comic Vine does not answer is not counted. The metadata refresh stops asking after 120 requests of a kind in an hour, so that people can still search, and waits 15 minutes when Comic Vine itself says there were too many; the comics that are left follow in later passes. Restart required. |
| `TANKARR_METRON_API_URL` | `https://metron.cloud/api` | Base URL of the optional Metron Western comic catalogue API. Restart required. |
| `TANKARR_METRON_USERNAME` | *unset* | Optional Metron account username for Western and European comic metadata lookups. Inactive while unset. Restart required. |
| `TANKARR_METRON_PASSWORD` | *unset* | Optional Metron account password paired with `TANKARR_METRON_USERNAME`. Inactive while unset. Restart required. |

## Chapter navigation inside volumes

New assemblies record the first page of each chapter. For existing volumes,
place an optional `reader-index.json` in the data directory. Each key is the
lowercase SHA-256 of a managed archive. Each value contains its `release_id`,
the image count in `pages` and an ordered `sections` array, for example
`[["12", 3], ["13", 27], ["13.5", 48]]`. Offsets start at zero in the
reader's image order and may differ from printed folios. Update the file by
atomic replacement. Refresh the series or reopen the book to see the changes.

The reader ignores mismatched counts, invalid offsets and changed archive
digests. The index affects navigation only. It never marks chapters as owned,
changes Wanted or writes a bookmark.

### Chapter review

Settings → Reader → Chapter index shows progress and books awaiting review.
Open a book and choose Edit index. Enter one chapter and its one-based reader
page per line, separated by a space. Verify the page in the book before saving.
Volume ranges use the first and last numbered chapters when available. Named
sections such as a prologue or an afterword remain available in the index.
The reader accepts OCR results automatically only when sequential entries from
a contents page agree with the corresponding chapter headings. Unconfirmed
proposals stay out of navigation until reviewed.

One-shots, prose books and other volumes without chapters can be marked with
**No chapters** in Edit index. They then count as indexed, and lists show
“No chapters” beside the volume number. The series and
metadata audits list the remaining books under `missing_chapter_index` and skip
the marked ones. To leave a book out of every indexing pass for another reason,
send `{"revision": "…", "sections": [], "excluded": true}` to
`PUT /api/reader/books/{release_id}/index`. Both marks follow the file when only
its ComicInfo metadata changes.

Local results are stored in `reader-scans.json` in the
data directory. The container includes Tesseract. Without it, non-container
installations still use embedded metadata and manual review. Once the file is
larger than 8 MB, entries of files that have been out of the library for six
hours are removed from it; manual corrections stay.

To exclude an individually verified alternate chapter from the reading
sequence, add an `alternates` array to the owning volume in `reader-index.json`.
Each object identifies an exact `release_id` and full `sha256` for the
alternate. Both copies must be owned in the same series and language.
Changing either file invalidates the association. The alternate remains
accessible directly. This does not alter acquisition or bookmarks.

### Reading every page

When the contents page does not settle a volume, Tankarr reads the printed text of
all its pages with [RapidOCR](https://github.com/RapidAI/RapidOCR) and weighs three
independent hints for every chapter: the heading on the page, the closing note of
the previous chapter and the page number in the printed contents. Neighbouring
volumes and the known chapter lists narrow down the expected numbers.

The result is a suggestion to confirm in Chapter index. Turn on **Publish confirmed
OCR matches** to publish it directly when the hints agree on every opening; partial
results always stay suggestions. Each file revision is read once. The same text
also tells [which language the volume is in](how-it-works.md#manual-imports-report-the-language-they-never-wait-for-it).
Pages stay on the machine and the models are part of the package.

The reading runs on one processor core at the lowest priority, one volume at a
time, and uses up to 750 MB of memory while it works. If a container runs out of
memory the reader stops, not the server. A Raspberry Pi 5 needs
roughly 25 minutes for 200 pages, a recent desktop about 5. To use faster
machines instead, run a worker with `--page-text`: Tankarr waits while one is
active and starts again 15 minutes after the last request.

The container includes the reader. For other installations use
`pip install 'tankarr[ocr]'`.

### Running chapter review workers

Enable **Automatic chapter indexing** and **External chapter review workers**
under Settings → Reader. Both default to off. This second pass covers unresolved
CBZ volumes across all library categories, including novels stored as images.
Individual chapter files, native ebooks and volumes with an approved index stay
out of the queue. The primary scanner continues to work without a worker.

Run one process on each trusted machine with the same Tankarr package installed.
Use HTTPS and store the Tankarr API key in a private file readable only by the
worker account. This is the full API key. Never put it in a notebook or share it
with an inference service. The worker needs no library mount.

```sh
python -m tankarr.index_worker --server https://nas.local --key-file /run/secrets/reader-key
```

By default the worker reads every page with Tesseract. Install its Italian and
English language data. For local vision inference instead, install a vision
model such as a multimodal Qwen variant in Ollama on that machine. Append
`--ollama-model MODEL` using the exact installed model name. Use a local model
and disable cloud features on the inference host for private libraries.
The worker sends a resized grayscale page to the local Ollama chat endpoint
on port 11434. It uses [image input](https://docs.ollama.com/capabilities/vision)
and a [structured response](https://docs.ollama.com/capabilities/structured-outputs).
No account with an AI assistant is required.

To read whole volumes for the server, add `--page-text`. The worker returns the
printed text and the server works out the index as described in
[reading every page](#reading-every-page). `--processes` sets how many pages are
read at once, each on one core and up to 750 MB of memory:

```sh
python -m tankarr.index_worker --server https://nas.local --key-file /run/secrets/reader-key --page-text --processes 4
```

Add `--drain` to start the worker from a scheduler: it exits when no volume is
waiting. Start it more often than every 15 minutes, otherwise the server goes back
to reading by itself between two runs.

For a persistent OCR process use [the worker Compose example](https://github.com/Renzodef/tankarr/blob/main/contrib/reader-worker/compose.yaml).
For a single job add `--once` to the Python command. Each process takes one
volume at a time. Up to eight volumes can be leased concurrently on a server.
The server offers the newest additions first. Reservations expire after ten
minutes without renewal. A server restart releases reservations. Failed jobs
back off for 15 minutes. A worker that cannot reach the server retries after
90 seconds. Stopping either switch rejects new jobs and results. An ongoing
page request or inference can finish before the next heartbeat.

Open **Chapter index** in Reader settings to see OCR and AI results. Review
the suggested positions against the pages in the Reader before saving. An
empty or ambiguous result leaves the previous suggestion intact. If OCR found
no proposals, a vision worker may try that volume once. Completed
proposals persist per file revision, even across restarts. A changed file or
a manual decision invalidates a late result. Workers cannot mark a book as a single story or change reading progress.

**Publish confirmed OCR matches** is optional and off by default. Besides
[whole volumes read page by page](#reading-every-page), it applies to new scans
where the server located every heading except one interior
chapter, found no competing number at that position, and measured a constant
page offset across a consecutive contents list. A trusted Tesseract worker
must then scan the whole volume and report exactly the same chapter numbers
and reader pages. The server publishes the index only on full agreement.
Existing reviews without this evidence, conflicts, gaps at either end and
all vision proposals from workers stay in review. This never edits pages or
archives.

### Local vision model

Tankarr can read unresolved volumes itself with a vision model served by
[Ollama](https://ollama.com) on another machine of the local network. No worker
process is needed. The model needs about 4 GB of memory on that machine, so a
small server such as a Raspberry Pi should only host Tankarr.

1. Start Ollama on the machine with the model and allow connections from the
   Tankarr host (`OLLAMA_HOST=0.0.0.0`). Ollama has no authentication: keep the
   port inside the local network.
2. Enable **Automatic chapter indexing** and enter the address under
   **Local vision model server** in Settings → Reader.
3. Tankarr lists suggested models and marks the tested one. **Download** asks
   the Ollama server to fetch it. The other models are alternatives for larger
   or smaller machines and have not been measured.

Automatic indexing still tries assembly records, bookmarks and OCR first. The
vision model then reads the volumes left in review, newest first, one page at a
time. Expect a few seconds per page. If the server goes away, Tankarr waits and
resumes from the page it had reached. Each volume is read once per model.

Results appear in **Chapter index** as suggestions. With **Publish indexes
confirmed by the vision model** on, Tankarr publishes a result by itself only
when all of these hold:

- every chapter has one opening and the numbers are consecutive. A chapter
  recognised by its title alone stays a suggestion
- no other heading in the volume remains unexplained
- chapter lengths are plausible
- the chapter list from the catalogue or the printed contents matches in full,
  or the index of the previous volume continues the same numbering. Numbering
  that starts from chapter 1 can also be confirmed by the next volume. A first
  volume can simply start from chapter 1
- neither a neighbouring volume nor another chapter list shows a chapter missing
  before the first one or after the last one

Everything else stays in review. Pages and archives are never edited.
