# Deck

Predownload news articles and eventually forum threads from RSS/Atom feeds,
CSS selectors or site-specific scrapers. Store articles in MongoDB Atlas for
a separate reader. Python 3.13; legacy frontend/CGI is out of scope.

## Backend

- **Indexer:** discovers article URLs and metadata. RSS and
  LiveAuctioneers adapters remain configured in `metadata/sources`.
- **Downloader:** claims due articles, retrieves raw HTML and extracts readable
  content. Indexing never resets already downloaded content or insertion time.
- Atlas database `deck` uses two collections:

| Collection | Fields |
| --- | --- |
| articles | Unique normalized `url`, `sources` array, title, summary, time, inserted, last_seen, source_metadata, download, raw_html, cooked, markdown, parse |
| sites | Unique `_id` (hostname or configured group), next_allowed, lease_until, token |

Normalization resolves relative URLs, lowercases host/scheme, strips fragments,
default ports and common tracking query parameters, preserves meaningful query
parameters and does not conflate HTTP with HTTPS or distinct paths.
Publication time falls back to insertion time. Provider-specific metadata is
nested; the latest discovery supplies the shared title/summary/metadata.

Download status: pending, downloading, retry, succeeded, failed. Atomic claims
increment attempts and issue a five-minute lease/token; expired claims can be
recovered, and stale workers cannot finish new claims. Maximum five attempts,
exponential backoff starting at five minutes, HTTP Retry-After honored for both
article and site. Non-HTML, oversized content, permanent HTTP errors and known
torrent/media links fail without fetching media files.

Site policy is configured in `metadata/sites.json` (or `--site-config`):
default three-second delay after each request, exact hostnames can share a named
group and custom delay; BBC hosts are grouped. All downloader processes share
site leases in Atlas, including across redirects. Maintain identical group
configuration across workers. Each invocation works sequentially, scans past
busy sites, and defers longer cooldowns to another invocation. No global
cross-process concurrency cap is imposed.

Downloaded HTML (up to 4 MiB before preprocessing) is cleaned and gzip-compressed as BSON binary, with final URL and MIME type.
Parsing is independent: pending, succeeded, failed, or skipped for known media.
Successful downloads are saved before parsing; interrupted pending parsing is
recovered on the next downloader run. Trafilatura extracts article HTML into the top-level `cooked` field, preserving
formatting, links, images and tables where possible. Failed extraction omits
`cooked`. The stored `raw_html` BSON binary is unchanged by normal reparsing. Both raw and cooked
HTML are untrusted; the dashboard sanitizes extracted HTML before rendering.

## Setup and commands

Install requirements.txt (system packages are fine). Store the Atlas URI as a
single plain-text line in `~/.mongodb/deck` (chmod 600), with readWrite access
to deck. No local fallback or committed credentials.

```sh
./show
./index BBC
./download --source BBC --limit 100
./run --source BBC
./run --dry-run
./index
./download
```

Commands are executable one-shot jobs, intended for cron. Writes are default;
`--dry-run` makes no database mutations, including index creation and lease
recovery. Index preview fetches feeds, download preview does not fetch pages.
Run preview shows newly discovered URLs and separately previews the existing
queue; it does not simulate insertion. Positional names and repeatable
`--source` flags are supported; no selection means all sources. `./pull` is
a compatibility alias for index. `./find_latest_record BBC` queries unified
articles. `./export_all` writes current articles/sites to ignored exports/
without overwriting historical data/metadata exports.

Legacy article collections can be explicitly dropped by the operator; there
is no automatic destructive migration. Indexing recreates the new schema.
Historical exports remain in git, not imported.

## Testing

Install requirements-test.txt:
```sh
python3 -m unittest discover -s tests -v
```
Tests use an in-memory MongoDB substitute and mocked HTTP.

## Future work

Rework LiveAuctioneers discovery beyond the historical single catalog.
Generic CSS indexers, richer article parsing, images and forum thread/post
synchronization, reader enhancements.

## Article cleanup

BBC tracking parameters at_medium, at_campaign and ocid are stripped only on BBC hosts. BBC Sounds, audio and programme URLs are excluded from indexing and downloading. Parsing prefers prose blocks and removes common interactive controls. Terminal downloads omit next_attempt. Site request_count counts attempted HTTP requests (including redirects and failures), and last_request records the start; historical counts are not reconstructed.

RSS feed failures report the endpoint and HTTP status or parse exception; remaining feeds are processed and successful entries saved, with a nonzero command exit on partial failure.

Bloomberg discovery uses the business news RSS feed at https://www.bloomberg.com/feeds/business/news.rss.

## Downloader adapters

`pipeline.py` defines Downloader, BBCDownloader and BloombergDownloader. Hostname dispatch selects an adapter for indexing acceptance, each HTTP redirect hop and parsing (using the final URL). Base fetch uses requests and returns raw bytes, redirect URL and MIME type. Base parsing uses Trafilatura with BeautifulSoup preprocessing. BBC and Bloomberg override URL acceptance; Bloomberg audio/video pages are skipped without network requests. Queue state, leases, retry and throttling remain shared. Existing terminal records are not rewritten.

BloombergDownloader overrides fetch to use standard curl from PATH. Curl configuration files are disabled, redirects are handled by the shared queue, and HTTP status, MIME, Retry-After, deadline and size checks are retained. Other hosts use requests. Install curl using the system package manager.

Existing successfully parsed records are unchanged until explicitly requeued for parsing; no automatic bulk migration is performed. New parses replace legacy parse.text/parse.html with cooked HTML.

The top-level `markdown` field is generated from the Trafilatura-extracted `cooked` HTML using markdownify, avoiding a second extraction pass. Both derived fields are omitted on failure; their combined UTF-8 size is limited to 4 MiB. Existing records are not automatically reprocessed.

## Reader prototype

Run `./deck_dashboard` (default http://127.0.0.1:8788/) or
`./deck_dashboard --bind 0.0.0.0 --port 8788` on a trusted private LAN.
There is no authentication or TLS; do not expose the service publicly.
It follows PVR's native ThreadingHTTPServer model and uses the existing
`deck.get_database()` connection. No additional dependencies, npm or build step.

The compact dark full-viewport reader has independently scrolling source tree,
article list and article panes, with pointer and keyboard adjustable dividers.
Folders are stored in the Atlas catalog described below. All sources and individual folders can
be selected. Article lists page in batches of 500, newest publication first
(with insertion time and ID as tie-breakers). The reader displays sanitized
cooked HTML, safely supports historical parse.html, or shows the RSS summary
and an unavailable notice. Raw HTML is never returned. Remote HTTP(S) images
load directly in the browser without a referrer; publishers can still see
the browser IP. All state is transient; no read/unread, saved state or writes.

## Reprocessing downloaded articles

`./reparse Slashdot`, `./reparse BBC`, or `./reparse --all` regenerate
cooked HTML and Markdown from stored raw_html without network downloads.
Use `--dry-run` to list candidates or `--limit N` to bound processing.
Only successfully downloaded BSON HTML is eligible. Previous derived fields
are replaced atomically; failures clear stale derived fields and record the
parse error. Download state and raw HTML remain unchanged for ordinary articles. Concurrent changes
to the parse or download state cause the update to be skipped and reported.

Article list queries explicitly project small metadata before sorting and pagination, avoiding Atlas's 32 MiB blocking-sort memory limit when raw and cooked HTML accumulate. Database errors log the MongoDB error code without exposing credentials or raw documents.

The dashboard converts Trafilatura's `graphic` elements into ordinary sanitized `img` tags at render time, including existing cooked articles. Relative image URLs resolve against the final article URL; only HTTP(S) URLs are allowed. Images load directly in the browser, with no image download or storage by Deck. Failed browser image loads display a compact placeholder with a link to the image (or preserve its existing link), distinguishing external loading failures from images absent from extracted HTML.

Article extraction uses Trafilatura's global precision mode to reduce boilerplate. A conservative publisher-independent postprocessing rule removes recognized trailing recommendation headings followed exclusively by lists, images or link-only blocks, without removing later substantive sections. Both cooked HTML and Markdown use the cleaned result. Existing articles can be refreshed with `./reparse --all`.

Reparse sorts projected article IDs/metadata before loading each raw HTML document individually to avoid Atlas blocking-sort memory limits. Preview never fetches raw HTML.

BBC `/news/videos/` pages are excluded during discovery and downloading. Existing downloaded media pages are marked parse.skipped on reparse, retaining raw HTML and download metadata. Parse failures store the exception type and bounded message in parse.error and emit diagnostics to stderr; reparse reports skipped separately from failures.

Generic recommendation cleanup recognizes heading prefixes (including More from and Read more about), requiring trailing link/image evidence rather than plain factual lists. Explicit promotional/newsletter banner alt text identifies terminal promotional images, optionally followed by an explicit newsletter signup paragraph; ordinary images and mid-article material are retained.

The generic trailing recommendation headings also include “You may also be interested in:”.

BBC iPlayer URLs (`/iplayer` and `/iplayer/…`) are excluded by the BBC downloader adapter, including discovery, fetching and reparsing of existing records.

## Runtime RSS subscriptions

The dashboard + button accepts a feed URL and optional source name, saves it in Atlas collection subscriptions, then indexes and downloads up to 100 articles in a background thread. Subsequent index/run/download/reparse commands recognize saved sources; scheduled runs handle remaining or retryable work. Static metadata/sources remains unchanged. Index dry-run now reads Atlas to discover dynamic subscriptions. Import errors leave the subscription saved for subsequent scheduled attempts. The dashboard is unauthenticated and now permits subscription writes and server-side retrieval of user-supplied feeds; use only on a trusted LAN, never expose it publicly. Same-origin JSON POSTs are required.

New RSS sources appear in the sidebar immediately after saving, with counts refreshed after indexing and downloading. The import status remains visible while the sidebar refreshes; subsequent refreshes preserve the selected source.

The dashboard lists and counts only successfully downloaded articles (including downloaded articles whose extraction failed); queued and failed downloads remain in Atlas for normal processing. All sources remove elements with the visually-hidden CSS class before Trafilatura, avoiding stray accessibility labels such as BBC's Published marker while retaining visible timestamps for extraction. Existing articles can be reparsed from stored HTML.

The dashboard tab uses a transparent SVG favicon depicting three red mixer sliders, served as a local static asset.

Default pane widths are one-sixth for sources, one-third for the article list and one-half for the reader, excluding divider widths. Minimum widths and manual divider resizing are retained.

Article extraction prefers an unambiguous semantic article inside a single main element when it contains substantial paragraph text; multiple peer articles require a unique H1 in the selected article. If extraction fails, generic sites fall back to the full cleaned document. The Register uses a unique main article .bodytext fallback instead of extracting the surrounding recommendations; failure to extract either candidate is reported as a parse failure.

Up/Down arrow keys navigate the current article list from any pane, keeping the selection visible and loading the next page at the end if available. Down at the end of a feed selects the first article of the next nonempty feed in sidebar order, opening collapsed folders and skipping hidden feeds. Folder-wide lists advance past their own feeds to avoid revisiting the same articles; All articles and the final feed do not wrap. Editable controls and modified key combinations retain their normal behavior.

Download and run --limit is a per-source attempt budget (default 100); unfiltered runs include all queued sources, including dynamic RSS feeds. Shared articles are fetched once and consume one attempt against each selected source they belong to. Preview applies the same per-source limits without writes.

Slashdot's story text uses a paragraph-like div with inline links and formatting. The common extraction pipeline wraps inline-only div.p contents in a semantic paragraph, retaining the outer div and original whitespace, to preserve link-boundary spacing and avoid duplicate quoted text. Existing paragraphs and block-level or unknown descendants are left alone. Slashdot's downloader isolates a unique story container before using the common pipeline; other layouts retain generic extraction.

Atlas deck.subscriptions is the sole active subscription registry: numeric _id identifies a feed, name is its current user-visible/CLI name, folder_id references deck.folders, format selects the source class, urls is an array and time_enabled preserves date handling. The original metadata/sources and rss_sources are retained only as historical migration inputs, never consulted by current indexing. Right-click a feed to move it to an existing or new section or delete the subscription; downloaded articles remain in All articles. Scheduled downloads only process currently subscribed sources.

The sidebar hamburger menu imports OPML 1/2 RSS/Atom outlines into Atlas, skipping normalized duplicate URLs, assigning unique names and retaining folder paths as flat sections. Imported feeds are indexed/downloaded by the next scheduled run, rather than starting an unbounded background job. Export downloads deck.opml with all current RSS URLs grouped by section; non-RSS custom sources are excluded. XML declarations for DTDs/entities are rejected and request sizes are bounded.

Read state is per user/source (currently fixed user mbligh), stored in read_state with read_through and inclusive merged read_ranges. Stable per-source sequences are allocated in batches when downloaded articles first become visible, with durable counters; existing articles are backfilled lazily, and late downloads receive new sequences. Shared articles are read if any membership is read; individual read/unread updates all memberships. Sidebar counts are unread counts. Explicit article selection marks read after successful display; automatic first-item preview does not. Reader toggle and hamburger Mark section as read are available. Read history is retained without automatic age expiration. Single dashboard process serializes updates; no authentication yet.

View Read checkbox in the sidebar menu defaults off: unread-only article API pagination excludes read rows and sidebar hides zero-unread feeds/folders when the list is loaded; enabling restores all. Reading an item (including bulk mark-read) updates its read state and unread counts immediately, but every loaded row remains visible until switching feeds/folders, refreshing, or explicitly changing View Read. Pagination counts only unread rows when View Read is off; keyboard traversal can revisit newly read rows and skips feeds with zero unread articles when advancing to another feed. Feed/folder context menus mark all read for their members; deleting a folder removes its subscriptions, preserving downloaded articles and rejecting deletion during active imports.

Feed/folder context menus rename a single catalog document. Numeric source IDs
are immutable, monotonically allocated from catalog_counters; numeric folder
IDs are allocated independently. A case-folded name_key enforces unique active
names. A source move sets folder_id; empty folders can remain until deleted.
The sidebar loads the small source/folder map in memory (no per-article joins).
Articles.sources contains numeric IDs; read_seq uses their string forms as BSON
field keys. read_state.source and its composite _id use numeric IDs, and
read_counters._id is numeric. Deleted subscriptions retain a historical name in
retired_sources so their articles still have labels. New subscriptions never
reuse IDs. CLI selection resolves the current source name once, and the API
and UI use immutable IDs throughout. Site-specific extraction is hostname
based; the Digg RSS rule is stored separately from its name.

Upgrade from the name-keyed model: stop the dashboard, disable cron and wait
for all Deck commands to exit; take a full database backup, including subscriptions, articles, read_state and read_counters (the old export_all only includes articles/sites). Run ./migrate_catalog
for a non-writing preview, then ./migrate_catalog --apply. The migration
stores a durable checkpoint before touching existing references, preserves
article IDs, read sequence numbers and ranges, and uses the previous display
name if present as the sole new name. Historical orphaned references are
allocated retired source IDs. Each article conversion is atomic and marked
source_schema=2; interruption can be recovered by rerunning --apply while
writers are still stopped. The application refuses to start against an
unmigrated or partially migrated catalog. Restart only the updated dashboard
and cron after success; older versions must not write to the new schema.
No redownload/reparse is required. Fresh databases also require migration
initialization. This migration is offline, not a cross-collection transaction.


The + control accepts a direct RSS/Atom URL, website URL or publication name. Direct feeds are identified first; website discovery checks HTML autodiscovery and feed links, then common feed paths. When local discovery fails, Feedsearch's public API and Feedly's feed directory are fallback services; keyword searches use Feedly. Candidates are fetched and parsed before presentation, deduplicated by final URL, and selected explicitly before the existing subscription/import job. No new Python dependencies; requests are size-, timeout- and candidate-bounded. An unverified explicit URL can still be added after confirmation.



Article preprocessing resolves HTML URL attributes (including image srcset candidates) against the final downloaded article URL or the document’s HTTP(S) base URL, preserving query strings and fragments. Unambiguous two-row single-image caption layout tables become semantic figures before extraction; data tables are left intact. The same pipeline runs during download and reparse.

Legacy article markup that separates prose with consecutive BR elements is normalized into paragraphs in inline-only flow containers, including old FONT wrappers. Single line breaks, image-only runs, inline links and formatting are retained; existing paragraphs and structured/block content are left untouched.

Normalize lazy-loaded image placeholders using data-src/data-lazy-src/data-original, retaining real src attributes. For a unique semantic primary article, move a single leading figure into its explicitly marked article body when not already present. Require Trafilatura 2.4 or later for corrected nested inline link extraction.

### YouTube video entries

Recognized YouTube watch, shorts, live, embed and youtu.be video URLs use feed
metadata rather than fetching the player page, regardless of which source
contains the URL. Indexing generates cooked HTML and Markdown from the feed
summary and a remote thumbnail URL, marks the entry available and removes any
legacy raw HTML. The downloader handles already queued videos without network
requests or site leases. Reparse can also convert legacy video records in place.
Original links, source memberships and read state are preserved; thumbnails are
not downloaded and no video is embedded.


### Raw HTML storage compaction

New downloads strip executable scripts, inline style blocks and embedded
`data:image/` URLs in HTML attributes, preserving JSON script data (including
JSON-LD and application/json), external/lazy-loading image references,
markup and noscript fallbacks. The cleaned UTF-8 HTML is gzip-compressed into
BSON binary `raw_html` with `raw_html_encoding: gzip-clean-html-v2`. Readers
decompress with a bounded output size; v1 gzip and legacy uncompressed records
remain readable. The stored source is not an exact HTTP-response archive.

Run `./reparse --all --compact-only` to migrate legacy and v1 records without
network downloads or article extraction. This is resumable and skips v2 records;
use `--dry-run` or `--limit N` to preview or batch it.
Ordinary article metadata, cooked HTML, Markdown and read state are untouched.
Deploy the updated parser to all workers before starting compaction.

URL-only YouTube RSS descriptions are valid; suppress BeautifulSoup's locator
warning only during parsing of these descriptions. Other warnings remain enabled.


Within an unambiguous main article, captionless single-image figures with
nested layout wrappers are normalized to a paragraph containing the original
image (and its link if present). This keeps otherwise discarded article photos
in their original order without importing surrounding banners or galleries.
Captioned figures and multi-image figures are unaffected.

The Guardian puts its lead photograph in an explicitly marked media block
outside the prose selected by Trafilatura. The Guardian adapter identifies
that figure within the primary article; a reusable post-extraction helper
restores a unique single photograph and its unambiguous caption/credit when
missing. Existing images, ambiguous figures and unrelated page media are not
duplicated or imported.

Wired wraps its photos in responsive picture and asset-embed containers.
Its adapter uses the common lead-figure recovery helper for the explicitly
marked header image and normalizes unambiguous single-image inline asset
figures within the article body to image and caption paragraphs before
extraction. This preserves inline placement and credits without importing
video players, multi-image galleries or surrounding recommendations.

Wired indexing rejects URL paths ending in `-coupon(s)`, `-promo-code(s)`,
`-coupon-code(s)` or `-discount-code(s)`, ignoring the trailing slash, query
parameters and case. Other Wired articles and other websites are unaffected.

Numbered XKCD comic pages use a dedicated parser instead of prose extraction.
It retains the single image inside the unique comic container and renders the
image's hover text as a caption in cooked HTML and Markdown. Image URLs are
resolved against the downloaded page; surrounding navigation and footer text
are excluded. Comics without an unambiguous static image (such as interactive
comics) report a parse failure rather than returning unrelated page text.
