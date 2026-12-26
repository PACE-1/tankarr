# Code map

A few files hold a large part of Tankarr's code. These pages explain what each
region does, the main flows, the locks and tables involved, the rules that must
hold, and where new features fit. Read the matching page before you change one
of these files.

| Page | Covers |
| --- | --- |
| [app.py](app.md) | Startup, shutdown, background tasks, every route |
| [service.py](service.md) | Library changes, downloads, deletion journal, organizer |
| [Users and access](access.md) | Who a request is from, roles, limited keys, the content limit |
| [Requests](requests.md) | Requests, approval, the shared way to add a work |
| [database.py](database.md) | Every table, migrations, caches, release selection |
| [metadata/service.py](metadata-service.md) | Catalogue matching, refresh, artwork, book maps |
| [Numbering](numbering.md) | How a series' unit, book map and Wanted set are decided |
| [Frontend](frontend.md) | Series and Settings pages, API client, types, styles |
| [Translation scripts](translation.md) | `translate_archive.py` and `vision_balloon.py` |

## How a new chapter reaches the reader

1. The metadata refresh learns which volumes and chapters exist.
2. The monitor refreshes the sources of each due series.
3. The database picks one release per missing chapter or volume.
4. The service queues a job; the worker downloads, checks and packages it.
5. The service installs the file under its lock and records its hash.
6. The reader server is told to scan.

## Keeping this current

Line numbers match commit `fec3f23` (v0.23.0-rc.2) and will drift. Function
names last longer, so search for the name first. When a pull request moves or
changes a described flow, update the page in the same pull request.
