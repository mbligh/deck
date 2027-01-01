# Deck

## Purpose and current status

Deck is a self-hosted, prefetching news/feed reader. It indexes feeds, downloads
article HTML in the background, extracts readable articles, and presents them
in a compact three-pane browser UI. MongoDB Atlas is the authoritative store.
The project is designed for ordinary Debian/Python installations: no Docker,
npm, frontend build system or separate application framework is required.

**Status as of 2026-12-12:** the numeric source/folder catalog migration has
completed on the user's Atlas database. The operator reported 172 source
identities (including any historical/retired identities), 13 folders and
3,798 converted article documents, with final status `migrated`. These are
migration-time counts, not a live inventory. The expected schema version is 2.
The old name-keyed schema must no longer be written by older Deck versions.

## Architecture and code map

```text
RSS/Atom / custom source
      |
      v
./index -> deck.py Source adapters -> pipeline.index_entries
      |                                     |
      |                         MongoDB Atlas: articles (queued)
      |                                     |
      +--- ./run --------> ./download -> hostname adapter -> HTTP
                                            |
                               cleaned gzip HTML -> Atlas raw_html
                                            |
                               Readability (default) / Trafilatura -> cooked HTML
                                            +-> markdownify -> Markdown
                                            |
                       ./reparse ------------+
                                            |
./deck_dashboard -> dashboard/server.py -> Atlas metadata + cooked HTML
                 -> browser (plain HTML/CSS/JS)
```

| Component | Responsibility |
| --- | --- |
| `deck.py` | Atlas connection, Source and Entry classes, RSS/Atom and legacy custom indexers, subscription loading, import/export helpers |
| `catalog.py` | Stable numeric source/folder IDs, name validation, catalog indexes, resumable schema migration |
| `pipeline.py` | URL normalization, unified article upserts, downloader dispatch, queue/site leases, retry policy, HTML cleanup/compression/extraction |
| `structured_content.py` | Opt-in Schema.org JSON-LD recipe selection and semantic HTML rendering |
| `commands.py`, `index`, `download`, `run`, `pull` | One-shot CLI orchestration (`pull` aliases index) |
| `reparse`, `migrate_catalog` | Offline maintenance of stored articles/schema |
| `deck_dashboard`, `dashboard/server.py` | Native Python ThreadingHTTPServer, JSON API, HTML sanitization, subscription mutations |
| `dashboard/read_state.py` | Shared compact per-user/per-source read and archive sequence ranges |
| `dashboard/discovery.py` | Feed URL autodiscovery and external feed-directory search |
| `dashboard/static/` | Shared browser UI with three-pane desktop and full-screen mobile layouts |
| `android/` | Shared mobile UI, public dashboard client and internal direct Atlas reader, system Back, browser links and printing |
| `metadata/sites.json` | Site throttling and exact-host parser overrides; identical configuration required across workers |
| `article_parsers.py`, `readability_extract.js` | Configurable extractor selection; offline Node/JSDOM invocation of pinned Mozilla Readability |
| `metadata/sources`, historical data/metadata exports | Legacy migration/reference material, **not** the active source registry |
| `tests/` | Python unittest/mongomock tests and dependency-free Node JavaScript tests |

## Database and identity model

Use Atlas database `deck`. `deck.get_database()` reads a MongoDB URI from
`~/.mongodb/deck` and returns a timezone-aware PyMongo database handle.
No local database fallback exists.

| Collection | Purpose / important fields |
| --- | --- |
| `folders` | Numeric immutable `_id`, mutable `name`, derived case-folded `name_key` |
| `subscriptions` | Numeric immutable `_id`, `name`, `name_key`, numeric `folder_id`, `format`, `urls` array, `time_enabled`, optional `rss_filter` |
| `articles` | BSON ObjectId, unique normalized `url`, numeric `sources` array, title, summary, time, inserted, first_downloaded, last_seen, source_metadata, download/parse state, raw_html, raw_html_encoding, cooked, markdown, read_seq; optional thumbnail |
| `bookmarks` | One document per bookmarked article and user, composite `_id: {user, article}`, indexed user and BSON article ObjectId; independent of read state |
| `read_state` | Composite `_id` object {user, source}, plus user, numeric source ID, read_through, read_ranges |
| `archive_state` | Separate per-user/source compact archive ranges using the same read_seq and range representation as read_state; absent means unarchived |
| `read_counters` | Numeric source `_id`, `next` (highest allocated read sequence) |
| `catalog_counters` | Separate atomic integer allocators for `sources` and `folders`; IDs are never reused |
| `retired_sources` | Numeric ID and historical name of unsubscribed/orphaned sources, for old article labels |
| `sites` | Site/group ID, next_allowed, lease_until, token, last_request, request_count |
| `schema` | `_id: "numeric_catalog"`, `version: 2` when ready; version 1 contains an interrupted migration's checkpoint |

Example current records (abridged):

```json
{"_id": 3, "name": "Technology", "name_key": "technology"}
{"_id": 17, "name": "Slashdot", "name_key": "slashdot", "folder_id": 3, "format": "RSS", "urls": ["https://slashdot.org/rss"]}
{"sources": [17], "read_seq": {"17": 482}}
{"_id": {"user": "mbligh", "source": 17}, "user": "mbligh", "source": 17, "read_through": 480, "read_ranges": [[482, 482]]}
```

The small catalog is loaded into memory for each command or relevant request;
there are no per-article database joins. The CLI resolves the current exact
human-readable source name to its numeric ID. API filters, selections and
background jobs use numeric IDs. BSON field names must be strings, so read_seq
keys are string representations of integer source IDs.

Rename changes one catalog record and its derived name_key; article membership,
read history, and active job identity stay unchanged. Move changes a
subscription's folder_id. Empty folders can exist independently. Active
source and folder names are unique case-insensitively in their respective
collections. Subscription URLs have a unique index; normalized duplicates
are also checked during dashboard imports. Deleting a source/folder removes
subscriptions, not downloaded articles or read state; retired IDs retain
historical names. Newly added subscriptions get new IDs even if a retired
name is reused. Folders are flat, not recursively nested.

Other indexes: unique articles.url; partial replacement queue index on redownload.status, redownload.next_attempt, inserted; article queue index on download.status,
download.next_attempt and inserted; source/inserted index; sites.next_allowed.
Large HTML fields must be projected out *before* blocking sorts to avoid
Atlas memory-limit errors.

## Indexing

Atlas subscriptions (not JSON configuration files) define the active sources.
`SourceRSS` uses feedparser for RSS/Atom, re-reading feeds on each invocation.
F1Technical (bare and www hostnames) RSS uses native curl with its default user
agent, bounded redirects, timeout and 8 MiB size limit; feedparser receives the
returned bytes and effective URL for relative links. HTTP errors remain visible
in source health. Other RSS feeds retain feedparser’s built-in HTTP transport.
A subscription may have multiple URLs; partial feed failures log the endpoint
and error but do not discard successful entries from other URLs. The command
exits nonzero for failures. Custom LiveAuctioneers and historical Rugby adapters
remain in the code; the former currently assumes a specific auction catalog,
and neither should be confused with a general CSS-selector indexer.

All sources use the same normalized URL-keyed article collection. URL
normalization resolves relative URLs, lowercases scheme and hostname, strips
fragments, default ports and common trackers (including utm_*; BBC also drops
at_medium, at_campaign and ocid), while preserving meaningful query strings,
paths and HTTP/HTTPS distinctions. The URL is the deduplication key, not the
RSS entry's GUID. An article may belong to several sources. Upserts preserve
insertion time and existing download state, accumulate memberships, update
title/summary/publication time when supplied, and store provider-specific
metadata under source_metadata. Missing publication time falls back to insertion
time. Debug INDEX output prints the normalized URL.

Site-specific acceptance rules are applied before insertion and again during
download/redirect/reparse where applicable. A Digg-specific RSS filter for
sponsored/affiliate kickers is keyed by rss_filter, not the mutable name.
Generic RSS exclusions in metadata/sites.json (rss_filters) match exact
article hostnames and case-insensitive whole tags or media keywords before
queue insertion, including dry-run indexing. feedparser merges RSS category,
DC subject and Atom category into tags (and may include media keywords there);
retain tags and comma-separated media keywords in source_metadata for
accepted entries. Missing metadata does not reject a story. Rejected entries
log FILTER with the matching term, do not modify existing records and do not
enter the download queue. Only WIRED is configured initially: exclude Gear
Buying Guides, Deals and Reviews, commercial subjects and shopping/buying/gift
guide/product review keywords, but retain Gear News and Events, How To and
other reporting unless explicitly tagged commercial.

## Download queue and extraction

Download runs print a flushed START line for each claimed article (including
attempt number), then SUCCEEDED (bytes fetched and parse status), FAILED or
RETRY (error and next retry time), or CHANGED if the claim was lost. Metadata-only
articles and excluded media are identified explicitly. Replacement outcomes
identify retained previous content on failure. The final results summary counts
outcomes for this invocation and eligible work deferred within the source limits;
it is not a lifetime count. Dry runs remain non-mutating.

### Queue

- Article download states: pending, downloading, retry, succeeded, failed.
  Claims atomically increment attempts and acquire a five-minute lease/token.
  Expired claims can be recovered; stale workers cannot finish a newer claim.
- HTML limit: 4 MiB before preprocessing. HTTP requests have bounded timeouts,
  a 90-second article deadline and a redirect-hop limit. Non-HTML, oversized
  responses, permanent HTTP errors and known torrent/mega media fail rather
  than saving media.
- Maximum five attempts; retry backoff starts at five minutes and doubles.
  Retry-After can extend article retry and site cooldown. Terminal states
  omit next_attempt.
- SitePolicy provides a shared Atlas lease per hostname or configured group
  (BBC hosts share a group). Default cooldown is three seconds; redirect
  hops acquire the relevant site lease. Request counts include attempted HTTP
  hops and failures. Each process works sequentially, skips busy sites and
  defers long cooldowns. There is no global cross-process concurrency cap.
- Default download limit is 100 **per selected source per invocation**. Shared
  articles are fetched once and count against each applicable source's budget.
  Unqualified index/run/download use all active subscriptions; inactive-only
  articles are not normally downloaded by scheduled jobs.
- `./download --source LWN --redownload` queues all stored articles belonging
  to the selected source(s), not just recent RSS entries. Explicit source
  selection is required; `--dry-run` previews without writes. The default
  attempt limit is unlimited for this invocation, or use `--limit N` to
  process a batch. Existing active download leases are not reset. Subsequent
  ordinary download runs drain remaining replacement work and retry backoffs.
  Successfully downloaded records retain their existing download/parse status,
  raw/cooked/markdown, ID, memberships, read state and bookmarks while a
  separate `redownload` state tracks the replacement's queue, lease and errors.
  Fresh raw and parsed content replace the old copy atomically only after both
  fetch and extraction succeed. Failed replacements remain visible; queue
  errors are logged and stored separately. YouTube retains its special
  metadata-only policy. Shared articles are refreshed once for all memberships.

### Raw and derived storage

Ordinary fetch uses requests; Bloomberg, F1Technical (bare and www hostnames),
and HTTPS subdomains of ft.com and economist.com use the
standard `curl` executable from PATH (not cf-curl). FT, The Economist and F1Technical use curl's default
user agent; Bloomberg retains Deck's custom user agent. Both disable curl's
user configuration and preserve queue-managed redirects, MIME and size limits. Hostname-based downloader dispatch is
independent of subscription name and also applies to redirect hops and final
URL parsing. Fetch returns bytes or a redirect, with MIME/status validation.

The successful download is saved before extraction. Parse states are pending,
succeeded, failed or skipped; the next downloader invocation can recover
pending parses. Mozilla Readability by default (or Trafilatura 2.4+ as fallback/override) produces HTML
`cooked`, and markdownify converts that HTML into `markdown`. Their combined
UTF-8 size is limited to 4 MiB. Failures record a bounded parse.error, omit
derived content and clear stale derived fields; download status/raw HTML are
retained for ordinary articles. Reparse performs guarded atomic updates and
reports changed/skipped/failed records rather than overwriting concurrent work.

New HTML is pre-cleaned and gzip-compressed into BSON binary raw_html with
raw_html_encoding = gzip-clean-html-v2. Executable scripts, style blocks and
embedded data:image URLs in known attributes/srcsets are stripped. JSON script
data (application/json and +json including JSON-LD), external and lazy-loading
image references, markup and noscript fallbacks remain in stored HTML.
Compressed output is not an exact HTTP-response archive. Legacy uncompressed
and v1 gzip records remain readable; decompression of gzip is bounded to 16 MiB.
Deck does not cache remote images. URLs embedded as data images are deliberately
discarded rather than stored as blobs.

### Generic article extraction

Prefer robust generic fixes over new site-specific rules. BeautifulSoup
preprocesses HTML using the lxml HTML parser to recover implicitly closed
paragraphs (including nested legacy paragraphs in stored raw HTML), then
the selected general extractor runs. Mozilla Readability is the global default,
using the pinned 0.6.0 upstream JS source and the system JSDOM DOM library in
a bounded subprocess without script execution or remote resource fetching.
The legacy Trafilatura engine uses favor_precision, formatting, links, images
and tables enabled; comments disabled. Exact-host `parser_overrides` and
`default_parser` in metadata/sites.json configure the engine. A failed or empty
Readability extraction falls back to Trafilatura; dependency/process failures
are reported. Existing specialized structured/media parsers take precedence.
A unique main landmark consisting exclusively of titled disclosure tables is
rendered directly as headings and semantic tables (including every safe link
and cell), before either heuristic parser. Mixed or ambiguous documents fall
back to normal extraction. This preserves LWN security roundups without
site-specific URL or title rules.
Both engines use shared HTML postprocessing and Markdownify. Existing stored
articles are unchanged until explicitly reparsed.

- Remove navigation, footer, aside, interactive and aria-hidden/visually-hidden
  elements, scripts, styles, noscript and iframe before extraction.
  Remove explicitly marked Google ad containers with a direct adunit child
  before either extractor runs; retain ordinary prose mentioning advertising.
  Remove copy-embed list controls identified by an explicit embed button and
  a read-only iframe markup field; keep adjacent download links and real code
  examples in the article body. Simplify marked audio-module widgets with
  equivalent tool links into a title and links before extraction, so removing
  the embed dialog does not cause Readability to drop the podcast download or
  transcript.
- Resolve relative URLs and srcset candidates against the final HTTP URL or
  valid document base; restore lazy images using data-src/data-lazy-src/
  data-original without replacing real src values. When src is missing or
  embedded, promote a usable srcset/data-srcset candidate (largest width or
  density within a single descriptor family), or a single unconditional picture
  source. Leave ambiguous media/format alternatives and real src untouched.
- Convert only simple image-caption layout tables to semantic figures.
  Preserve real data tables.
- Before either heuristic parser, flatten transparent block-only layout
  wrappers (unmarked div/center and recognized generic row/grid/column classes)
  within an identified article or unambiguous article/main landmark. Keep
  headings, paragraphs, figures, captions, links and tables in source order.
  This prevents isolated column wrappers from competing as separate articles.
  Preserve classes with unknown meaning, IDs, roles, styled/hidden wrappers,
  mixed text, nested stories and non-layout components as extractor evidence.
  Unwrap explicitly presentational single-cell tables only when they contain
  semantic blocks and no ambiguous structure or attributes; retain data tables.
  This pass does not change the Readability scoring algorithm, discard body
  content, add host rules or introduce an extraction bypass.
- Normalize inline-only div.p and consecutive BR paragraph boundaries,
  including legacy FONT wrappers, retaining inline links, punctuation,
  whitespace and existing structured content.
- Wrap runs of bare text and inline markup in semantic paragraphs when mixed
  with block siblings, such as an unwrapped introduction after a byline.
  Keep existing block boundaries, inline whitespace and punctuation; do not
  join separate paragraphs or wrap link/image-only groups, preformatted code
  or table contents. Applies across publishers and during offline reparse.
- Prefer an unambiguous primary semantic article inside main with sufficient
  prose; disambiguate peer articles with a unique H1. Generic fallback is the
  cleaned full page. Normalize clear single lead images and simple captionless
  figures (including direct and linked Ghost CMS image cards) into image
  paragraphs in the primary article, without changing multi-image, captioned
  or mixed-content figures. Recover missing unique direct-child lead images
  before substantive prose: captioned single-image figures or standalone images
  with descriptive alt text. Also recover a unique single-photo
  `ContentHeaderLeadAsset` in the primary article header (shared Condé Nast
  markup, including Epicurious recipes), not recommendation images or galleries.
  Preserve captions and avoid duplicate responsive
  variants. A unique headline and unambiguous lead image can qualify a short
  or image-only article without substantial prose.
- Before removing iframes, turn explicitly versioned public Datawrapper chart
  embeds into linked static PNGs at their original article position. Only the
  exact Datawrapper CDN and chart URL pattern qualify; other frames remain
  excluded. Static chart images also do not suppress primary-photo recovery.
- For successful prose-only extractions, recover the primary article image when
  the unique H1 and current URL identify a single Schema.org Article, NewsArticle
  or BlogPosting and all declared image variants agree with the unique Open
  Graph image (ignoring only recognized resize/format parameters). This also
  handles JavaScript-only photo placeholders in stored HTML, without downloading
  again, guessing from social metadata alone or replacing existing photos.
- Restore missing semantic section headings (H2–H6) within the selected
  primary article when the immediately following substantive paragraph matches
  exactly and uniquely in both source and extracted HTML. Preserve the original
  heading level, avoid duplicate or ambiguous headings, and do not recover
  recommendation, navigation or media headings. Never guess a heading position.
- Structured content extraction is opt-in by hostname. The initial generic
  renderer supports Schema.org Recipe JSON-LD (including graph/mainEntity,
  grouped instructions and flat ingredient lists). Construct safe semantic HTML
  from text/HTTP(S) image fields and derive Markdown using the normal size limit.
  Recover ingredient group headings from the semantic article only if the
  complete ingredient sequence matches the structured list in order. Do not
  select recommendation entities or replace non-opted-in publishers’ parser.
  Fall back to normal extraction for missing, malformed, unsupported, ambiguous,
  incomplete or explicitly non-free recipes.
- Recognize explicitly marked Substack newsletter bodies (including custom
  domains), normalize single-photo cards and multi-photo galleries into
  ordered image paragraphs, and restore captions after extraction. Preserve
  the CDN image URL rather than an original HEIC embedded in JSON.
- Conservatively strip recognized trailing recommendation sections (Related
  topics, More from, More on, Read more about, You may also be interested in,
  etc.) only with evidence of link/list/image boilerplate, preserving
  substantive sections. Explicit newsletter/promotional banner evidence
  permits removal of terminal banners. Do not truncate ordinary prose
  merely because it contains similar words.

### Site adapters in pipeline.py

| Site | Special handling |
| --- | --- |
| BBC | Exclude iPlayer, Sounds, audio, programmes and /news/videos/ pages; normalize BBC tracking params; normalize primary-article single-photo figure cards (Culture inner marks and News outer wrappers), discard explicit no-script placeholders, flatten typed News text/image layout blocks so Readability retains sequential photo galleries, remove clearly identified terminal recommendation/promotion groups, and restore captions/credits beside retained photos after extraction |
| Bloomberg | Business news RSS feed; reject /news/audio/ and /news/videos/; standard curl fetch |
| FT / Economist | HTTPS URLs on subdomains of ft.com and economist.com use standard curl with its default user agent |
| F1Technical | Bare and www hostnames use the same standard curl transport and default user agent |
| Tom’s Hardware | Keep recognized direct news/review article body blocks marked `kiosq-b` even when the template sets `aria-hidden` (including headings, tables and figures); flatten explicitly indexed single-figure gallery slides into sequential figures, normalize decorative pros/cons markers to native lists, and remove identified review widgets while continuing to filter hidden controls and labels |
| Slashdot | Isolate a unique article div.p story body and use shared normalization; fall back for unusual layouts |
| The Register | Skip `sponsored-` and `partner-content-` article slugs with or without a trailing numeric ID before queueing. Prefer primary article, use unique main article .bodytext fallback; avoid extracting the homepage/recommendations |
| Guardian | Recover missing unique lead figure from explicitly marked article media, preserving caption/credit |
| Wired | Recover lead image and normalize inline asset figures; reject paths ending in -coupon(s), -promo-code(s), -coupon-code(s), -discount-code(s), ignoring case/query/trailing slash; exclude explicit commercial RSS categories, subjects and keywords before queueing (not all Gear articles) |
| Ars Technica | Join explicitly marked post-content sections across ad/column wrappers before extraction; restore the unique intro-image lead and credit from the header (including lightboxes), exclude hidden responsive duplicates, normalize inline lightbox figures and explicitly labelled multi-photo gallery blocks with identical responsive caption duplicates, and exclude author/recommendation cards |
| Smithsonian | Normalize single-photo figures in the uniquely marked article body (even when it lies outside main); restore captions and credits after extraction, excluding responsive banner duplicates |
| Epicurious | Opt in to the generic Schema.org JSON-LD Recipe renderer when a unique complete primary recipe is present; preserve structured ingredients, preparation groups/steps, introduction, yield, time and an image; use existing extraction if unsupported, ambiguous, incomplete or explicitly restricted |
| NPR | Normalize single-image bucket wrappers within the story body, preserving lead and inline photographs, alt text and captions/credits in article order; exclude recommendations; retain Brightspot WebP URLs even when the original filename is TIFF |
| National Geographic | Photo of the Day detail pages select the unique carousel photograph matching the page image metadata; preserve its title, alt text, caption and credit without neighboring slides |
| XKCD | Numbered comics retain the unique static comic image and hover-text caption; ambiguous/interactive comics fail extraction instead of returning footer text |
| YouTube | Recognized watch, shorts, live, embed and youtu.be video URLs use RSS description text and an i.ytimg.com thumbnail reference, not player HTML. Mark available during indexing; convert queued/legacy records without network fetch, remove raw HTML and preserve membership/read state |

## Frontend and API

### Dashboard service

On slagg, stop any foreground dashboard first. From /home/mbligh/deck
run `sudo sh ./install-service` to install, enable at boot and start or
restart the dashboard as mbligh. Use `sudo service deck start`,
`sudo service deck stop`, `sudo service deck restart` and
`sudo service deck status`. Restart after pulling dashboard code.
Rerun the installer after changes to the service definitions.

The service listens on 0.0.0.0 port 8788 for trusted LAN/VPN use only.
Set DECK_HOST=127.0.0.1 or DECK_PORT=8788 in /etc/default/deck to
override the address or port, then restart. Keep indexing and downloads
in cron. On systemd, deck.service retries failures after 15 seconds
and logs to `journalctl -u deck`. On SysV, init.d/deck uses
start-stop-daemon and /var/log/deck.log. If Atlas is unavailable at
startup on SysV, start the service again once connectivity returns.

### Foreground dashboard

Run `./deck_dashboard` (default http://127.0.0.1:8788/) or use --bind and
--port for a trusted LAN. No authentication or TLS; read-state user is
defaults to mbligh (use --user to select a separate trusted-LAN profile; this is not authentication). The service makes outbound requests to user-supplied
feeds. **Never expose it publicly.** Mutating browser requests are same-origin
JSON POSTs, with bounded request size.

### Android
The dashboard favicon and Android launcher use the same red RSS artwork. Keep
`dashboard/static/favicon.png` and `res/mipmap-xxxhdpi/deck_icon.png` in sync.

The internal Play build runs independently of the home dashboard. It needs
internet access to Atlas. The index and download jobs still supply new articles.
The Android app bundles the mobile UI at a private WebView origin and uses
an origin-scoped message channel for reader operations. Only the four static
UI assets are served to the WebView. A serialized worker runs the shared
`dashboard/reader.py` and `dashboard/read_state.py` with Chaquopy and the
portable PyMongo driver. The connection uses the standard Atlas seed list
(to avoid SRV resolution through /etc/resolv.conf), verified TLS, the
`deck-android` database account and the same `mbligh` reader profile as desktop.
Update the seed list if the Atlas replica set changes.

The account needs read access to articles, subscriptions, folders and schema,
and read/write on read_state, archive_state and bookmarks in the deck database.
Only active subscriptions supply names. Bookmarks from retired feeds retain
their numeric source IDs. The app supports filtering, reading, archiving,
bookmarks, displaying RSS URLs and Android print (including Save as PDF).
Manage subscriptions and view feed health through the dashboard.

The public [GitHub APK](https://github.com/mbligh/deck/releases) and initial
Play bootstrap bundle remain dashboard clients. Enter a trusted LAN dashboard
address such as `http://slagg:8788`. These clients load `/mobile` from that server.

On Android, the dark mobile layout shows feeds, the article list or the reader
one at a time, including in landscape. Back returns to the list or feeds.
Previous/next buttons move through articles. In the article list, swipe an
article left or right to archive it without opening it. The row follows the
drag, revealing an Archive cue that highlights at the threshold. A shorter
drag snaps back. The ellipsis buttons open feed and folder controls. In dashboard mode, feed discovery, OPML, view filters and
source health use the same dashboard code as desktop. Links in articles open
in the system browser. The app uses Android's printing and file pickers.
Save uses the dashboard's PDF exporter and paper-size setting.

In dashboard mode the app opens only the selected dashboard's `/mobile` page in its WebView.
Android actions use a message channel scoped to that page's origin. HTTP is
available for the LAN/VPN dashboard. With a TLS reverse proxy, use its external
address in the app and run the backend with, for example,
`--origin https://deck.example.org` so same-origin JSON POSTs match the browser
origin. The app uses Android's normal TLS certificate validation.

Build locally with Android SDK 36 and a JDK 17-compatible Gradle environment.

```sh
cd android
./gradlew lintRelease assembleDebug
```

GitHub Actions builds every push to `main` and publishes the signed APK to a
release tagged by commit. For in-place upgrades, configure
`DECK_KEYSTORE_BASE64` (base64 of a PKCS#12 keystore with alias `deck`) and
`DECK_KEY_PASSWORD` (keystore and key password) as repository secrets.
Without those secrets, every push publishes an individually signed preview.
Switching from one preview to another requires uninstalling the earlier APK.
Deck's server-side state is shared across installs.

#### Google Play internal testing

Deck uses package `mbligh.deck`. GitHub Actions builds an Android App
Bundle alongside the APK. To bootstrap the Play track:

1. In Play Console, create the Deck app and choose Internal testing. For
   uploads, use the existing Trail PKCS#12 keystore with alias `trail-upload`
   or generate and back up a Deck upload keystore with alias `deck` using
   `keytool -genkeypair -keystore deck-upload.p12 -storetype PKCS12 -alias deck -keyalg RSA -keysize 2048 -validity 10000`.
2. Add the base64-encoded keystore as the GitHub repository secret
   `DECK_PLAY_UPLOAD_KEYSTORE_BASE64` and its password as
   `DECK_PLAY_UPLOAD_PASSWORD`. Set repository variable
   `DECK_PLAY_UPLOAD_KEY_ALIAS` to `trail-upload` when reusing Trail's key.
   Otherwise it defaults to `deck`. Run the Deck Android workflow on `main` and
   download `Deck.aab` from the signed `Deck-play-bundle` artifact.
3. Upload the first signed bundle in Play Console, use a Google-generated app
   signing key for Deck, and roll out the internal release. Add the testers using the Google accounts
   on their devices and share the track's opt-in link. Each tester enrolls once.
4. Give a Google Play Developer API service account access to Deck and
   permission to release to testing tracks. Store its JSON credentials as
   `DECK_PLAY_SERVICE_ACCOUNT_JSON`. Once both Play signing secrets, the service
   account and the Atlas password are configured, pushes to `main` automatically
   publish to internal testing. Set the repository variable `ENABLE_DECK_PLAY_UPLOAD`
   to `false` to pause uploads or `true` to require all credentials explicitly.
   Play delivers subsequent updates to enrolled testers.

For direct Atlas releases set the repository secret with
`gh secret set DECK_MONGODB_PASSWORD --repo mbligh/deck` before enabling
Play uploads. The private build targets arm64-v8a and x86_64. To build locally
with Python 3.12 in the android directory, run:

```sh
python3.12 -m pip install --only-binary=:all: --no-compile --target app/build/atlas-deps -r app/src/atlas/requirements.txt
./gradlew -PdirectAtlas lintRelease bundleRelease
```

This produces an unconfigured bundle. The isolated Play job fills the empty
password asset after the build and before signing. Never publish the configured
bundle as an Actions artifact or a GitHub release. The password is recoverable
by anyone with the installed build. Limit testers to trusted users, never
promote it to production, and rotate the Atlas password and rebuild if a device
or bundle is lost. The public APK and any downloadable bootstrap artifacts
contain no Atlas password.

The Play upload key is separate from the GitHub APK signing key. Existing
installations of the GitHub preview need a one-time uninstall before installing
Deck through Play. The dashboard retains read state, bookmarks and archives.
Deck's web interface still updates when the dashboard is updated.

### Desktop and shared dashboard behavior

- Dark compact full-viewport three-pane layout: folder/source tree, article
  list, reader. Defaults are 1/6, 1/3 and 1/2 of available width, with draggable
  and keyboard-adjustable dividers, independently scrolling panes, 18px
  system sans-serif article text, no global header/footer.
- The hamburger menu sets the reader width from 25% to 100% of the pane.
  The default is 100%. Narrower settings center the article with black side
  gutters. The browser stores the preference locally for screen reading.
- Only download.status=succeeded articles are visible, even if parsing failed.
  Lists sort by first_downloaded descending, then inserted and ID descending.
  The first successful download or metadata-only video import sets this
  timestamp atomically. Reindexing, reparsing and explicit redownloads
  preserve it. Dashboard startup seeds missing values for successful articles
  from download.completed (fallback inserted), preferring inserted for
  YouTube RSS entries because older indexers rewrote their completion dates.
  Publication dates remain visible.
  500 items per page, then Load More. All articles and each folder/source
  have selectable lists. Sidebar counts represent the active view (unarchived,
  bookmarked or all). All articles displays the sum of active source counts
  (shared articles count once per active source, but list rows are deduplicated).
  View All and View Unarchived exclude articles with no active subscription;
  View Bookmarked includes unsubscribed-only bookmarks once in the global count
  and list. The tooltip explains shared memberships and unsubscribed-feed exclusions.
  Foreground lists and background refresh apply the same visibility rules.
  Historical articles remain in storage; global mark-all-read affects active
  sources, plus unsubscribed-only bookmarks when in View Bookmarked.
- While the dashboard is open, a 60-second asynchronous refresh checks Atlas
  for newly available articles and updated counts. It reveals newly nonempty
  sources/folders and merges the current view's loaded article prefix in
  download order without resetting the reader, selection, or displaced
  rows. Both desktop and Android keep the first visible article anchored by ID
  and pixel offset, even when the list was at the top. Arrivals above it remain
  offscreen until the user scrolls up. Short lists retain enough trailing space
  to avoid scroll clamping. Android saves the anchor while the reader hides the
  list and restores it when returning; changing feeds resets the anchor.
  Pagination is rebased against the server and deduplicated. Slow or
  failed checks do not interrupt navigation; overlapping polls and stale
  replies after navigation or read/archive/bookmark writes are discarded. The poll
  reads projected metadata only and does not hold the interactive read lock
  or allocate read sequences; the next foreground request allocates as usual.
- Reader displays allowlisted reconstructed cooked HTML or legacy parse.html;
  if missing, shows RSS summary and parse-status notice. The original
  article link opens separately. Never serve raw_html. Relative image URLs
  are resolved against final URL, Trafilatura graphic nodes become img,
  direct remote HTTP(S) images load without referrer, and failing image loads
  show a compact fallback link. Publishers may see the browser IP.
- Up/Down navigates the current list; Down at the end loads more or advances
  to the next nonempty feed, skipping hidden feeds and avoiding overlapping
  folder-wide lists. No wrap after final feed or All articles. Backspace and
  Delete archive the selected article without changing read or bookmark state.
  In Unarchived it disappears and selection moves to an adjacent article.
  When no rows remain, reload the current list to check for further articles,
  then advance to the next nonempty feed (or next nonempty section for a
  section-wide selection) in sidebar order, without wrapping. Neither
  transition marks the next article read; All and Bookmarked retain the row.
  Archive is one-way on the keyboard; the reader has an Unarchive action
  to restore it. Repeated keydown events do not archive successive articles.
  Keyboard shortcuts do not intercept editing fields or dialogs.
- Article header Print uses the browser's print dialog and print stylesheet:
  white background, dark text, article-only layout and native paper selection
  (CSS page size auto). Save downloads a PDF with the same print stylesheet
  via headless Debian chromium on the server. PDF paper size defaults from
  browser locale (Letter for US/Canada/Mexico/Philippines, A4 otherwise);
  an Auto/Letter/A4 selector persists locally in the browser and applies to
  Save only. The PDF renderer receives only sanitized article HTML, embeds
  bounded raster images fetched from DNS-pinned public addresses (no private
  or redirected-unvalidated destinations), and leaves unavailable-image links.
  The headless browser gets a temporary isolated profile, no publisher
  scripts or remote resources, and bounded generation time; at most two
  PDF exports run simultaneously. Install chromium and curl on the dashboard
  host to enable direct PDF saving; native Print works without them.
- Plus button accepts RSS/Atom URL, website URL or publication keyword.
  Discovery validates direct feeds, HTML autodiscovery/feed links, common
  feed paths, then Feedsearch and Feedly search as fallbacks; keyword searches
  use Feedly. Verified candidates are deduplicated and selectable. An
  explicitly confirmed unverified URL can be saved. Adding creates the
  subscription immediately, then indexes/downloads up to 100 articles in a
  background thread; later cron runs handle remaining work. Import job
  progress is only in memory.
- A separate View menu immediately left of the hamburger selects All,
  Unarchived (default), or Bookmarked. The hamburger retains mark section
  read and OPML import/export. Bookmark icons appear in the list and reader;
  they toggle saving without changing read/archive state or selection.
  Archived rows are labelled in All and Bookmarked. No read/unread view
  filter remains in the UI; unread titles remain bold.
  OPML 1/2 import retains nested paths as flat folder labels, skips duplicate
  normalized URLs and assigns unique names; scheduled indexing handles those
  imports. Export groups active RSS URLs by current folder/name, omitting
  non-RSS sources. DTD/entity declarations are forbidden.
- Right-click menus support rename and delete on folders and sources;
  both offer Archive all.
  Source moves go in a viewport-clamped Move to section flyout with
  every other section and New section. RSS/Atom subscriptions also offer Show RSS
  URL, which fetches the current configured URLs by stable source ID and displays
  all of them in a selected read-only text area; non-RSS feeds hide this action.
  Only RSS source IDs, not URLs, are included in periodic sidebar metadata.
  Right-click Archive all acts immediately without confirmation. It
  archives currently downloaded articles from the selected feed or the section’s current subscriptions,
  without changing read status or bookmarks. Reload the current article list and
  counts; newly downloaded articles remain unarchived. Deletion preserves
  articles and is refused while a relevant background import is running.

Main API routes:

| Method/path | Purpose |
| --- | --- |
| GET /api/sources | Folder/source ID/name map and unarchived, all and bookmark counts (legacy unread counts retained), including historical labels |
| GET /api/refresh?source=17&view=unarchived&limit=500 | Read-only background sidebar counts and current sorted article prefix |
| GET /api/articles?source=17&offset=0&view=unarchived | Paginated metadata list with read/archived/bookmarked flags; view=unarchived/all/bookmarked; repeat source for folder-wide filter (legacy unread and view_read supported) |
| GET /api/articles/{article_id} | Sanitized reader content, metadata, parse status and read/archived/bookmarked flags |
| POST /api/discover | Search/direct discovery of available feeds |
| POST /api/sources; GET /api/source-job?id=17 | Add a subscription and poll background import |
| POST /api/source-action | Rename, move or delete source/folder by numeric ID |
| GET /api/source-rss?id=17 | Configured RSS/Atom URLs and current name for one active RSS source; 404 otherwise |
| GET/POST /api/opml | Export/import OPML |
| POST /api/bookmark | Set per-user bookmark state with article id and bookmarked boolean; returns updated counts |
| POST /api/read | Mark article read/unread (returns state_change delta) or mark selected sources/all read (returns full counts) |
| POST /api/pdf | Same-origin article PDF download with article id and paper Letter/A4; no read/archive changes |
| POST /api/archive | Set per-user archive state with article id and archived boolean (state_change delta), or action=all with exactly one of folder_id or source_id (full sidebar counts) |

### Read and archive tracking

One record per user/source, using a contiguous high-water mark plus inclusive
merged read_ranges for exceptions. The downloader assigns missing sequence numbers
immediately when a download succeeds. Indexing also assigns sequences for new
memberships on already downloaded articles. A final batch at the end of each
non-preview download run repairs outstanding sequences in oldest-first download
order. Android can display an article while allocation is pending, but postpones
automatic read tracking until its sequences exist. The dashboard can still
allocate on demand. The phone never allocates sequences. Late downloads receive new sequence numbers
regardless of publication date; never renumber a source after allocation.

Shared articles are considered read if **any** source membership is read.
Explicit article read/unread updates all memberships; mark all read advances
the selected source ranges. The first automatically previewed item is not
marked read; deliberate selection marks read after display. Reading or marking
unread changes only typography; read articles remain visible in Unarchived.
Archive status independently uses the same compact interval code and sequence
numbers in a separate archive_state collection; an article is archived if any
membership is archived, and explicit archiving/unarchiving sets all memberships.
On 2026-12-14, the live Deck database's existing read-state snapshot was
copied once into the previously empty archive_state collection (94 source
state documents for mbligh, covering 3,894 successfully downloaded articles).
The copy was verified and recorded as completed in schema.archive_from_read_v1
(the schema document with _id "archive_from_read_v1"). Do not repeat it:
new reads and subsequent unarchive actions must remain independent. For new
profiles, absent archive state means unarchived. No article content, original
read flags or bookmarks are removed by archiving.
Unarchived is the default view. All includes archived and unarchived articles
from subscribed feeds; Bookmarked includes saved articles regardless of read
or archive state, even from unsubscribed feeds. Counts sum matching feed
memberships, with the historical-only bookmark exception. Empty sources and
folders are hidden on unarchived/bookmarked reloads, but shown in All.
Mark unread reverses an individual selection. There is no automatic history
expiration.

The dashboard computes read/archive-state snapshots from projected article metadata and
per-source state in memory, not a join or individual per-article DB lookup.
Single-article read/archive writes reuse server-cached sequence metadata from
list/poll snapshots or the article detail; on a cache miss, query only that
article, allocating only its missing sequences. Never trust client-supplied
sequence numbers. Return the confirmed previous/new flag and source IDs;
the browser updates cached sidebar counts (including shared and historical
memberships) synchronously after success. Periodic refresh reconciles full
counts and sequence metadata. Bulk mark-read, bulk archive and bookmark changes still
return complete counts; bulk archive advances the selected source ranges in
archive_state using the same metadata snapshot for the returned counts. This is appropriate for the current small database, but whole-catalog scans
may become a scaling concern. Read and archive updates compare the previous
intervals before writing and retry when a phone and desktop edit the same source.
Each source is updated separately. The dashboard remains single-profile and
requires a trusted network.

## Operations and maintenance

### Installation

Install dependencies listed in requirements.txt (system packages preferred
where available), Python 3.13 target; install Debian nodejs and node-jsdom for default extraction (no npm install); install curl for Bloomberg, FT, The Economist and F1Technical. Put the
Atlas URI on a single line in ~/.mongodb/deck (chmod 600), with readWrite
access to Deck. Never commit credentials. Fresh databases need
`./migrate_catalog --apply` initialization before starting workers.

```sh
./show
./index BBC
./download --source BBC --limit 100
./run --source BBC
./run --dry-run
./index
./download
./find_latest_record BBC
./deck_dashboard --bind 0.0.0.0 --port 8788
```

CLI accepts positional names or repeatable --source. No selection means all
active subscriptions for ordinary jobs. --dry-run does not mutate Atlas,
including no index/lease writes; index preview fetches feeds, download preview
does not fetch pages. Run preview separately shows discovery and existing
queue without simulating insertion. `./pull` aliases index.

Scheduled on slagg, the operator's cron command is:
```sh
(cd /home/mbligh/deck && ./index ; ./download) >> /home/mbligh/.log/deck 2>&1
```
Use the native one-shot commands, not a frontend scheduler. Logs/stderr include
normalized URLs and feed/reparse failure diagnostics. Dashboard database errors
log the MongoDB code without dumping credentials or raw documents.

### Reprocessing and storage

```sh
./reparse BBC
./reparse --all
./reparse --all --dry-run
./reparse --all --limit 100
./reparse --all --workers 4
./reparse --all --compact-only
```

Reparse operates on successful records with stored BSON binary HTML, without
network downloads. It updates derived formats and parse metadata, preserving
ordinary raw/download fields. Already-downloaded records are not automatically
reparsed on a code update. BBC photo cards can be recovered from retained raw
HTML without fetching the article again; reparse the affected BBC sources. Compact-only converts legacy/v1 raw storage to v2,
skips v2 records, reports bytes_saved and is resumable. It preserves ordinary
metadata/cooked/markdown/read state; legacy YouTube is a deliberate exception
converted to description/thumbnail. Preview and limit can be used to batch
any maintenance. Reparse defaults to a bounded thread pool with one worker per
available logical CPU (respecting CPU affinity); each worker fetches and parses
its own raw document. Readability subprocesses run simultaneously. Use
`--workers N` to limit parallelism or `--workers 1` for sequential processing.
Metadata-only sorting and limits select the same records before workers start;
results are reported in completion order. Existing atomic download/parse guards,
read state and bookmarks are unaffected. Dry-run and raw compaction remain
sequential. A nonzero exit means failed or concurrently changed records.
Deploy current code to all workers before compaction.

Atlas previously reached a 512 MB quota and blocked writes. Removing large
unnecessary video player HTML and compacting raw storage substantially reduced
usage. The current storage headroom is not recorded here; check live Atlas
stats before large migrations. The existing `./export_all` exports only
articles/sites into ignored exports/; it is **not a full database backup**.
Use a full database backup including catalog, counters, bookmarks, archive and read state for
schema changes. No automatic retention/pruning policy is implemented.

### Numeric catalog migration (already completed on the current database)

Historical reference / instructions for a fresh or older deployment only:
stop dashboard, disable cron, wait for all Deck commands to exit, back up
the entire database, then:

```sh
./migrate_catalog
./migrate_catalog --apply
```

Without --apply this is a non-writing preview. The migration persists its
mapping and old subscription records in a durable version-1 checkpoint,
allocates stable IDs for active and historical/orphaned identities, rewrites
article source memberships and read_seq keys atomically per document (marking
source_schema=2), moves read-state/counter keys, writes the catalog and finally
sets schema version 2. Previous display_name becomes the sole current name.
It preserves article IDs, read sequences/ranges, URLs and content. The
migration is resumable with --apply after interruption while writers remain
stopped, not a cross-collection transaction. New CLI/dashboard versions refuse
to run on an uninitialized or partially migrated catalog. A completed migration
returns already migrated; no redownload or reparse is required. Resume only
updated workers after success.

## Testing and constraints

Use requirements-test.txt for Python tests, including mongomock:

```sh
python3 -m unittest discover -s tests -v
node --test tests/*.js
```

Node is used for offline parsing and tests; no runtime Node server or npm installation is required on Debian.
Tests mock HTTP and Atlas and cover normalization, queue/retry, extraction,
images, read state, navigation, discovery/OPML, catalog rename and migration
interruption/resume. The numeric catalog change was tested with 103 Python
tests and 14 JavaScript tests passing locally; those were not live Atlas
integration tests.

Remaining work: improve LiveAuctioneers discovery, general CSS-selector
indexing and eventual forum/thread synchronization; refine extraction for
unusual sites and publisher-specific failures; add authentication when
appropriate, retention/storage management and scale read-state snapshots if
the article corpus grows. Remote image reliability, blocked publishers,
interactive comics and non-HTML media are known limitations. Do not weaken
sanitization or bypass queue/storage safeguards to solve individual extraction
issues.

Keep this document synchronized with substantive architectural, schema and
operational changes; prefer updating the relevant section over appending
contradictory historical implementation notes.



### Source health

`./show --health` (or `./show --json`) and the dashboard hamburger menu's
Source Health dialog share a read-only report over every active subscription,
regardless of unread counts. The sortable, searchable table distinguishes
stored article counts by download status, parse failures, and download errors
with counts, including HTTP 401/403, SSL and excluded media. Shared articles
count once for each source membership. The report projects metadata only.

`index_health` stores one bounded latest attempt per numeric source ID and
per RSS endpoint (SHA-256 of URL), including status, last attempt/completion,
last successful completion, HTTP status, received and accepted entry counts,
and short error labels. The source-level status includes database indexing
failures; individual RSS fetch outcomes remain visible for partial failures.
Scheduled CLI indexing and dashboard background imports record these outcomes;
dry runs never write telemetry. Older sources are unknown until indexed again.
An empty feed requires a successful index and all feeds successfully returning
zero entries; no stored articles alone does not establish that a feed is empty.
The health API is GET /api/source-health. It neither fetches nor retries feeds.
The dialog provides a confirmed Delete action per subscription using the existing
source-action API; it preserves historical articles/read state and refreshes the
health report and sidebar after success.

### Optional headed browser downloader

Autosport (`autosport.com`, `www.autosport.com`) and NYTimes
(`nytimes.com`, `www.nytimes.com`, including Wirecutter and future feeds) use the reusable
`BrowserDownloader` transport instead of requests. Install the optional
system packages `python3-playwright` (from apt.mbligh.org), `chromium`,
`xvfb` and `xauth` on the downloader host. No bundled browser download, npm
installation, desktop session or virtualenv is needed. Other sources do not
require these packages.

The browser worker starts lazily via `xvfb-run -a`, runs headed system
Chromium and is reused within a download invocation. Each article/hop has
an isolated browser context; the rendered HTML is captured after up to ten
seconds of settling. Main-document HTTP redirects are intercepted and returned
to the existing queue so destination site leases and redirect limits apply.
Browser subresource requests are managed by Chromium, not counted as separate
Deck article hops. The parent enforces the existing 90-second deadline,
bounds the returned HTML, and tears down the worker process group on timeout
or invocation exit. HTTP and MIME failures retain the standard queue policy.
Chromium sandboxing is explicitly enabled; no stealth flags or stored credentials.
The host must support Chromium sandboxing (including its user namespace or
setuid sandbox configuration).
A missing browser runtime appears as a retryable download error.

Terminal download failures, regardless of hostname or error type, can be explicitly requeued:
```sh
./download --source 'Autosport F1' --retry-failed --dry-run
./download --source 'Autosport F1' --retry-failed
./download --source Wirecutter --retry-failed
```
The flag requires explicit source selection and resets terminal download failures
in those sources regardless of error or transport, leaving successful articles,
active downloads, retry-backoff records, other sources, read state and article
membership intact. Shared articles are requeued once for all memberships. The normal per-source download limit
still applies; subsequent invocations continue processing pending articles.

### LWN subscription authentication

LWN article requests are handled by an isolated requests session, not Chromium.
Public articles work without credentials. On HTTP 401/403 or a login redirect,
Deck posts the LWN form at https://lwn.net/Login/ with the configured username
`mbligh` and the password read from `~/.auth/lwn` (only trailing CR/LF removed).
Keep the file private (chmod 600). The login request never follows redirects or
stores its response as article content. The LWNSession cookie stays in memory
and is reused for the invocation, with at most one additional login attempt.
Only canonical HTTPS lwn.net receives authenticated requests. No password or
cookie is stored in Git or Atlas. Login failures are reported with bounded
diagnostics, and ordinary queue backoff applies.

Requeue previously failed LWN 403 downloads with
`./download --source LWN --retry-failed`. The flag remains source-scoped and
does not reset successful articles.

Native curl failures in RSS indexing, article download and feed migration print the
exact shell-quoted invocation and stderr locally, including a command to recreate
the temporary output directory before rerunning. Atlas retains short error labels
rather than full command lines or stderr.

### HTTP feed migration

Run `./migrate_https` to validate equivalent HTTPS URLs for active RSS
subscriptions without writing to Atlas. Run `./migrate_https --apply` to
change only validated URLs, optionally with repeatable `--source NAME`.
The executable uses standard TLS-verified curl, HTTPS-only redirects, bounded
requests and feedparser validation. Source IDs, folder membership, article and
read/archive/bookmark records are unchanged. Duplicate URLs and concurrent subscription
changes are reported instead of overwritten. Failed URLs are retained and
the command exits nonzero if any endpoints fail or conflict. Old endpoint
health telemetry remains historical; subsequent indexing records the new URL.

### Serious Eats recipe images

Deck simplifies single-photo mntl-sc-block-image figures before extraction and unwraps recipe introductions when followed by directions so Readability keeps both the essay and illustrated steps. Reparse stored articles to apply this change.

### Exclude from all

Folder and source menus expose independent `exclude_from_all` booleans stored in Atlas folders and subscriptions. Global non-bookmarked article lists and totals exclude sources when either flag is true; explicit folder/source navigation and bookmarks remain available. Missing flags default to false. Downloads are unaffected.

Excluded sources remain outside global bulk mark-read actions (unless the global Bookmarked view is active); explicit feed/folder actions still operate on them. Regression tests cover independent OR settings, count adjustments, shared articles, bookmarks, future sources, and source/folder menu controls.

The sidebar's global shared-membership tooltip uses `included_overlap` (computed only from nonexcluded sources) while Bookmarked uses original `overlap` over all sources. This keeps counts and explanations consistent when some folders or feeds are excluded.
