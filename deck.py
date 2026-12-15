#!/usr/bin/python3
import feedparser, pprint, pymongo, requests, time, os, re, datetime, pytz, json, http
from pathlib import Path
from functools import lru_cache
import subprocess
from command_diagnostics import report_command_failure
import tempfile
import bs4
import catalog
import health
BeautifulSoup = bs4.BeautifulSoup
from dateutil import parser
from dateutil.tz import UTC
from urllib.parse import urljoin, urlparse

# TODO: make sources a tree rather than a flat list

@lru_cache(maxsize=1)
def get_database():
    path = Path.home() / ".mongodb" / "deck"
    try:
        uri = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise RuntimeError(f"Cannot read MongoDB credentials from {path}") from None
    if not uri.startswith(("mongodb+srv://", "mongodb://")):
        raise RuntimeError(f"Expected a MongoDB connection URI in {path}")
    return pymongo.MongoClient(uri, tz_aware=True)["deck"]


def getUrl(url):
    agent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
    response = requests.get(url, timeout=30, headers={'User-agent': agent, 'Accept-Encoding':'utf-8'})
    response.raise_for_status()
    return response.text


def getSoup(url):
    for retries in range(5):
        time.sleep(2)
        soup = BeautifulSoup(getUrl(url), "html.parser")
        if not soup is None:
            return soup
    return None


def scrub(string):
    return str(string)


def sanitize_filename(filename):
    filename = re.sub(r'[\s_-]+', '_', scrub(filename))
    filename = re.sub(r'[^\w._]', '', filename).strip()
    return filename


def fullmatchtv_items(url): # "https://fullmatchtv.com/rugby/"
    # for a in getSoup(url).findAll("a")
      #  href = a.get("href")
    for item in getSoup(url).findAll("div", {"class": "item-details"}):
        yield item.find("a").get("href")


def get_href_regex(url, pattern):
    for a in getSoup(url).findAll("a"):
        href = a.get("href", "")
        if re.search(pattern, href):
            yield href


def vidia_download(url):
    for a in getSoup(url).findAll("a", {"href": "#"}):
        if 'Original' in a.text:      # maybe better to scan for 'o' in "onclick" attr
            m = re.search(r"download_video\('(\w+)','(\w)','([a-zA-Z0-9_-]+)", a["onclick"])
            if not m:
                continue
            print(m.groups())
            (vid, mode, vhash) = m.groups()
            assert mode == "o", "incorrect mode: %s" % mode
            print("https://vidia.tv/dl?op=download_orig&id=%s&mode=o&hash=%s" % (vid, vhash))
            # https://vidia.tv/dl?op=download_orig&id=zhfx2w19q2ju&mode=o&hash=624330-156-146-1605806242-d70d3b795030418faf01c675dd995603
    return None

def search_limetorrents(search_url): # 'https://www.limetorrents.info/search/all/f1-1080p/date/1/'
    soup = getSoup(search_url)
    entries = []
    for ttname in soup.findAll('div', {"class":"tt-name"}):
        if len(ttname.findAll('a')) != 2:
            continue
        row = ttname.parent.parent
        print(row)
        a = ttname.findAll('a')[1]
        uid = a['href'].lstrip('/') # not ideal. want magnet here.
        title = a.text
        link = urljoin(search_url, a['href'])
        # EntryTorrent(source, uid, title, link)


def sanitize_html(html):
    html = scrub(html)
    # print(html, "\n-------------------------------------------")
    soup = BeautifulSoup(html, 'html.parser')
    html = scrub(soup.getText())
    html = re.sub(r"\s*\n\s*\n\s*", r"<p>\n", html)
    # TODO: make this into a configurable set of per feed filters?
    html = re.sub(r"Read more of this story at Slashdot.\s*", r"\n", html)
    html = re.sub(r"<p>\s*$", r"", html)
    # print(html, "\n============================================")
    return html


class Entry:
    def __init__(self, source, uid=None, title=None, summary=None, link=None, time=None):
        self.source = source
        self.id = uid
        self.title = title
        self.summary = summary
        self.link = link
        self.time = time

    def json(self, data=None):
        data = dict(data or {})
        data["id"] = self.id
        data["title"] = self.title
        data["summary"] = self.summary
        data["url"] = self.link

        if self.source.time_enabled:
            data["time"] = self.time
        return dict([(k,v) for (k,v) in data.items() if v is not None])

    def __repr__(self):
        return 'ENTRY "%s"' % self.title


class EntryRSS(Entry):
# https://github.com/RSS-Bridge/rss-bridge
    def __init__(self, source, rss):
        Entry.__init__(self, source)
        self.rss = rss
        try:
            self.id = scrub(rss.get("id") or rss.get("link") or "")
            self.title = scrub(rss.title)
            self.summary = sanitize_html(rss.get("summary", ""))
            self.link = rss.link if "link" in rss else None
            if "published_parsed" in rss:
                self.timestr = rss.published
            elif "updated_parsed" in rss:
                self.timestr = rss.updated
            else:
                self.timestr = None
            if self.timestr:
                self.time = parser.parse(self.timestr).astimezone(UTC)
        except:
            try:
                pprint.pprint(rss)
            except:
                print(rss)
            raise

    def json(self):
        # feedparser merges RSS category, dc:subject and Atom category into
        # tags (and may also add media:keywords to tags). Preserve these
        # structured values, not the whole provider response.
        tags = self.rss.get("tags") or []
        terms = [tag["term"] for tag in tags if isinstance(tag, dict)
                 and isinstance(tag.get("term"), str) and tag["term"].strip()]
        keywords = self.rss.get("media_keywords")
        keywords = [word.strip() for word in keywords.split(",") if word.strip()] if isinstance(keywords, str) else []
        return super().json({"rss_tags": list(dict.fromkeys(terms)),
                             "rss_keywords": list(dict.fromkeys(keywords))})


class EntryRugby(Entry):
    def __init__(self, source, title, torrent, streaming):
        Entry.__init__(self, source)
        # print(f"EntryRugby | {title} | {torrent} | {streaming}")
        self.id = os.path.basename(torrent) if torrent else streaming
        self.link = streaming or torrent
        # base = torrent.rstrip(".torrent").rstrip(".mkv")

        self.date = title.split()[-1]
        assert re.match(r"(\d\d)\.(\d\d)\.(\d\d\d\d)$", self.date), \
                f"EntryRugby found no date in title: {title}"
        self.date = re.sub(r"(\d\d)\.(\d\d)\.(\d\d\d\d)$", r"\3/\2/\1", self.date)
        self.title = re.sub(r" [\d\.]+$", r" ", title) + self.date

        try:
            self.time = parser.parse(self.date).astimezone(UTC)
        except:
            print(self.date)
            raise
        self.summary = self.title
        self.torrent = torrent
        self.streaming = streaming
        # print("EntryRugby:", torrent, self.title, self.link, self.date)
        # Maybe convert to magnet using https://pypi.org/project/torrentool/


    def json(self):
        return Entry.json(self, {"torrent": self.torrent, "streaming": self.streaming})


class EntryLiveAuctioneers(Entry):
    def __init__(self, source, item):
        Entry.__init__(self, source)

        self.json_data = dict(item)
        self.id = str(item["itemId"])
        self.title = item.get("title", self.id)
        main_image = (item.get("photos") or [None])[0]        # This might fail?
        spec = f'{item["sellerId"]}/{item["catalogId"]}/{item["itemId"]}_{main_image}_x.jpg'
        if main_image:
            self.json_data["image_url"] = "https://p1.liveauctioneers.com/" + spec
        self.link = f"https://www.liveauctioneers.com/item/{item['itemId']}"


    def json(self):
        return Entry.json(self, self.json_data)       # Store everything we got back from the json


class EntryTorrent(Entry):
    def __init__(self, source, uid, title, link): # added, size, seeds, leach
        Entry.__init__(self, source, uid=uid, title=title, link=link)


## Source is defined as a collection of entries, with a unique ordering.
## Often they will have a date field, but this may not be present, or unique.

# Do multiple sources potentially feed into a single channel / folder / tag?

class Source:
    def __init__(self, name, urls, time_enabled=True, title_search=None):
        self.name = catalog.validate_name(name)
        self.id = name  # Standalone/legacy fixture; configured sources use integer IDs.
        self.rss_filter_key = "digg" if name == "Digg" else None

        self.urls = urls if type(urls) is list else [urls]
        self.dirname = os.path.dirname(self.urls[0])
        self.entries = []
        self.time_enabled = time_enabled # disable this if the source provides garbage time


    def update(self, *, dry_run=False, db=None):
        from pipeline import index_entries
        return index_entries(self, db, dry_run=dry_run)

    def find(self, *args, **kwargs):
        return get_database().articles.find({"sources": self.id}, *args, **kwargs)

    def find_latest_record(self):
        return next(self.find().sort([("inserted", -1), ("_id", -1)]).limit(1), None)


    def __repr__(self):
        return "%s %s" % (type(self).__name__, self.name)


def fetch_rss(url):
    """Fetch RSS with native curl for F1Technical; otherwise use feedparser."""
    if urlparse(url).hostname not in ("f1technical.net", "www.f1technical.net"):
        return feedparser.parse(url)
    max_bytes = 8 * 1024 * 1024
    with tempfile.TemporaryDirectory() as directory:
        body = Path(directory) / "feed"
        argv = ["curl", "--disable", "--silent", "--show-error", "--location",
                 "--max-redirs", "5", "--proto", "=http,https",
                 "--proto-redir", "=http,https", "--connect-timeout", "10",
                 "--max-time", "30", "--max-filesize", str(max_bytes),
                 "--output", str(body), "--write-out", r"%{http_code}\n%{url_effective}",
                 "--", url]
        try:
            result = subprocess.run(argv, capture_output=True, timeout=31, check=False)
        except FileNotFoundError:
            report_command_failure(argv, directory)
            raise health.FeedError("curl executable not found on PATH") from None
        except subprocess.TimeoutExpired as exc:
            report_command_failure(argv, directory, exc.stderr)
            raise health.FeedError("curl feed request timed out") from None
        if result.returncode:
            report_command_failure(argv, directory, result.stderr)
            raise health.FeedError(f"curl exit {result.returncode}")
        status_text, _, final_url = result.stdout.partition(b"\n")
        if not status_text.isdigit() or not final_url:
            raise health.FeedError("curl returned no HTTP status or effective URL")
        status = int(status_text)
        if status >= 400:
            report_command_failure(argv, directory, result.stderr)
            return feedparser.FeedParserDict(status=status, entries=[])
        with body.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise health.FeedError("RSS feed exceeds size limit")
        rss = feedparser.parse(raw, response_headers={"content-location": final_url.decode("utf-8")})
        rss["status"] = status
        return rss


class SourceRSS(Source):
    filters = { "digg" : [ ("SPONSORED", "kicker"), ("AFFILIATE", "kicker") ] }

    def rss_filter(self, rss_entry):
        for (substr, field) in SourceRSS.filters.get(self.rss_filter_key, []):
            if substr in rss_entry.get(field, ""):
                return True
        return False

    def update(self, *, dry_run=False, db=None):
        self.entries = []
        failures = []
        telemetry = db if not dry_run and type(self.id) is int else None
        for url in self.urls:
            token = health.begin(telemetry, self, url)
            status = None
            print("SourceRSS", self.name, "UPDATE", url)
            try:
                rss = fetch_rss(url)
                status = rss.get("status")
                if status is not None and status >= 400:
                    raise health.FeedError(f"HTTP {status}")
                if rss.get("bozo") and not rss.entries:
                    reason = rss.get("bozo_exception")
                    raise health.FeedError("Feed parse failed: " + health.error_label(reason))
                if not rss.get("version") and not rss.entries:
                    raise health.FeedError("Response is not an RSS/Atom feed")
            except Exception as exc:
                reason = health.error_label(exc)
                health.finish(telemetry, self, token, "failed", url, error=reason[:200],
                              http_status=status, received=None, accepted=None)
                message = f"{url}: {reason}"
                failures.append(message)
                print(f"FEED FAILED {self.name}: {message}", flush=True)
                continue
            before = len(self.entries)
            for r in rss.entries:
                if self.rss_filter(r):
                    continue
                # Make sure we end up with oldest first here
                try:
                    self.entries.insert(0, EntryRSS(self, r))
                except (ValueError, AttributeError, TypeError):
                    print("Skipping malformed feed entry")
            health.finish(telemetry, self, token, "succeeded", url, http_status=status,
                          received=len(rss.entries), accepted=len(self.entries) - before)
        count = Source.update(self, dry_run=dry_run, db=db)
        if failures:
            raise health.FeedError(f"{len(failures)} of {len(self.urls)} feeds failed; indexed {count} entries from remaining feeds")
        return count


class SourceRugby(Source):
    def update(self, *, dry_run=False, db=None):
        self.entries = []
        for url in self.urls:
            soup = getSoup(url)
            for row in soup.find_all("div", class_="row"):
                try:
                    title = row.find("strong")
                    if not title:
                        continue                          # Invalid row
                    title = title.text
                    if not re.search(r" \d+\d+\.\d+\d+\.\d+\d+", title):    # Oddball eg. weekly summary
                        continue
                    torrent = streaming = None
                    for a in row.find_all("a", href=True):
                        if torrent is None and a["href"].endswith(".torrent"):
                            torrent = urljoin(url, a["href"])
                        if streaming is None and a["href"].startswith("https://mega.nz/"):
                            streaming = a["href"]
                    # Make sure we add oldest first here
                    self.entries.insert(0, EntryRugby(self, title, torrent, streaming))
                except:
                    print(row.prettify())
                    raise
        return Source.update(self, dry_run=dry_run, db=db)


# https://www.liveauctioneers.com/content/catalog/417714?page=1&pageSize=9999
class SourceLiveAuctioneers(Source):
    def update(self, *, dry_run=False, db=None):
        self.entries = []
        for url in self.urls:
            try:
                assert url.startswith("https://www.liveauctioneers.com/")
                catalog = re.match(r"^\d+", urlparse(url).path.rstrip('/').split('/')[-1])[0]
            except:
                print(f"Invalid URL {url}")
                raise
            data_url = f"https://www.liveauctioneers.com/content/catalog/{catalog}"
            json_data = json.loads(getUrl(data_url + "?page=1&pageSize=9999"))
            for item in json_data['payload']['items']:
                self.entries.append(EntryLiveAuctioneers(self, item))

        return Source.update(self, dry_run=dry_run, db=db)


def mongoDB_doc_to_json(doc, tz=pytz.utc):
    result = {}
    for (k,v) in doc.items():
        # print(k,v)
        if k == "_id":
            continue
        if type(v) is datetime.datetime:
            # print(v, "===>", v.replace(tzinfo=pytz.utc).astimezone(tz))
            tztime = v.replace(tzinfo=pytz.utc).astimezone(tz)
            result[k] = tztime.strftime("%Y-%m-%d %H:%M:%S.%f %Z")
            # print(str(v), "===>", result[k])
        else:
            result[k] = str(v)
    return result

def urlbody(url):
    parsed = urlparse(url)
    return parsed.netloc + parsed.path


def export_all(data_path, metadata_path):
    db = get_database()
    for name in db.list_collection_names():
        target = Path(metadata_path if name in ("sources", "users") else data_path) / name
        export_collection(db[name], target)


def export_collection(collection, filename):
    from bson import json_util
    records = list(collection.find())
    Path(filename).write_text(json_util.dumps(records, indent=4), encoding="utf-8")
    print(len(records), " ---> ", filename)


def import_collection(filename, collection, drop=False):
    from bson import json_util
    if drop:
        raise ValueError("Destructive imports are not supported")
    data = json_util.loads(Path(filename).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Expected a JSON array")
    if data:
        collection.insert_many(data)
    print(len(data), " <--- ", filename)


filter_link_regex = ["^www.bloomberg.com/?$",
                     "^www.bloomberg.com/news/audio/",
                     "^www.bloomberg.com/news/videos/",
                     "^newslookup.com",
                    ]

def filter_link(url):
    link = urlbody(url)
    for regex in filter_link_regex:
        if re.search(regex, link):
            return True
    return False

SOURCE_TYPES = {
    "RSS": SourceRSS,
    "Rugby": SourceRugby,
    "LiveAuctioneers": SourceLiveAuctioneers,
}


def load_sources(path=None):
    path = Path(path) if path else Path(__file__).resolve().parent / "metadata" / "sources"
    rows = json.loads(path.read_text(encoding="utf-8"))
    result = []
    for row in rows:
        urls = row["urls"]
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list) or not urls or not all(
            isinstance(url, str) and url.startswith(("http://", "https://")) for url in urls
        ):
            raise ValueError(f"Invalid URLs for {row['name']}")
        enabled = row.get("time_enabled", True)
        if isinstance(enabled, str):
            enabled = json.loads(enabled)
        if not isinstance(enabled, bool):
            raise ValueError(f"Invalid time_enabled for {row['name']}")
        handler = SOURCE_TYPES[row["format"]]
        result.append(handler(row["name"], urls, time_enabled=enabled))
    if len({source.name for source in result}) != len(result):
        raise ValueError("Duplicate source names")
    return result


def configured_sources(db):
    """Active subscriptions are defined exclusively in Atlas."""
    catalog.require_ready(db)
    folders = {r["_id"]: r["name"] for r in db.folders.find({}, {"name": 1})}
    result = []
    for row in db.subscriptions.find().sort("name_key", 1):
        source = SOURCE_TYPES[row["format"]](row["name"], row["urls"],
                                             time_enabled=row.get("time_enabled", True))
        source.id = row["_id"]
        source.folder_id = row["folder_id"]
        source.section = folders[source.folder_id]
        source.rss_filter_key = row.get("rss_filter")
        result.append(source)
    return result
