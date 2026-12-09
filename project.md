# Deck

## Purpose
Predownload news articles and, eventually, forum threads from RSS/Atom feeds,
configurable CSS selectors or site-specific scrapers. Store discoverable items
and eventually extracted content in MongoDB Atlas for a separate reader.

## Current implementation
- Python 3.13 backend; source adapters for RSS, rugby listings and auction catalogues.
- Source definitions in `metadata/sources` (JSON, URL arrays, optional boolean
  `time_enabled`). This checked-in file is authoritative for now.
- Atlas database `deck`, one collection per source, unique index on `id`.
  Atomic upserts update metadata and set `inserted` and fallback publication
  time only when inserting. Existing duplicate IDs cause index creation to fail
  rather than silently deleting records.
- `./pull` polls all sources or named sources and returns nonzero if any fail.
  `./show` lists definitions without connecting to the database.
- `./find_latest_record "BBC"` queries the newest inserted record.
- `./export_all` exports collections as BSON Extended JSON, preserving types.
  It overwrites corresponding local exports; use deliberately.
- Historic JSON exports are preserved in git; they have not been imported.
  Old exports contain stringified dates and arrays and require explicit
  normalization before migration.
- Legacy CGI and HTML are not supported on Python 3.13 and will be replaced.

## Setup
Install the dependencies in requirements.txt (system packages are fine).
Store the Atlas connection URI as a single plain-text line in `~/.mongodb/deck`,
using a database user with readWrite access to deck (project deck / Cluster0).
Restrict the file permissions with `chmod 600 ~/.mongodb/deck`.
The home directory is that of the account running Deck.
Do not commit credentials. No local database fallback is used.
The database and its collections materialize on the first successful write
or index creation. No database migration runs automatically.

```sh
./show
./pull BBC
./pull
```

For tests, install requirements-test.txt and run:
```sh
python3 -m unittest discover -s tests -v
```
Tests use an in-memory MongoDB substitute and do not contact Atlas.

## Future work
Separate discovery from background article retrieval. Add generic CSS
selectors, normalized article extraction, stored content and images, a
persistent retry/status mechanism, and forum thread/post synchronization.
A shared article collection and reader API can be introduced when designing
the replacement frontend. No frontend changes are planned in this stage.
