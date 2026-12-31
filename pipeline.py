"""Atlas-backed article discovery and download queue."""
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, urljoin, unquote_plus, parse_qs
from uuid import uuid4
import json
import gzip
import io
import re
import time
import subprocess
from command_diagnostics import report_command_failure
import tempfile
import sys
import warnings
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import os
import browser_fetch
import structured_content
from article_parsers import parser_for, extract_readability, ReadabilityError

from bs4 import BeautifulSoup, Tag, NavigableString, Comment, MarkupResemblesLocatorWarning
from pymongo import ReturnDocument
from dashboard.read_state import ReadState
from pymongo.errors import DuplicateKeyError
import requests
import trafilatura
from markdownify import markdownify

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
LEASE = timedelta(minutes=5)
MAX_ATTEMPTS = 5
MAX_BYTES = 4 * 1024 * 1024
TRACKERS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
LWN_HOSTS = {"lwn.net", "www.lwn.net"}
BROWSER_HOSTS = {"autosport.com", "www.autosport.com", "nytimes.com", "www.nytimes.com"}
BBC_HOSTS = {"bbc.com", "www.bbc.com", "bbc.co.uk", "www.bbc.co.uk"}
BBC_TRACKERS = {"at_medium", "at_campaign", "ocid"}
HEADERS = {"User-Agent": "Deck/1.0 (article reader)"}


def now():
    return datetime.now(timezone.utc)


def normalize_url(url, base=None):
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Missing URL")
    url = urljoin(base or "", url.strip())
    if any(ord(c) < 32 or c.isspace() for c in url):
        raise ValueError("Invalid URL whitespace")
    p = urlsplit(url)
    if p.scheme.lower() not in ("http", "https") or not p.hostname or p.username is not None:
        raise ValueError("Expected an HTTP(S) URL without credentials")
    host = p.hostname.lower().rstrip(".").encode("idna").decode()
    if ":" in host:
        host = "[" + host + "]"
    port = p.port
    if port and (p.scheme, port) not in (("http", 80), ("https", 443)):
        host += f":{port}"
    # Preserve meaningful parameters, order, encoding and repeated keys.
    trackers = TRACKERS | (BBC_TRACKERS if p.hostname.lower().rstrip(".") in BBC_HOSTS else set())
    query = "&".join(q for q in p.query.split("&") if q and
                     not unquote_plus(q.partition("=")[0]).lower().startswith("utm_") and
                     unquote_plus(q.partition("=")[0]).lower() not in trackers)
    return urlunsplit((p.scheme.lower(), host, p.path or "/", query, ""))


class Downloader:
    """Site-specific hooks; queue and site leases remain in the pipeline."""
    def accept_url(self, url):
        return True

    def fetch(self, url, session, deadline):
        """Return (raw HTML bytes, redirect URL, MIME type)."""
        return fetch(url, session, deadline)

    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, base_url=base_url)


class BBCDownloader(Downloader):
    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, bbc_figures=True, base_url=base_url)

    def accept_url(self, url):
        path = urlsplit(url).path
        return path != "/iplayer" and not path.startswith(("/iplayer/", "/sounds/", "/audio/", "/programmes/", "/news/videos/"))


class DefaultCurlDownloader(Downloader):
    def fetch(self, url, session, deadline):
        return fetch_curl(url, deadline, user_agent=None)


class BloombergDownloader(Downloader):
    def fetch(self, url, session, deadline):
        return fetch_curl(url, deadline)

    def accept_url(self, url):
        return not urlsplit(url).path.startswith(("/news/audio/", "/news/videos/"))


class LWNDownloader(Downloader):
    """Use a separate HTTPS session for subscriber content, never persist cookies."""
    def fetch(self, url, session, deadline):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != "lwn.net" or parts.port not in (None, 443):
            # Canonicalize before any authenticated request. The queue handles
            # the redirect and site lease as usual.
            return None, urlunsplit(("https", "lwn.net", parts.path, parts.query, "")), None
        auth = session.deck_lwn
        try:
            return self.fetch_article(url, auth.session, deadline)
        except FetchFailure as exc:
            if str(exc) not in ("HTTP 401", "HTTP 403", "LWN login required"):
                raise
            auth.login(deadline)
            return self.fetch_article(url, auth.session, deadline)

    def fetch_article(self, url, session, deadline):
        raw, redirect, media = fetch(url, session, deadline)
        if redirect and urlsplit(redirect).hostname in LWN_HOSTS and urlsplit(redirect).path.startswith("/Login/"):
            raise FetchFailure("LWN login required")
        return raw, redirect, media


class LWNAuth:
    def __init__(self, session):
        self.session = session
        self.attempts = 0
        self.error = None

    def login(self, deadline):
        if self.error:
            raise FetchFailure(self.error)
        # One initial login and at most one renewal per invocation. Avoid
        # hammering the login endpoint for inaccessible subscriber articles.
        if self.attempts >= 2:
            raise FetchFailure("LWN authentication did not grant access")
        self.attempts += 1
        try:
            password = (Path.home() / ".auth" / "lwn").read_text(encoding="utf-8").rstrip("\r\n")
        except (OSError, UnicodeError):
            self.error = "LWN password file unavailable"
            raise FetchFailure(self.error) from None
        if not password:
            self.error = "LWN password file is empty"
            raise FetchFailure(self.error)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchFailure("Download deadline exceeded")
        # Do not follow the login POST redirect: in particular a 307/308
        # must never resend credentials to a different origin.
        self.session.cookies.clear()
        try:
            with self.session.post("https://lwn.net/Login/", data={
                "uname": "mbligh", "pword": password, "target": "/", "submit": "Log in"},
                headers=HEADERS, timeout=(min(10, remaining), min(15, remaining)),
                allow_redirects=False, stream=True) as response:
                if response.status_code not in (200, 302, 303):
                    self.error = f"LWN login HTTP {response.status_code}"
                    raise FetchFailure(self.error, delay=retry_delay(response.headers.get("Retry-After")))
                # LWN uses an LWNSession cookie. A successful POST alone is
                # insufficient; never store a login response as article HTML.
                if not any(c.name.startswith("LWNSession") and c.value and
                           c.domain.lstrip(".") == "lwn.net" for c in self.session.cookies):
                    self.error = "LWN login failed (no session cookie)"
                    raise FetchFailure(self.error)
        except requests.RequestException:
            self.error = "LWN login request failed"
            raise FetchFailure(self.error) from None


class BrowserDownloader(Downloader):
    def fetch(self, url, session, deadline):
        try:
            result = session.deck_browser.fetch(url, deadline)
        except browser_fetch.BrowserFailure as exc:
            raise FetchFailure(str(exc)) from None
        if result.get("redirect"):
            return None, normalize_url(result["redirect"], url), None
        if result.get("error"):
            raise FetchFailure(result["error"])
        if result.get("oversize"):
            raise FetchFailure("HTML exceeds size limit", permanent=True)
        status = result["status"]
        if not 200 <= status < 300:
            raise FetchFailure(f"HTTP {status}", permanent=400 <= status < 500 and
                status not in (408, 425, 429), delay=retry_delay(result.get("retry_after")))
        media = result["media"]
        if media not in ("text/html", "application/xhtml+xml"):
            raise FetchFailure("Non-HTML content: " + media, permanent=True)
        raw = result["html"].encode("utf-8")
        if len(raw) > MAX_BYTES:
            raise FetchFailure("HTML exceeds size limit", permanent=True)
        return raw, None, media


@contextmanager
def download_session():
    with requests.Session() as session, requests.Session() as lwn_session:
        session.deck_lwn = LWNAuth(lwn_session)
        session.deck_browser = browser_fetch.BrowserWorker()
        try:
            yield session
        finally:
            session.deck_browser.close()


class SlashdotDownloader(Downloader):
    def parse_html(self, raw, *, base_url=None):
        soup = BeautifulSoup(raw, "html.parser")
        absolutize_references(soup, base_url)
        bodies = soup.select('article div.p[id^="text-"]')
        if len(bodies) == 1:
            body = bodies[0]
            try:
                return parse_html("<html><body><article>" + str(body) + "</article></body></html>", base_url=base_url)
            except ValueError:
                pass  # Preserve ordinary extraction for unusual or short stories.
        return parse_html(raw, base_url=base_url)


class RegisterDownloader(Downloader):
    def accept_url(self, url):
        path = urlsplit(url).path.rstrip("/")
        return not re.search(r"/(?:sponsored|partner-content)-[^/]+(?:/[0-9]+)?$", path, re.IGNORECASE)

    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, fallback_selector="main article .bodytext", base_url=base_url)


class GuardianDownloader(Downloader):
    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, lead_figure_selector='[data-gu-name="media"] figure',
                          base_url=base_url)


class WiredDownloader(Downloader):
    def accept_url(self, url):
        path = urlsplit(url).path.rstrip("/")
        return not re.search(r"-(?:coupons?|(?:promo|coupon|discount)-codes?)$", path, re.IGNORECASE)

    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, lead_figure_selector='[data-testid="ContentHeaderLeadAsset"]',
                          inline_figure_selector=".article__body figure.asset-embed",
                          base_url=base_url)


class ArsTechnicaDownloader(Downloader):
    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, ars_figures=True, base_url=base_url)


class StructuredContentDownloader(Downloader):
    """Opt-in to structured content when a complete supported entity exists."""
    def parse_html(self, raw, *, base_url=None):
        cooked = structured_content.render_recipe(raw, base_url)
        if cooked is not None:
            return cooked_fields(cooked)
        return super().parse_html(raw, base_url=base_url)


class SmithsonianDownloader(Downloader):
    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, smithsonian_figures=True, base_url=base_url)


class NPRDownloader(Downloader):
    def parse_html(self, raw, *, base_url=None):
        return parse_html(raw, npr_figures=True, base_url=base_url)


class NationalGeographicPhotoDownloader(Downloader):
    """A Photo of the Day carousel represents one selected photograph."""
    def parse_html(self, raw, *, base_url=None):
        soup = BeautifulSoup(raw, "html.parser")
        absolutize_references(soup, base_url)
        galleries = soup.select(".MediaSpotlightGallery")
        metadata = {absolute_reference(tag.get("content", ""), base_url)
                    for tag in soup.select('meta[property="og:image"]')}
        metadata.discard("")
        if len(galleries) != 1 or len(metadata) != 1:
            return super().parse_html(raw, base_url=base_url)
        gallery = galleries[0]
        src = metadata.pop()
        try:
            parts = urlsplit(src)
        except ValueError:
            return super().parse_html(raw, base_url=base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            return super().parse_html(raw, base_url=base_url)
        # The active photo matches the page metadata; other carousel slides
        # may be placeholders or even preloaded full-size neighboring photos.
        matches = gallery.select("img.Gallery__Image[src]")
        matches = [image for image in matches if image["src"] == src]
        if len(matches) != 1:
            return super().parse_html(raw, base_url=base_url)
        image = matches[0]
        cooked = BeautifulSoup("", "html.parser")
        figure = cooked.new_tag("figure")
        figure.append(cooked.new_tag("img", attrs={"src": src, "alt": image.get("alt", "")}))
        credits = gallery.select(".Caption__Credit")
        if len(credits) == 1 and credits[0].get_text(strip=True):
            credit = cooked.new_tag("figcaption")
            credit.string = credits[0].get_text(" ", strip=True)
            figure.append(credit)
        # Preserve the currently displayed title and prose, including links,
        # while ignoring inactive slides and unrelated site navigation.
        titles = gallery.select(".Caption__Title")
        captions = gallery.select(".Caption__Text")
        if len(titles) > 1 or len(captions) > 1:
            return super().parse_html(raw, base_url=base_url)
        if titles and titles[0].get_text(strip=True):
            heading = cooked.new_tag("h2")
            heading.string = titles[0].get_text(" ", strip=True)
            cooked.append(heading)
        cooked.append(figure)
        if captions:
            for node in captions[0].select("script, style, noscript, iframe, button, form, img, svg, [aria-hidden=true]"):
                node.decompose()
            for node in captions[0].find_all(True):
                if node.name not in {"p", "a", "em", "strong", "b", "i", "br", "ul", "ol", "li", "blockquote"}:
                    node.unwrap()
                else:
                    node.attrs = {"href": node["href"]} if node.name == "a" and node.get("href") else {}
            for child in list(captions[0].contents):
                cooked.append(child.extract())
        return cooked_fields(str(cooked))


class XKCDDownloader(Downloader):
    """A numbered comic is an image, not a prose article."""
    def parse_html(self, raw, *, base_url=None):
        soup = BeautifulSoup(raw, "html.parser")
        comics = soup.select("#comic")
        images = comics[0].find_all("img") if len(comics) == 1 else []
        if len(images) != 1:
            raise ValueError("No unambiguous XKCD comic image")
        absolutize_references(soup, base_url)
        image = images[0]
        src = image.get("src", "")
        parts = urlsplit(src)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            raise ValueError("Invalid XKCD comic image URL")
        # Reconstruct just the comic; the title attribute contains its second
        # joke and should remain readable on devices without a hover gesture.
        body = BeautifulSoup("", "html.parser")
        figure = body.new_tag("figure")
        figure.append(body.new_tag("img", attrs={"src": src, "alt": image.get("alt", "")}))
        if image.get("title", "").strip():
            caption = body.new_tag("figcaption")
            caption.string = image["title"]
            figure.append(caption)
        body.append(figure)
        return cooked_fields(str(body))


def youtube_video_id(url):
    """Recognize video URLs, not arbitrary YouTube pages or lookalike hosts."""
    p = urlsplit(url)
    host = p.hostname or ""
    parts = p.path.strip("/").split("/")
    if host in ("youtu.be", "www.youtu.be"):
        video = parts[0] if len(parts) == 1 else ""
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        if p.path == "/watch":
            video = parse_qs(p.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in ("shorts", "live", "embed"):
            video = parts[1]
        else:
            return None
    else:
        return None
    return video if re.fullmatch(r"[A-Za-z0-9_-]{11}", video) else None


class YouTubeDownloader(Downloader):
    """Video entries use feed metadata, never the full player webpage."""
    def fields(self, article):
        video = youtube_video_id(article["url"])
        thumbnail = f"https://i.ytimg.com/vi/{video}/hqdefault.jpg"
        # Feed summaries may contain HTML. Keep only text and line breaks.
        # RSS descriptions can legitimately consist of just a URL.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", MarkupResemblesLocatorWarning)
            soup = BeautifulSoup(article.get("summary") or "", "html.parser")
        for node in soup.select("script, style, iframe"):
            node.decompose()
        description = soup.get_text("\n", strip=True)
        from html import escape
        body = f'<figure><img src="{thumbnail}" alt="Video thumbnail"></figure>'
        body += "".join(f"<p>{escape(line)}</p>" for line in description.splitlines() if line.strip())
        return {"thumbnail": thumbnail, "cooked": body,
                "markdown": markdownify(body, heading_style="ATX").strip(),
                "download.status": "succeeded", "download.completed": now(),
                "download.final_url": article["url"], "download.content_type": "application/rss+xml",
                "download.error": None, "parse.status": "succeeded", "parse.completed": now()}


def store_youtube(db, article, guard):
    fields = YouTubeDownloader().fields(article)
    # Reindex, reparse and compaction refresh metadata for existing videos.
    if article.get("download", {}).get("status") == "succeeded":
        fields.pop("download.completed")
    elif article.get("first_downloaded") is None:
        fields["first_downloaded"] = fields["download.completed"]
    result = db.articles.update_one(guard, {"$set": fields, "$unset": {
        "raw_html": "", "raw_html_encoding": "", "download.token": "", "download.lease_until": "",
        "download.next_attempt": "", "parse.error": "", "parse.html": "", "parse.text": ""}})
    if result.matched_count:
        ReadState(db).allocate_article(article["_id"])
    return result


def downloader_for(url):
    host = urlsplit(url).hostname
    if youtube_video_id(url):
        return YouTubeDownloader()
    if host in ('f1technical.net', 'www.f1technical.net') or (
            host and host.endswith(('.ft.com', '.economist.com')) and urlsplit(url).scheme == 'https'):
        return DefaultCurlDownloader()
    if host in LWN_HOSTS:
        return LWNDownloader()
    if host in BROWSER_HOSTS:
        return BrowserDownloader()
    if host in BBC_HOSTS:
        return BBCDownloader()
    if host == "slashdot.org" or (host and host.endswith(".slashdot.org")):
        return SlashdotDownloader()
    if host in ("theguardian.com", "www.theguardian.com"):
        return GuardianDownloader()
    if host in ("wired.com", "www.wired.com"):
        return WiredDownloader()
    if host in ("arstechnica.com", "www.arstechnica.com"):
        return ArsTechnicaDownloader()
    if host in ("epicurious.com", "www.epicurious.com"):
        return StructuredContentDownloader()
    if host in ("npr.org", "www.npr.org"):
        return NPRDownloader()
    if host in ("smithsonianmag.com", "www.smithsonianmag.com"):
        return SmithsonianDownloader()
    if host in ("nationalgeographic.com", "www.nationalgeographic.com") and re.fullmatch(
            r"/photo-of-the-day/photo/[^/]+/?", urlsplit(url).path):
        return NationalGeographicPhotoDownloader()
    if host in ("xkcd.com", "www.xkcd.com") and re.fullmatch(r"/[0-9]+/?", urlsplit(url).path):
        return XKCDDownloader()
    if host in ("bloomberg.com", "www.bloomberg.com"):
        return BloombergDownloader()
    if host in ("theregister.com", "www.theregister.com", "theregister.co.uk", "www.theregister.co.uk"):
        return RegisterDownloader()
    return Downloader()



def ensure_indexes(db):
    db.articles.create_index("url", unique=True)
    db.articles.create_index([("download.status", 1), ("download.next_attempt", 1), ("inserted", 1)])
    db.articles.create_index([("redownload.status", 1), ("redownload.next_attempt", 1), ("inserted", 1)],
                             partialFilterExpression={"redownload.status": {"$exists": True}})
    db.articles.create_index([("sources", 1), ("inserted", -1)])
    db.sites.create_index("next_allowed")


class RSSPolicy:
    """Exact-host, exact-term exclusions for metadata supplied by RSS/Atom."""
    def __init__(self, path=None):
        config = json.loads(Path(path or Path(__file__).parent / "metadata" / "sites.json").read_text())
        self.hosts = {}
        for group in config.get("rss_filters", {}).values():
            rules = {}
            for key in ("tags", "keywords"):
                values = group.get("exclude_" + key, [])
                if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                    raise ValueError("Invalid RSS exclusion list: " + key)
                rules[key] = {v.strip().casefold() for v in values}
            for host in group["hostnames"]:
                host = host.lower().rstrip(".")
                if host in self.hosts:
                    raise ValueError("Duplicate hostname in RSS filters")
                self.hosts[host] = rules

    def exclusion(self, url, record):
        rules = self.hosts.get(urlsplit(url).hostname)
        if rules is not None:
            for key, excluded in rules.items():
                for term in record.get("rss_" + key, []):
                    if isinstance(term, str) and term.strip().casefold() in excluded:
                        return f"{key}: {term.strip()}"
        return None


def index_entries(source, db=None, *, dry_run=False):
    if not dry_run:
        if db is None:
            import deck
            db = deck.get_database()
        if type(source.id) is not int and db.schema.find_one({"_id": "numeric_catalog"}):
            raise RuntimeError("Indexing requires a configured numeric source ID")
        ensure_indexes(db)
    count = 0
    rss_policy = RSSPolicy()
    for entry in source.entries:
        record = entry.json()
        try:
            url = normalize_url(record.pop("url", None), source.urls[0])
        except ValueError:
            continue
        if not downloader_for(url).accept_url(url):
            continue
        reason = rss_policy.exclusion(url, record)
        if reason:
            print(f"FILTER {source.name} {url} ({reason})")
            continue
        stamp = now()
        # Keep provider data nested; never let it overwrite queue state.
        metadata = {k: v for k, v in record.items() if k not in ("title", "summary", "time")}
        fields = {k: record[k] for k in ("title", "summary", "time") if record.get(k) is not None}
        fields.update(last_seen=stamp, source_metadata=metadata)
        insert = {"inserted": stamp, "download": {"status": "pending", "attempts": 0,
                    "next_attempt": stamp}, "parse": {"status": "pending"}}
        if urlsplit(url).path.lower().endswith(".torrent") or urlsplit(url).hostname == "mega.nz":
            insert["download"].update(status="failed", error="Non-article media link")
            insert["parse"]["status"] = "skipped"
        if "time" not in fields:
            insert["time"] = stamp
        if not dry_run:
            update = {"$set": fields, "$setOnInsert": insert, "$addToSet": {"sources": source.id}}
            try:
                db.articles.update_one({"url": url}, update, upsert=True)
            except DuplicateKeyError:
                db.articles.update_one({"url": url}, update)
            if youtube_video_id(url):
                article = db.articles.find_one({"url": url}, {"url": 1, "summary": 1, "download": 1, "first_downloaded": 1})
                if article:
                    store_youtube(db, article, {"_id": article["_id"], "download": article["download"],
                        "summary": article.get("summary")})
        count += 1
        print(f"{'PREVIEW' if dry_run else 'INDEX'} {source.name} {url}")
    if not dry_run:
        ReadState(db).allocate_pending({source.id})
    return count


class SitePolicy:
    def __init__(self, path=None):
        path = Path(path or Path(__file__).parent / "metadata" / "sites.json")
        config = json.loads(path.read_text())
        self.default = float(config["default_delay_seconds"])
        self.groups = {}
        if not 0 <= self.default <= 3600:
            raise ValueError("Invalid site delay")
        for name, group in config["groups"].items():
            delay = float(group.get("delay_seconds", self.default))
            if not 0 <= delay <= 3600:
                raise ValueError("Invalid site delay")
            for host in group["hostnames"]:
                host = host.lower().rstrip(".")
                if host in self.groups:
                    raise ValueError("Duplicate hostname in groups")
                self.groups[host] = ("group:" + name, delay)

    def resolve(self, url):
        host = urlsplit(url).hostname
        return self.groups.get(host, ("host:" + host, self.default))


def eligible(stamp, sources=None):
    query = {"$or": [
        {"download.status": {"$in": ["pending", "retry"]}, "download.next_attempt": {"$lte": stamp}},
        {"download.status": "downloading", "download.lease_until": {"$lte": stamp}}
    ]}
    if sources:
        query["sources"] = {"$in": sources}
    return query


def redownload_eligible(stamp, sources=None):
    """A separate queue keeps the last-good download visible during refresh."""
    query = {"download.status": "succeeded", "$or": [
        {"redownload.status": {"$in": ["pending", "retry"]}, "redownload.next_attempt": {"$lte": stamp}},
        {"redownload.status": "downloading", "redownload.lease_until": {"$lte": stamp}}]}
    if sources:
        query["sources"] = {"$in": sources}
    return query


def claim_redownload(db, candidate, stamp, token):
    return db.articles.find_one_and_update(
        {"_id": candidate["_id"], **redownload_eligible(stamp), "redownload.attempts": {"$lt": MAX_ATTEMPTS}},
        {"$set": {"redownload.status": "downloading", "redownload.token": token,
                  "redownload.lease_until": stamp + LEASE, "redownload.last_attempt": stamp},
         "$inc": {"redownload.attempts": 1}}, return_document=ReturnDocument.AFTER)


def finish_redownload(db, article, token, fields, *, success=False, youtube=False):
    guard = {"_id": article["_id"], "download.status": "succeeded",
             "redownload.status": "downloading", "redownload.token": token}
    if success:
        # Replace raw and derived content in one fenced operation, only after
        # both the fetch and extraction succeeded. Never touch user state.
        fields.update({"download.attempts": article["redownload"]["attempts"],
                       "download.last_attempt": article["redownload"]["last_attempt"]})
        unset = {"redownload": "", "download.next_attempt": "", "download.token": "",
                 "download.lease_until": "", "parse.error": "", "parse.html": "", "parse.text": ""}
        if youtube:
            unset.update(raw_html="", raw_html_encoding="")
    else:
        unset = {"redownload.token": "", "redownload.lease_until": ""}
        if fields.get("redownload.status") == "failed":
            unset["redownload.next_attempt"] = ""
            fields.pop("redownload.next_attempt", None)
    return db.articles.update_one(guard, {"$set": fields, "$unset": unset})


def acquire_site(db, key, stamp, token):
    try:
        db.sites.update_one({"_id": key}, {"$setOnInsert": {"next_allowed": EPOCH,
                            "lease_until": EPOCH}}, upsert=True)
    except DuplicateKeyError:
        pass
    return db.sites.find_one_and_update(
        {"_id": key, "next_allowed": {"$lte": stamp}, "lease_until": {"$lte": stamp}},
        {"$set": {"token": token, "lease_until": stamp + LEASE}},
        return_document=ReturnDocument.AFTER)


def release_site(db, key, token, delay):
    stamp = now()
    db.sites.update_one({"_id": key, "token": token}, {"$set": {
        "next_allowed": stamp + timedelta(seconds=delay), "lease_until": stamp},
        "$unset": {"token": ""}})


def record_request(db, key, token):
    result = db.sites.update_one({"_id": key, "token": token, "lease_until": {"$gt": now()}},
        {"$set": {"last_request": now()}, "$inc": {"request_count": 1}})
    if not result.matched_count:
        raise FetchFailure("Site lease lost")


def claim(db, candidate, stamp, token):
    return db.articles.find_one_and_update(
        {"_id": candidate["_id"], **eligible(stamp), "download.attempts": {"$lt": MAX_ATTEMPTS}},
        {"$set": {"download.status": "downloading", "download.token": token,
                  "download.lease_until": stamp + LEASE, "download.last_attempt": stamp},
         "$inc": {"download.attempts": 1}}, return_document=ReturnDocument.AFTER)


def finish(db, article, token, fields):
    if fields.get("download.status") == "succeeded" and article.get("first_downloaded") is None:
        fields = {**fields, "first_downloaded": fields.get("download.completed") or now()}
    unset = {"download.token": "", "download.lease_until": ""}
    if fields.get("download.status") in ("succeeded", "failed"):
        unset["download.next_attempt"] = ""
        fields = {k: v for k, v in fields.items() if k != "download.next_attempt"}
    result = db.articles.update_one({"_id": article["_id"], "download.token": token,
                                    "download.status": "downloading"},
        {"$set": fields, "$unset": unset})
    if result.matched_count and fields.get("download.status") == "succeeded":
        ReadState(db).allocate_article(article["_id"])
    return result


class FetchFailure(Exception):
    def __init__(self, reason, *, permanent=False, delay=0):
        super().__init__(reason)
        self.permanent = permanent
        self.delay = delay


def retry_delay(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, (parsedate_to_datetime(value) - now()).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


def fetch(url, session, deadline):
    with session.get(url, headers=HEADERS, timeout=(10, 15), stream=True,
                     allow_redirects=False) as response:
        status = response.status_code
        if 300 <= status < 400 and response.headers.get("Location"):
            return None, normalize_url(response.headers["Location"], url), None
        if not 200 <= status < 300:
            raise FetchFailure(f"HTTP {status}", permanent=400 <= status < 500 and
                               status not in (408, 425, 429), delay=retry_delay(response.headers.get("Retry-After")))
        media = response.headers.get("Content-Type", "").split(";")[0].lower().strip()
        if media not in ("text/html", "application/xhtml+xml"):
            raise FetchFailure("Non-HTML content: " + media, permanent=True)
        raw = bytearray()
        for chunk in response.iter_content(65536):
            raw.extend(chunk)
            if len(raw) > MAX_BYTES:
                raise FetchFailure("HTML exceeds size limit", permanent=True)
            if time.monotonic() > deadline:
                raise FetchFailure("Download deadline exceeded")
        return bytes(raw), None, media


def fetch_curl(url, deadline, *, user_agent=HEADERS['User-Agent']):
    """Fetch one HTTP hop using standard curl, without following redirects."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchFailure("Download deadline exceeded")
    with tempfile.TemporaryDirectory() as directory:
        body = Path(directory) / "body"
        headers = Path(directory) / "headers"
        argv = ["curl", "--disable", "--silent", "--show-error",
                 "--proto", "=http,https", "--connect-timeout", "10",
                 "--max-time", str(remaining), "--max-filesize", str(MAX_BYTES),
                 *(["--user-agent", user_agent] if user_agent is not None else []),
                 "--dump-header", str(headers), "--output", str(body),
                 "--write-out", "%{http_code}", "--", url]
        try:
            result = subprocess.run(argv, capture_output=True, timeout=remaining + 1, check=False)
        except FileNotFoundError:
            report_command_failure(argv, directory)
            raise FetchFailure("curl executable not found on PATH")
        except subprocess.TimeoutExpired as exc:
            report_command_failure(argv, directory, exc.stderr)
            raise FetchFailure("Download deadline exceeded")
        if result.returncode:
            report_command_failure(argv, directory, result.stderr)
            if result.returncode == 63:
                raise FetchFailure("HTML exceeds size limit", permanent=True)
            raise FetchFailure(f"curl exit {result.returncode}")
        status = int(result.stdout)
        # The final header block excludes interim and proxy CONNECT responses.
        blocks = headers.read_bytes().replace(b"\r\n", b"\n").strip().split(b"\n\n")
        from email.parser import BytesParser
        response_headers = BytesParser().parsebytes(blocks[-1].partition(b"\n")[2])
        if 300 <= status < 400 and response_headers.get("Location"):
            return None, normalize_url(response_headers["Location"], url), None
        if not 200 <= status < 300:
            report_command_failure(argv, directory, result.stderr)
            raise FetchFailure(f"HTTP {status}", permanent=400 <= status < 500 and
                               status not in (408, 425, 429),
                               delay=retry_delay(response_headers.get("Retry-After")))
        media = response_headers.get("Content-Type", "").split(";")[0].lower().strip()
        if media not in ("text/html", "application/xhtml+xml"):
            raise FetchFailure("Non-HTML content: " + media, permanent=True)
        with body.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise FetchFailure("HTML exceeds size limit", permanent=True)
        return raw, None, media


RELATED_HEADINGS = {
    "related topics", "related articles", "related stories", "related news",
    "recommended reading", "more on this story", "you may also like",
    "further reading", "related coverage", "recommended for you", "you might also like",
    "you may also be interested in",
}


RELATED_PREFIXES = ("more from ", "more on ", "read more about ",
                    "read more from ", "also of interest ")


def remove_related_sections(cooked):
    """Remove recognizable trailing recommendation lists, not ordinary prose."""
    soup = BeautifulSoup(cooked, "html.parser")
    # Explicitly promotional image alt text is stronger evidence than image
    # dimensions or publisher-specific CSS. Only remove terminal banners.
    changed = False
    for container in [soup.body or soup]:
        while True:
            blocks = container.find_all(recursive=False)
            if len(blocks) < 2:
                break
            last = blocks[-1]
            banner = last
            # A newsletter signup paragraph may follow its banner.
            signup = False
            if last.name == "p" and any(
                "sign up" in a.get_text(" ", strip=True).casefold()
                and "newsletter" in a.get_text(" ", strip=True).casefold()
                for a in last.find_all("a")
            ):
                banner = blocks[-2]
                signup = True
            if banner.name not in ("img", "graphic"):
                break
            alt = " ".join(banner.get("alt", "").casefold().split())
            if not ("promotional banner" in alt or ("newsletter" in alt and "banner" in alt)):
                break
            previous = banner.find_previous_sibling()
            if not banner.find_previous_sibling(["p", "div", "section", "ul", "ol", "blockquote"]):
                break
            if signup:
                last.decompose()
            banner.decompose()
            if previous and previous.name in ("h2", "h3", "h4", "h5", "h6"):
                label = " ".join(previous.get_text(" ", strip=True).casefold().split()).rstrip(":")
                if label in RELATED_HEADINGS or label.startswith(RELATED_PREFIXES):
                    previous.decompose()
            changed = True
    for heading in soup.find_all(["h2", "h3", "h4", "h5", "h6"]):
        label = " ".join(heading.get_text(" ", strip=True).casefold().split()).rstrip(":")
        if label not in RELATED_HEADINGS and not label.startswith(RELATED_PREFIXES):
            continue
        # Only trim an end section with list/image/link content; preserve prose
        # and any subsequent substantive section.
        siblings = list(heading.find_next_siblings())
        if not siblings or not heading.find_previous_sibling(["p", "div", "section", "ul", "ol", "blockquote"]):
            continue
        def recommendation(node):
            if node.name in ("img", "graphic"):
                return True
            if node.name in ("ul", "ol"):
                # Prefix headings can be genuine prose/list sections. Require
                # link or image evidence, not merely a list of facts.
                return bool(node.find(["a", "img", "graphic"]))
            if node.name in ("p", "div", "section"):
                links = node.find_all("a")
                return bool(links) and not any(
                    text.strip() for text in node.find_all(string=True)
                    if not text.find_parent("a"))
            return False
        if not all(recommendation(node) for node in siblings):
            continue
        for node in siblings:
            node.decompose()
        heading.decompose()
        return str(soup)
    return str(soup) if changed else cooked


def primary_article(soup):
    """Select a single semantic article, never guess between peer stories."""
    mains = soup.find_all("main")
    if len(mains) != 1:
        return None
    main = mains[0]
    candidates = [node for node in main.find_all("article")
                  if node.find_parent("article") is None]
    if len(candidates) > 1:
        headings = main.find_all("h1")
        if len(headings) != 1:
            return None
        candidates = [node for node in candidates if any(child is headings[0] for child in node.descendants)]
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    # Avoid selecting a teaser or a navigation card instead of full prose.
    paragraphs = [p.get_text(" ", strip=True) for p in candidate.find_all("p")
                  if p.find_parent("article") is candidate]
    if sum(len(p) for p in paragraphs) < 200:
        # Image-led articles may have little or no prose. Require a unique
        # headline plus an unambiguous standalone lead, not an image-only teaser.
        if len(candidate.find_all("h1")) != 1 or generic_lead_figure(candidate) is None:
            return None
    return candidate


# Only phrasing elements are suitable inside a paragraph. Unknown or block
# descendants are left untouched rather than risking invalid nesting.
INLINE_TAGS = set("a abbr b bdi bdo br cite code del dfn em i img ins kbd mark q ruby rp rt s samp small span strong sub sup time u var wbr".split())


def normalize_paragraphs(soup):
    """Wrap inline-only div.p contents in a semantic paragraph."""
    for node in soup.select("div.p"):
        if not node.get_text(strip=True) or any(
                child.name not in INLINE_TAGS for child in node.find_all(True)):
            continue
        paragraph = soup.new_tag("p")
        for child in list(node.contents):
            paragraph.append(child.extract())
        node.append(paragraph)


def normalize_mixed_paragraphs(soup):
    """Wrap prose runs between block siblings without splitting inline markup.

    Legacy pages often start a paragraph directly in a div/main after a
    byline, then use explicit p tags for subsequent paragraphs. Trafilatura
    can drop the leading text and extract each loose link as a new paragraph.
    """
    containers = {"body", "main", "article", "section", "div", "blockquote", "center"}
    phrasing = INLINE_TAGS | {"font", "tt"}
    blocks = containers | set("p h1 h2 h3 h4 h5 h6 ul ol dl pre hr table figure header address".split())
    for node in soup.find_all(list(containers)):
        if node.find_parent(["p", "pre", "code", "table", "a", "span", "label", "nav", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6"]):
            continue
        children = list(node.contents)
        if not any(isinstance(child, Tag) and child.name in blocks for child in children):
            continue
        run = []

        def wrap():
            # Require actual unwrapped text, not just a group of links,
            # icons, images, whitespace or comments.
            if not any(isinstance(child, NavigableString) and
                       not isinstance(child, Comment) and child.strip()
                       for child in run):
                return
            paragraph = soup.new_tag("p")
            run[0].insert_before(paragraph)
            for child in run:
                paragraph.append(child.extract())

        for child in children:
            if isinstance(child, NavigableString) or (
                    isinstance(child, Tag) and child.name in phrasing and
                    all(descendant.name in phrasing for descendant in child.find_all(True))):
                run.append(child)
            else:
                wrap()
                run = []
        wrap()


def normalize_break_paragraphs(soup):
    """Turn legacy double-BR paragraph separators into semantic paragraphs."""
    containers = {"body", "main", "article", "section", "div", "td", "blockquote", "font", "center"}
    phrasing = INLINE_TAGS | {"font"}
    for node in soup.find_all(list(containers)):
        # Never introduce block paragraphs inside inline formatting or existing
        # paragraphs, and do not touch containers with structural descendants.
        if node.find_parent(["p", "pre", "code", "a", "span", "label", "h1", "h2", "h3", "h4", "h5", "h6"]):
            continue
        if node.name == "font" and (not isinstance(node.parent, Tag) or node.parent.name not in containers - {"font"}):
            continue
        if any(child.name not in phrasing for child in node.find_all(True)):
            continue
        children = list(node.contents)
        groups, group = [], []
        i = 0
        while i < len(children):
            child = children[i]
            if isinstance(child, Tag) and child.name == "br":
                j = i + 1
                while j < len(children) and isinstance(children[j], NavigableString) and not children[j].strip():
                    j += 1
                if j < len(children) and isinstance(children[j], Tag) and children[j].name == "br":
                    groups.append(group)
                    group = []
                    i = j + 1
                    # Consume additional adjacent breaks, but preserve the
                    # whitespace before the next real content node.
                    while i < len(children):
                        j = i
                        while j < len(children) and isinstance(children[j], NavigableString) and not children[j].strip():
                            j += 1
                        if j >= len(children) or not isinstance(children[j], Tag) or children[j].name != "br":
                            break
                        i = j + 1
                    continue
            group.append(child)
            i += 1
        groups.append(group)

        def has_text(group):
            return any((child.get_text(strip=True) if isinstance(child, Tag) else str(child).strip())
                       for child in group)

        # At least two prose runs distinguish paragraph separators from
        # decorative leading or trailing breaks.
        if sum(has_text(group) for group in groups) < 2:
            continue
        for child in children:
            child.extract()
        if node.name == "font":
            node.name = "div"
        for group in groups:
            if not has_text(group) and not any(isinstance(child, Tag) and
                    (child.name == "img" or child.find("img")) for child in group):
                continue
            paragraph = soup.new_tag("p")
            for child in group:
                paragraph.append(child)
            node.append(paragraph)


def absolute_reference(value, base_url):
    """Resolve references without stripping queries, fragments or CDN signatures."""
    if not isinstance(value, str) or not value.strip():
        return value
    try:
        return urljoin(base_url, value.strip())
    except ValueError:
        return value


def srcset_candidates(value):
    # Srcset URLs run to whitespace (commas can occur inside URLs, especially
    # data URLs). Trailing commas terminate a candidate; descriptors run to
    # the next separator. Preserve descriptors and existing separators.
    i, spans = 0, []
    while i < len(value):
        while i < len(value) and (value[i].isspace() or value[i] == ","):
            i += 1
        start = i
        while i < len(value) and not value[i].isspace():
            i += 1
        end = i
        while end > start and value[end - 1] == ",":
            end -= 1
        if end != i:
            if end > start:
                spans.append((start, end, i))
            continue
        depth = 0
        while i < len(value):
            char = value[i]
            if char == "," and not depth:
                i += 1
                break
            if char == "(":
                depth += 1
            elif char == ")" and depth:
                depth -= 1
            i += 1
        if end > start:
            spans.append((start, end, i))
    return spans


def absolutize_srcset(value, base_url):
    for start, end, _ in reversed(srcset_candidates(value)):
        value = value[:start] + absolute_reference(value[start:end], base_url) + value[end:]
    return value


def absolutize_references(soup, base_url):
    if not base_url:
        return
    base = soup.find("base", href=True)
    if base:
        candidate = absolute_reference(base["href"], base_url)
        try:
            parts = urlsplit(candidate)
            if parts.scheme in ("http", "https") and parts.hostname:
                base_url = candidate
        except ValueError:
            pass
    for node in soup.find_all(True):
        if node.name == "base":
            continue
        for attr in ("href", "src", "poster", "cite", "longdesc", "data-src",
                     "data-original", "data-lazy-src", "data-href", "action", "formaction", "background", "xlink:href"):
            if attr in node.attrs:
                node[attr] = absolute_reference(node[attr], base_url)
        for attr in ("srcset", "data-srcset", "imagesrcset"):
            if isinstance(node.get(attr), str):
                node[attr] = absolutize_srcset(node[attr], base_url)


def normalize_image_tables(soup):
    """Convert only unambiguous two-row image/caption layout tables."""
    for table in soup.find_all("table"):
        if table.find(["table", "th", "thead", "tfoot", "caption"]):
            continue
        rows = table.find_all("tr")
        if len(rows) != 2:
            continue
        cells = [row.find_all("td", recursive=False) for row in rows]
        if any(len(row) != 1 for row in cells):
            continue
        image_cell, caption_cell = (row[0] for row in cells)
        if any(cell.has_attr("rowspan") or cell.has_attr("colspan") for cell in (image_cell, caption_cell)):
            continue
        images = image_cell.find_all("img")
        if len(images) != 1 or not images[0].get("src") or image_cell.get_text(strip=True):
            continue
        if not caption_cell.get_text(strip=True) or caption_cell.find(["img", "video", "audio", "svg"]):
            continue
        if any(tag.name not in INLINE_TAGS | {"div", "p", "center"} for tag in table.find_all(True)
               if tag not in [*rows, image_cell, caption_cell] and tag.name != "tbody"):
            continue
        image = images[0]
        link = image.find_parent("a")
        figure = soup.new_tag("figure")
        # A link to the identical image is just a zoom wrapper. Preserve
        # links to different destinations, including higher-resolution images.
        if link and link.get("href") and link["href"] != image["src"]:
            figure.append(link.extract())
        else:
            figure.append(image.extract())
        caption = soup.new_tag("figcaption")
        for child in list(caption_cell.contents):
            caption.append(child.extract())
        figure.append(caption)
        table.replace_with(figure)


def external_image_url(value):
    """Accept HTTP(S) and relative image references, not embedded payloads."""
    value = (value or "").strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return bool(value and not value.startswith("#") and
                parts.scheme in ("", "http", "https") and
                (not parts.scheme or parts.hostname))


def srcset_image(value):
    """Choose the largest candidate of one descriptor family, without guessing media."""
    candidates = []
    for start, end, stop in srcset_candidates(value):
        url = value[start:end]
        descriptor = value[end:stop].strip().rstrip(",").strip()
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(w|x)", descriptor or "1x")
        if external_image_url(url) and match:
            candidates.append((float(match[1]), match[2], url))
    if not candidates or len({entry[1] for entry in candidates}) != 1:
        return None
    return max(candidates, key=lambda entry: entry[0])[2]


def datawrapper_chart_url(value):
    """Recognize public Datawrapper chart URLs, not arbitrary iframe sources."""
    try:
        parts = urlsplit(value or "")
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.netloc != "datawrapper.dwcdn.net"
            or parts.query or parts.fragment):
        return None
    match = re.fullmatch(r"/([A-Za-z0-9]{5})/([1-9][0-9]*)/?", parts.path)
    if not match:
        return None
    chart, version = match.groups()
    return f"https://datawrapper.dwcdn.net/{chart}/plain-s.png?v={version}"


def normalize_chart_embeds(soup, base_url):
    """Convert supported interactive charts to linked static images in place."""
    for frame in soup.find_all("iframe"):
        # Avoid restoring hidden, navigation, advertising or unrelated embeds.
        if (frame.get("aria-hidden") == "true" or frame.has_attr("hidden")
                or frame.find_parent(["nav", "footer", "aside", "noscript", "form"])
                or any(parent.get("aria-hidden") == "true" or parent.has_attr("hidden")
                       for parent in frame.parents if isinstance(parent, Tag))):
            continue
        url = absolute_reference(frame.get("src", ""), base_url)
        image = datawrapper_chart_url(url)
        if not image:
            continue
        label = frame.get("title") or frame.get("aria-label") or "Datawrapper chart"
        paragraph = soup.new_tag("p")
        link = soup.new_tag("a", href=url)
        link.append(soup.new_tag("img", src=image, alt=label))
        paragraph.append(link)
        frame.replace_with(paragraph)


def is_static_chart_image(src):
    try:
        parts = urlsplit(src or "")
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc == "datawrapper.dwcdn.net"
            and bool(re.fullmatch(r"/[A-Za-z0-9]{5}/plain-s\.png", parts.path))
            and bool(re.fullmatch(r"v=[1-9][0-9]*", parts.query)))


def normalize_lazy_images(soup):
    """Expose a real source in markup for extractors that only understand img src."""
    for img in soup.find_all("img"):
        if external_image_url(img.get("src")):
            continue
        for attr in ("data-src", "data-lazy-src", "data-original"):
            value = (img.get(attr) or "").strip()
            if external_image_url(value):
                img["src"] = value
                if img.get("data-srcset"):
                    img["srcset"] = img["data-srcset"]
                break
        else:
            for attr in ("srcset", "data-srcset"):
                value = srcset_image(img.get(attr) or "")
                if value:
                    img["src"] = value
                    break
            else:
                picture = img.parent
                if picture and picture.name == "picture" and len(picture.find_all("img")) == 1:
                    # Multiple media/format-specific sources may depict different
                    # content. Use only a single unconditional source.
                    sources = picture.find_all("source", recursive=False)
                    if len(sources) == 1 and not sources[0].get("media"):
                        source = sources[0]
                        value = srcset_image(source.get("srcset") or source.get("data-srcset") or "")
                        if value:
                            img["src"] = value


# Do not erase author-supplied semantic or boilerplate class/id signals used
# by general extractors. Only transparent, structural layout classes qualify.
LAYOUT_CLASS = re.compile(r"(?:row|col(?:-(?:xs|sm|md|lg|xl|xxl|[0-9]+|auto))*(?:-[0-9]+)?|"
                          r"grid|grid-row|grid-column|column|columns|container|container-fluid|"
                          r"layout|wrapper|flex|flex-row|flex-col)")
LAYOUT_BLOCKS = set("p h1 h2 h3 h4 h5 h6 figure blockquote pre ul ol dl table hr".split())


def layout_children(node):
    return [child for child in node.contents if not isinstance(child, Comment)
            and (isinstance(child, Tag) or child.strip())]


def normalize_article_layout(article):
    """Flatten transparent layout wrappers without selecting or dropping content.

    Only work inside an already identified article/landmark, never inside
    captions, tables, headers, side stories or nested semantic components.
    Unrecognized wrappers remain available as evidence for Readability.
    """
    parents = {"div", "section", "article", "main", "center"}
    for node in reversed(article.find_all(["div", "center", "table"])):
        if node.parent is None:
            continue
        ancestors = list(node.parents)
        if not any(parent is article for parent in ancestors):
            continue
        ancestors = ancestors[:next(i for i, parent in enumerate(ancestors) if parent is article)]
        if any(parent.name not in parents or parent.name == "article" for parent in ancestors):
            continue
        if node.name == "table":
            # Legacy explicitly presentational, single-cell tables only.
            if node.get("role") not in ("presentation", "none") or node.find(["table", "th", "caption", "thead", "tfoot"]):
                continue
            rows = node.find_all("tr")
            cells = rows[0].find_all("td", recursive=False) if len(rows) == 1 else []
            if len(cells) != 1 or cells[0].has_attr("rowspan") or cells[0].has_attr("colspan"):
                continue
            # Require an exact structural chain and no attributes that
            # might identify hidden content, fragment targets or data cells.
            chain = [node, *rows, *cells, *node.find_all("tbody", recursive=False)]
            if any(set(part.attrs) - {"role", "align", "width", "height", "border",
                                      "cellpadding", "cellspacing", "valign"} for part in chain):
                continue
            if any(any(not isinstance(child, Tag) or child.name not in {"tbody", "tr", "td"}
                       for child in layout_children(part)) for part in chain if part is not cells[0]):
                continue
            children = layout_children(cells[0])
            if children and all(isinstance(child, Tag) and child.name in LAYOUT_BLOCKS for child in children):
                for child in list(cells[0].contents):
                    node.insert_before(child.extract())
                node.decompose()
            continue
        if set(node.attrs) - {"class", "align"}:
            continue
        if any(not LAYOUT_CLASS.fullmatch(cls) for cls in node.get("class", [])):
            continue
        children = layout_children(node)
        if children and all(isinstance(child, Tag) and child.name in LAYOUT_BLOCKS for child in children):
            node.unwrap()


def layout_scope(soup):
    """Normalize unambiguous landmarks even in older pages without main/article pairs."""
    articles = soup.find_all("article")
    mains = soup.find_all("main")
    if len(articles) == 1:
        scope = articles[0]
    elif not articles and len(mains) == 1:
        scope = mains[0]
    else:
        return None
    if len(scope.find_all("h1")) != 1 or sum(len(p.get_text(" ", strip=True)) for p in scope.find_all("p")) < 200:
        return None
    return scope


def normalize_featured_image(article):
    """Bring a unique leading article figure into its explicitly marked body."""
    bodies = article.select('[itemprop="articleBody"], .entry-content, .article-body, .post-content')
    if len(bodies) != 1 or bodies[0].parent is not article:
        return
    body = bodies[0]
    figures = [node for node in body.find_previous_siblings("figure")
               if len(node.find_all("img")) == 1 and node.img.get("src")]
    if len(figures) != 1:
        return
    figure = figures[0]
    src = figure.img["src"]
    if src.startswith("data:") or any(img.get("src") == src for img in body.find_all("img")):
        return
    body.insert(0, figure.extract())


def normalize_wrapped_images(article):
    """Expose simple captionless figures as image paragraphs for extraction."""
    for figure in article.find_all("figure"):
        images = figure.find_all("img")
        if len(images) != 1 or figure.get_text(strip=True):
            continue
        image = images[0]
        if not image.get("src"):
            continue
        if any(tag.name not in {"div", "span", "a", "img", "figcaption"}
               for tag in figure.find_all(True)):
            continue
        # Keep an image link, but discard empty layout wrappers that the
        # extractor otherwise treats as boilerplate.
        link = image.find_parent("a")
        content = link if link and figure in link.parents else image
        paragraph = BeautifulSoup("", "html.parser").new_tag("p")
        paragraph.append(content.extract())
        figure.replace_with(paragraph)


def restore_lead_figure(cooked, article, selector):
    """Recover an explicitly identified lead photograph, not arbitrary images."""
    figures = article.select(selector)
    if len(figures) != 1:
        return cooked
    return restore_figure(cooked, figures[0])


def generic_lead_figure(article):
    """Select a unique explicitly marked or direct-child article lead photo."""
    # Condé Nast's shared content-header component (e.g. Epicurious and
    # Wired) places the lead photo inside nested picture/layout wrappers.
    # Limit recovery to a single marked asset in the primary article header.
    assets = [node for node in article.select('header [data-testid="ContentHeaderLeadAsset"]')
              if node.find_parent("article") is article]
    if len(assets) == 1:
        asset = assets[0]
        images = asset.find_all("img")
        if len(images) == 1 and not asset.find(["video", "audio", "svg", "canvas", "iframe"]):
            try:
                parts = urlsplit(images[0].get("src", ""))
            except ValueError:
                parts = None
            if parts and parts.scheme in ("http", "https") and parts.hostname:
                return asset
    first_prose = next((p for p in article.find_all("p")
                        if not p.find_parent(["header", "figure"]) and len(p.get_text(strip=True)) >= 40), None)
    figures = []
    for node in article.descendants:
        if node is first_prose:
            break
        if getattr(node, "name", None) not in ("figure", "img") or node.parent is not article:
            continue
        # Multiple early figures are ambiguous, even if only one is captioned.
        figures.append(node)
    if len(figures) != 1:
        return None
    figure = figures[0]
    if figure.name == "img":
        # Standalone images must carry descriptive alt text and a real source.
        if not figure.get("alt", "").strip() or figure.get("role") in ("presentation", "none"):
            return None
        try:
            parts = urlsplit(figure.get("src", ""))
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        return figure
    captions = figure.find_all("figcaption")
    if (len(figure.find_all("img")) != 1 or len(captions) != 1 or
            not captions[0].get_text(strip=True) or
            figure.get_text(" ", strip=True) != captions[0].get_text(" ", strip=True) or
            figure.find(["video", "audio", "svg", "canvas", "iframe"])):
        return None
    return figure


def metadata_lead_image(soup, base_url):
    """Find a primary article image corroborated by Schema.org and Open Graph.

    Some publishers never put an img in the server-rendered HTML. Do not
    guess from page-wide thumbnails, social metadata alone or publisher logos.
    """
    if not base_url or len(soup.find_all("h1")) != 1:
        return None
    heading = " ".join(soup.h1.get_text(" ", strip=True).split())
    if not heading:
        return None
    target = structured_content.identity(base_url, base_url)
    if not target:
        return None

    def nodes(value, context=False):
        if isinstance(value, list):
            for entry in value:
                yield from nodes(entry, context)
        elif isinstance(value, dict):
            if "@context" in value:
                context = structured_content.schema_context(value["@context"])
            if any(structured_content.schema_type(value, kind, context)
                   for kind in ("Article", "NewsArticle", "BlogPosting")):
                yield value
            for key in ("@graph", "mainEntity"):
                yield from nodes(value.get(key), context)

    matches = {}
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            for node in nodes(json.loads(script.string or script.get_text())):
                ref = node.get("url") or node.get("mainEntityOfPage")
                if (structured_content.identity(ref, base_url) == target and
                        " ".join(structured_content.text_value(node.get("headline")).split()) == heading):
                    matches[json.dumps(node, sort_keys=True)] = node
        except (ValueError, RecursionError):
            continue
    if len(matches) != 1:
        return None
    images = next(iter(matches.values())).get("image")
    if not isinstance(images, list):
        images = [images]

    # Ignore only recognized size/format parameters; image proxies can use
    # other query parameters to identify completely different photographs.
    resize = {"w", "h", "width", "height", "format", "ffmt", "vtcrop"}
    def image_key(value):
        url = structured_content.safe_url(value, base_url)
        if not url or any(c.isspace() or ord(c) < 32 or c == chr(92) for c in url):
            return None
        parts = urlsplit(url)
        if not parts.path or parts.path == "/":
            return None
        query = parse_qs(parts.query, keep_blank_values=True)
        return (parts.netloc, parts.path,
                tuple(sorted((k, tuple(v)) for k, v in query.items() if k not in resize)))

    og = {structured_content.safe_url(tag.get("content"), base_url)
          for tag in soup.select('meta[property="og:image"]')}
    if len(og) != 1:
        return None
    src = next(iter(og))
    key = image_key(src)
    if not key:
        return None
    if not images or any(image_key(image.get("url") or image.get("contentUrl")
                                   if isinstance(image, dict) else image) != key
                         for image in images):
        return None
    return src


def restore_metadata_lead(cooked, src):
    """Only supplement a successful prose extraction with no retained photo."""
    if not src:
        return cooked
    soup = BeautifulSoup(cooked, "html.parser")
    if (any(not is_static_chart_image(img.get("src")) for img in soup.find_all(["img", "graphic"]))
            or len(soup.get_text(" ", strip=True)) < 200):
        return cooked
    figure = soup.new_tag("figure")
    figure.append(soup.new_tag("img", attrs={"src": src, "alt": ""}))
    (soup.body or soup).insert(0, figure)
    return str(soup)


def restore_figure(cooked, figure_node):
    images = [figure_node] if figure_node.name == "img" else figure_node.find_all("img")
    if len(images) != 1:
        return cooked
    image = images[0]
    src = image.get("src", "")
    try:
        parts = urlsplit(src)
    except ValueError:
        return cooked
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return cooked
    soup = BeautifulSoup(cooked, "html.parser")
    # Different responsive variants of the same photograph can have different
    # query parameters. Do not duplicate a photo already retained by extraction.
    for existing in soup.find_all(["img", "graphic"]):
        try:
            other = urlsplit(existing.get("src", ""))
        except ValueError:
            continue
        if (parts.netloc, parts.path) == (other.netloc, other.path):
            return cooked
    figure = soup.new_tag("figure")
    photo = soup.new_tag("img", attrs={"src": src, "alt": image.get("alt", "")})
    figure.append(photo)
    # Publishers may duplicate a caption for desktop/mobile. Retain one copy
    # only when all non-empty captions agree, including the photograph credit.
    captions = {" ".join(c.get_text(" ", strip=True).split())
                for c in figure_node.find_all("figcaption")}
    captions.discard("")
    if len(captions) == 1:
        caption = soup.new_tag("figcaption")
        caption.string = captions.pop()
        figure.append(caption)
    container = soup.body or soup
    container.insert(0, figure)
    return str(soup)


def normalize_inline_figures(article, selector, *, defer_captions=False,
                             caption_selector='figcaption, [data-testid="caption-wrapper"]',
                             source_transform=None):
    """Expose explicitly identified single-photo figures without layout wrappers."""
    soup = BeautifulSoup("", "html.parser")
    deferred = {}
    for figure in article.select(selector):
        images = figure.find_all("img")
        captions = figure.select(caption_selector)
        if len(images) != 1 or len(captions) > 1:
            continue
        image = images[0]
        src = image.get("src", "")
        if not src or src.startswith("data:"):
            continue
        caption = captions[0] if captions else None
        caption_text = caption.get_text(" ", strip=True) if caption else ""
        # Do not flatten a mixed-content figure, video, or gallery.
        if figure.get_text(" ", strip=True) != caption_text or figure.find(["video", "audio", "svg", "canvas", "iframe"]):
            continue
        if source_transform is not None:
            src = source_transform(src)
        paragraph = soup.new_tag("p")
        photo = soup.new_tag("img", attrs={"src": src, "alt": image.get("alt", "")})
        link = image.find_parent("a")
        if link and figure in link.parents and link.get("href"):
            anchor = soup.new_tag("a", href=link["href"])
            anchor.append(photo)
            paragraph.append(anchor)
        else:
            paragraph.append(photo)
        figure.replace_with(paragraph)
        if caption_text:
            if defer_captions:
                deferred[src] = caption_text
            else:
                text = soup.new_tag("p")
                text.string = caption_text
                paragraph.insert_after(text)
    return deferred


def restore_missing_headings(cooked, article):
    """Recover semantic headings only when their following prose survives intact.

    Trafilatura can discard valid article headings even when it keeps the
    following paragraph. Match a unique, substantial paragraph in both trees
    rather than guessing positions or retaining arbitrary page headings.
    """
    if article is None or article.name != "article":
        return cooked
    heading_tags = ["h2", "h3", "h4", "h5", "h6"]
    boundaries = heading_tags + ["h1", "p", "figure", "img", "table", "ul", "ol", "blockquote", "pre", "hr"]

    def label(node):
        return " ".join(node.get_text(" ", strip=True).split())

    def in_article(node):
        return node is not None and node.find_parent("article") is article

    output = BeautifulSoup(cooked, "html.parser")
    source_paragraphs = {}
    target_paragraphs = {}
    for node in article.find_all("p"):
        if in_article(node):
            source_paragraphs.setdefault(label(node), []).append(node)
    for node in output.find_all("p"):
        target_paragraphs.setdefault(label(node), []).append(node)

    headings = [h for h in article.find_all(heading_tags) if in_article(h)]
    counts = {}
    for heading in headings:
        text = label(heading)
        counts[text] = counts.get(text, 0) + 1
    existing = {label(node) for node in output.find_all(heading_tags + ["h1", "p", "li"])}
    changed = False
    for heading in headings:
        text = label(heading)
        if (not text or counts[text] != 1 or text in existing or
                heading.find_parent(["header", "footer", "nav", "aside", "figure", "table", "ul", "ol", "blockquote"]) or
                heading.find(["img", "video", "audio", "svg", "iframe", "a"])):
            continue
        normalized = text.casefold().rstrip(":")
        if normalized in RELATED_HEADINGS or normalized.startswith(RELATED_PREFIXES):
            continue
        following = heading.find_next(boundaries)
        if not in_article(following) or following.name != "p":
            continue
        anchor = label(following)
        if (len(anchor) < 40 or len(source_paragraphs.get(anchor, [])) != 1 or
                len(target_paragraphs.get(anchor, [])) != 1 or
                not any(t.strip() for t in following.find_all(string=True) if not t.find_parent("a"))):
            continue
        target = target_paragraphs[anchor][0]
        previous = target.find_previous_sibling()
        if previous and previous.name in heading_tags + ["h1"]:
            continue
        new_heading = output.new_tag(heading.name)
        new_heading.string = text
        target.insert_before(new_heading)
        existing.add(text)
        changed = True
    return str(output) if changed else cooked


def normalize_bbc_figures(article):
    """Expose BBC's single-photo cards, ignoring only explicit placeholders."""
    captions = {}
    soup = BeautifulSoup("", "html.parser")
    for figure in article.find_all("figure"):
        # BBC Culture puts the marker inside the figure; BBC News puts it
        # on the immediate outer wrapper. Treat both as the same photo card.
        selector = '[data-testid="hero-image"], [data-testid="image"]'
        cards = figure.select(selector)
        if figure.parent.get("data-testid") in ("hero-image", "image"):
            cards.append(figure.parent)
        if len(cards) != 1 or figure.find(["video", "audio", "svg", "canvas", "iframe"]):
            continue
        card = cards[0]
        images = [img for img in figure.find_all("img")
                  if not (img.get("aria-label") == "image unavailable"
                          and "hide-when-no-script" in img.get("class", []))]
        if len(images) != 1 or card not in images[0].parents:
            continue
        image = images[0]
        src = image.get("src", "")
        try:
            parts = urlsplit(src)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        labels = figure.find_all("figcaption")
        credits = figure.select('[class*="Image-styles__CreditStyled"], [class*="-StyledFigureCopyright"]')
        if len(labels) > 1 or len(credits) > 1:
            continue
        # Do not discard any unidentified text, links, or interactive content.
        known = labels + credits
        if any(str(t).strip() and not any(parent is node for parent in t.parents for node in known)
               for t in figure.find_all(string=True)):
            continue
        if any(a not in image.parents and not any(node in a.parents for node in labels)
               for a in figure.find_all("a")):
            continue
        caption = labels[0].get_text(" ", strip=True) if labels else ""
        credit = credits[0].get_text(" ", strip=True) if credits else ""
        if credit and credit.casefold() not in caption.casefold():
            caption = " ".join(filter(None, (caption, credit)))
        # An image-only paragraph survives Trafilatura's duplicate-text filter;
        # attaching repeated short credits before extraction can suppress photos.
        paragraph = soup.new_tag("p")
        photo = soup.new_tag("img", attrs={"src": src, "alt": image.get("alt", "")})
        link = image.find_parent("a")
        if link and figure in link.parents and link.get("href"):
            anchor = soup.new_tag("a", href=link["href"])
            anchor.append(photo)
            paragraph.append(anchor)
        else:
            paragraph.append(photo)
        figure.replace_with(paragraph)
        if caption:
            captions[src] = caption
    return captions



def normalize_bbc_news_blocks(article, captions):
    """Expose typed News body blocks as siblings, rather than competing divs.

    Readability scores the large rich-text block and omits its image-only
    siblings when both are nested in independent layout containers.
    """
    for heading in article.select('[data-block="subheadline"]'):
        label = heading.get_text(" ", strip=True).casefold().rstrip(":")
        siblings = list(heading.find_next_siblings())
        related = (label in RELATED_HEADINGS or label.startswith(RELATED_PREFIXES)
                   or (label.startswith("more about ") and label.endswith(" from the bbc")))
        if not related or not siblings or siblings[0].get("data-block") != "links":
            continue

        def promotional(block):
            kind = block.get("data-block")
            if kind in ("links", "topicList", "promoList"):
                return True
            if kind == "image":
                images = block.find_all("img")
                return (len(images) == 1 and images[0].get("src") not in captions
                        and not block.get_text(strip=True))
            if kind == "text":
                # The BBC's trailing social/signup copy is fully italicized
                # and linked. Do not trim a later ordinary prose section.
                return bool(block.find("a")) and all(
                    not str(t).strip() or t.find_parent(["i", "em"])
                    for t in block.find_all(string=True))
            return False

        if all(promotional(block) for block in siblings):
            heading.decompose()
            for block in siblings:
                block.decompose()

    for block in article.select('[data-block="image"], [data-block="text"]'):
        if block.find_parent("article") is not article:
            continue
        if block.get("data-block") == "image":
            # Only already-normalized single-photo blocks, never mixed media.
            if (len(block.find_all("img")) != 1 or block.get_text(strip=True)
                    or block.find(["figure", "video", "audio", "iframe", "svg", "canvas"])):
                continue
        for wrapper in reversed([block] + block.find_all("div")):
            if wrapper.name != "div":
                continue
            children = wrapper.find_all(recursive=False)
            if (children and all(child.name in ("div", "p", "figure", "h2", "h3", "h4",
                                                "h5", "h6", "ul", "ol", "blockquote", "table") for child in children)
                    and not any(isinstance(t, NavigableString) and t.strip()
                                for t in wrapper.contents)):
                wrapper.unwrap()



def normalize_ars_galleries(article):
    """Expose explicitly marked Ars gallery photos in order, without UI duplicates."""
    soup = BeautifulSoup("", "html.parser")
    for gallery in article.select(".post-content > div.ars-lightbox"):
        if gallery.find_parent("article") is not article:
            continue
        images = gallery.select("img.ars-gallery-image")
        items = gallery.select(".ars-lightbox-item")
        if (not images or len(images) != len(items) or len(images) != len(gallery.find_all("img"))
                or gallery.find(["video", "audio", "iframe", "canvas"])):
            continue
        photos = []
        labels = []
        image_links = []
        for item in items:
            item_images = item.select("img.ars-gallery-image")
            if len(item_images) != 1:
                break
            image = item_images[0]
            caption_id = image.get("aria-labelledby", "")
            captions = item.select(".pswp-caption-content")
            if (len(captions) != 1 or not caption_id or captions[0].get("id") != caption_id
                    or gallery.find_all(id=caption_id) != captions or captions[0].find("a")):
                break
            caption = captions[0]
            link = image.find_parent("a")
            try:
                src = urlsplit(image.get("src", ""))
                if src.scheme not in ("http", "https") or not src.hostname:
                    break
            except ValueError:
                break
            if link is None or item not in link.parents:
                break
            labels.append(caption)
            image_links.append(link)
            photos.append((image, caption.get_text(" ", strip=True)))
        if len(photos) != len(images):
            continue
        # The lightbox contains responsive desktop/mobile caption duplicates.
        # Decline mixed content instead of discarding unexplained text or links.
        def key(node):
            return " ".join(node.get_text(" ", strip=True).split())

        known = {key(caption) for caption in labels}
        duplicates = gallery.select(".ars-gallery-caption-content")
        if any(key(node) not in known or node.find("a") for node in duplicates):
            continue
        if any(str(t).strip() and not isinstance(t, Comment)
               and not any(parent is node for parent in t.parents for node in labels + duplicates)
               for t in gallery.find_all(string=True)):
            continue
        if any(not any(link is expected for expected in image_links) for link in gallery.find_all("a")):
            continue
        for image, caption in photos:
            paragraph = soup.new_tag("p")
            paragraph.append(soup.new_tag("img", src=image["src"], alt=image.get("alt", "")))
            gallery.insert_before(paragraph)
            if caption:
                label = soup.new_tag("p")
                label.string = " ".join(caption.split())
                gallery.insert_before(label)
        gallery.decompose()


def normalize_ars_figures(article):
    """Normalize Ars lightboxes without retaining responsive duplicates or avatars."""
    soup = BeautifulSoup("", "html.parser")
    lead = None
    headers = [h for h in article.find_all("header") if h.find_parent("article") is article]
    if len(headers) == 1:
        header = headers[0]
        lightboxes = header.select(".ars-lightbox")
        images = header.select("img.intro-image")
        if len(images) == 1 and len(lightboxes) <= 1:
            image = images[0]
            box = lightboxes[0] if lightboxes else image.parent
            link = image.find_parent("a")
            variants = [img for img in box.find_all("img") if img is not image]
            labels = {" ".join(n.get_text(" ", strip=True).split())
                      for n in header.select(".caption-content")}
            labels.discard("")
            try:
                src = urlsplit(image.get("src", ""))
            except ValueError:
                src = None
            # Some lead assets are a single non-zoomable image. Lightboxes
            # may also expose a hidden responsive variant under the same link.
            responsive = (link and box in link.parents and
                          all(img.find_parent("a") is link and "hidden" in img.get("class", [])
                              for img in variants))
            single = not lightboxes and len(header.find_all("img")) == 1
            if (src and src.scheme in ("http", "https") and src.hostname
                    and box in image.parents and len(labels) <= 1
                    and not box.find(["video", "audio", "svg", "canvas", "iframe"])
                    and (responsive or single)
                    and (not box.get_text(strip=True) or
                         " ".join(box.get_text(" ", strip=True).split()) in labels)):
                lead = soup.new_tag("figure")
                lead.append(soup.new_tag("img", src=image["src"], alt=image.get("alt", "")))
                if labels:
                    caption = soup.new_tag("figcaption")
                    caption.string = next(iter(labels))
                    lead.append(caption)
                # Restore this explicitly marked lead after extraction,
                # rather than let Readability score competing header divs.
                box.decompose()
                for duplicate in header.select(".caption-content"):
                    if (" ".join(duplicate.get_text(" ", strip=True).split()) in labels
                            and not duplicate.find(["img", "video", "audio", "iframe"])):
                        duplicate.decompose()

    for figure in article.select(".post-content figure.ars-wp-img-shortcode"):
        if figure.find_parent("article") is not article:
            continue
        captions = figure.find_all("figcaption")
        duplicates = figure.select(".pswp-caption-content")
        if len(captions) == len(duplicates) == 1:
            label = " ".join(captions[0].get_text(" ", strip=True).split())
            duplicate = duplicates[0]
            if (label and " ".join(duplicate.get_text(" ", strip=True).split()) == label
                    and not duplicate.find(["img", "video", "audio", "svg", "canvas", "iframe"])):
                duplicate.decompose()
    normalize_inline_figures(article, ".post-content figure.ars-wp-img-shortcode")
    normalize_ars_galleries(article)
    return lead


def join_article_sections(article, selector):
    """Join explicitly marked article sections separated by layout wrappers."""
    selected = article.select(selector)
    block_ids = {id(b) for b in selected}
    blocks = [b for b in selected if b.find_parent("article") is article
              and not any(id(parent) in block_ids for parent in b.parents)]
    if not blocks or not any(b.find("p") for b in blocks):
        return article
    from copy import copy
    body = BeautifulSoup("", "html.parser").new_tag("article")
    for block in blocks:
        for child in block.contents:
            body.append(copy(child))
    return body


def normalize_substack_figures(soup):
    """Normalize explicit Substack article photos and galleries, not avatars."""
    bodies = soup.select("article.newsletter-post div.body.markup")
    if len(bodies) != 1:
        return {}
    captions = {}
    for figure in bodies[0].select('.captioned-image-container figure, figure[data-component-name="ImageGallery"]'):
        labels = figure.find_all("figcaption")
        images = figure.find_all("img")
        gallery = figure.get("data-component-name") == "ImageGallery"
        if not images or (not gallery and len(images) != 1) or len(labels) > 1:
            continue
        if figure.find(["video", "audio", "canvas", "iframe"]) or any(
                str(t).strip() and not any(parent is node for parent in t.parents for node in labels)
                for t in figure.find_all(string=True)):
            continue
        if any(not img.get("src", "").startswith(("http://", "https://")) for img in images):
            continue
        # Keep each image in place; the gallery caption belongs after its last
        # image. Use publisher CDN URLs, not raw HEIC originals in data-attrs.
        for img in images:
            paragraph = soup.new_tag("p")
            photo = soup.new_tag("img", attrs={"src": img["src"], "alt": img.get("alt", "")})
            paragraph.append(photo)
            figure.insert_before(paragraph)
        if labels and labels[0].get_text(strip=True):
            captions[images[-1]["src"]] = labels[0].get_text(" ", strip=True)
        figure.decompose()
    return captions


def restore_photo_captions(cooked, captions):
    """Restore captions only beside photos that survived article extraction."""
    if not captions:
        return cooked
    soup = BeautifulSoup(cooked, "html.parser")
    for image in soup.find_all(["img", "graphic"]):
        caption = captions.get(image.get("src"))
        if not caption:
            continue
        paragraph = image.find_parent("p")
        if paragraph is None or paragraph.get_text(strip=True) or len(paragraph.find_all(["img", "graphic"])) != 1:
            continue
        figure = soup.new_tag("figure")
        for child in list(paragraph.contents):
            figure.append(child.extract())
        label = soup.new_tag("figcaption")
        label.string = caption
        figure.append(label)
        paragraph.replace_with(figure)
    return str(soup)



def structured_table_document(soup, base_url):
    """Preserve an unambiguous main consisting entirely of titled data tables.

    A prose-density extractor may select just one table row or discard whole
    disclosure groups. For this narrow, explicitly structured document shape,
    do not score the content: emit every group in source order. Mixed prose,
    nested disclosures, and ambiguous landmarks use the ordinary parser.
    """
    mains = soup.find_all("main")
    if len(mains) != 1:
        return None
    main = mains[0]
    children = [node for node in main.children
                if not isinstance(node, Comment)
                and (isinstance(node, Tag) or str(node).strip())]
    if children and isinstance(children[-1], Tag) and children[-1].name == "hr":
        children.pop()  # Terminal separator preceding the removed comments form.
    if not children or any(not isinstance(node, Tag) or node.name != "details" for node in children):
        return None
    output = BeautifulSoup("", "html.parser")
    allowed = set("table caption thead tbody tfoot tr th td a span b strong i em u s code sub sup br".split())
    for group in children:
        parts = [node for node in group.children if not isinstance(node, Comment)
                 and (isinstance(node, Tag) or str(node).strip())]
        if (len(parts) != 2 or not all(isinstance(node, Tag) for node in parts)
                or [node.name for node in parts] != ["summary", "table"]):
            return None
        summary, table = parts
        if (not summary.get_text(strip=True) or not table.find("th") or not table.find("td")
                or table.find("table")
                or any(tag.name not in allowed for tag in table.find_all(True))
                or any(tag.name not in {"span", "b", "strong", "i", "em"} for tag in summary.find_all(True))
                or any(tag.get(attr, "1") != "1" for tag in table.find_all(["th", "td"])
                       for attr in ("colspan", "rowspan"))):
            return None
        heading = output.new_tag("h2")
        heading.string = " ".join(summary.get_text(" ", strip=True).split())
        output.append(heading)
        # Rebuild a small safe semantic subset, dropping layout and event
        # attributes, but preserving text, cell boundaries and safe links.
        def copy_node(node):
            if isinstance(node, Comment):
                return None
            if isinstance(node, NavigableString):
                return NavigableString(str(node))
            clean = output.new_tag(node.name)
            if node.name == "a":
                href = absolute_reference(node.get("href", ""), base_url)
                try:
                    url = urlsplit(href)
                    if (url.scheme in ("http", "https") and url.hostname
                            and not url.username and not url.password
                            and not any(ord(c) < 33 or c == "\\" for c in href)):
                        clean["href"] = href
                except ValueError:
                    pass
            for child in node.children:
                copied = copy_node(child)
                if copied is not None:
                    clean.append(copied)
            return clean
        output.append(copy_node(table))
    return str(output)


def parse_html(raw, *, fallback_selector=None, lead_figure_selector=None,
               inline_figure_selector=None, bbc_figures=False, smithsonian_figures=False,
               npr_figures=False, ars_figures=False, base_url=None, parser=None):
    parser = parser or parser_for(base_url)
    if parser not in ("readability", "trafilatura"):
        raise ValueError("Unknown article parser")
    # Use an HTML parser that closes legacy implicitly closed paragraphs,
    # including nested p tags introduced by older raw-HTML cleanup.
    soup = BeautifulSoup(raw, "lxml")
    metadata_lead = metadata_lead_image(soup, base_url)
    normalize_chart_embeds(soup, base_url)
    # Remove explicitly marked Google ad slots, including their visible labels.
    # Both class tokens must be present in the expected container/child shape;
    # never remove article text merely because it mentions advertising.
    for node in soup.select("div.google-ad:has(> .adunit)"):
        node.decompose()
    # Copy-embed UI is often hidden by CSS and includes escaped iframe code,
    # rather than an actual iframe. Recognize the explicit embed button and
    # read-only markup field together, without removing nearby download links
    # or legitimate HTML samples from technical articles.
    for tool in soup.select("li:has(> button[data-embed-url]):has(input[readonly])"):
        if tool.parent is not None and not tool.find("a", href=True) and any(
                re.match(r"\s*<iframe\b", field.get("value", ""), re.I)
                for field in tool.select("input[readonly]")):
            tools_list = tool.find_parent("ul", class_="audio-module-more-tools")
            module = tool.find_parent("article", attrs={"aria-label": "audio-module"})
            tool.decompose()
            if module is None or tools_list is None:
                continue
            # Audio widgets are dominated by controls and link-only lists.
            # Give the extractor a simple semantic paragraph instead, but
            # only when the tool links cover every destination in the widget.
            links = tools_list.find_all("a", href=True)
            if not links or {a["href"] for a in module.find_all("a", href=True)} != {a["href"] for a in links}:
                continue
            headings = module.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
            if len(headings) != 1 or module.find(["p", "img", "figure", "video", "audio", "table"]):
                continue
            paragraph = soup.new_tag("p")
            paragraph.append(headings[0].get_text(" ", strip=True) + " — ")
            seen = set()
            for link in links:
                if link["href"] in seen:
                    continue
                if seen:
                    paragraph.append(" · ")
                anchor = soup.new_tag("a", href=link["href"])
                anchor.string = link.get_text(" ", strip=True)
                paragraph.append(anchor)
                seen.add(link["href"])
            module.replace_with(paragraph)
    # Remove common interactive and visually hidden elements before extraction.
    if base_url and urlsplit(base_url).hostname in ("tomshardware.com", "www.tomshardware.com"):
        # Future's article template marks visible story blocks aria-hidden.
        # Restore only known direct body content (not nested hidden controls).
        body = "article.news-article #article-body, article.review-article #article-body"
        for container in soup.select(body):
            for block in container.select(":scope > .kiosq-b[aria-hidden=true]"):
                if block.name in {"p", "h2", "h3", "h4", "h5", "h6", "figure", "table", "ul", "ol", "blockquote"} or (
                        block.name == "div" and (
                            ("slice-container-table" in block.get("class", []) and block.find("table"))
                            or ("inline-gallery" in block.get("class", []) and block.find("img")))):
                    del block["aria-hidden"]
            # In article galleries each slide is a real illustration, even
            # when it is not the currently active carousel slide. Flatten only
            # explicitly indexed, single-figure slides; discard gallery UI.
            for gallery in container.select(":scope > .inline-gallery[data-inline-gallery]"):
                frames = gallery.select("[data-inline-gallery-slide-frame]")
                figures = [frame.find_all("figure") for frame in frames]
                if (frames and [frame.get("data-index") for frame in frames] ==
                        [str(i) for i in range(len(frames))]
                        and gallery.get("data-inline-gallery-total-slides") == str(len(frames))
                        and all(len(group) == 1 and len(group[0].find_all("img")) == 1
                                for group in figures)):
                    for group in figures:
                        gallery.insert_before(group[0].extract())
                    gallery.decompose()
        for widget in soup.select(
                'article.review-article #article-body > [data-component-name="JwPlayer:Carousel"], '
                'article.review-article #article-body > [data-component-name="Newsletter:NewsletterForm"], '
                'article.review-article .content-wrapper > [data-component-name="PostArticleLinks"], '
                'article.review-article .content-wrapper > .slice-author-bio'):
            widget.decompose()
        # Pretty-review uses decorative signs and a paragraph inside each li.
        # Keep the native bullet and preserve inline markup in the item.
        for item in soup.select("article.review-article .pretty-verdict__procon li"):
            children = layout_children(item)
            if (len(children) == 2 and all(isinstance(child, Tag) for child in children)
                    and children[0].name == "span" and children[0].get_text(strip=True) in {"+", "-", "−"}
                    and children[1].name == "p"):
                children[0].decompose()
                children[1].unwrap()
    for node in soup.select("script, style, noscript, nav, footer, aside, iframe, button, form, [role=button], [role=navigation], [aria-hidden=true], .visually-hidden"):
        node.decompose()
    structured = structured_table_document(soup, base_url)
    if structured is not None:
        return cooked_fields(structured)
    normalize_lazy_images(soup)
    absolutize_references(soup, base_url)
    normalize_image_tables(soup)
    normalize_break_paragraphs(soup)
    normalize_paragraphs(soup)
    normalize_mixed_paragraphs(soup)
    candidate = primary_article(soup)
    if candidate is not None:
        normalize_inline_figures(candidate, "figure.mntl-sc-block-image")
        # Readability otherwise selects only the essay and drops the recipe.
        for intro in candidate.select(".mm-recipes-intro:has(~ .mm-recipes-steps)"):
            for content in intro.select(".mm-recipes-intro__content"):
                content.unwrap()
            intro.unwrap()
        for comments in candidate.select(".recipe-ugc-threaded-wrapper"):
            comments.decompose()
    generic_lead = generic_lead_figure(candidate) if candidate is not None and not lead_figure_selector else None
    captions = normalize_substack_figures(soup)
    npr_aliases = {}
    if npr_figures:
        # NPR wraps article photos (including linked book covers) in divs
        # containing picture/source elements and separate credits. Normalize
        # only the marked story body, never the surrounding recommendations.
        bodies = soup.select("article.story #storytext")
        if len(bodies) == 1:
            for card in bodies[0].select("div.bucketwrap.image"):
                for control in card.select(".credit-caption .hide-caption"):
                    control.decompose()
                # NPR repeats the credit inside a caption and in a sibling
                # span for responsive layouts. Remove only exact duplicates.
                seen = set()
                for credit in card.select(".credit-caption .credit"):
                    label = credit.get_text(" ", strip=True)
                    if label and label in seen:
                        credit.decompose()
                    seen.add(label)

            def npr_image_source(src):
                # Brightspot serves WebP even when the query names a TIFF
                # original. Trafilatura checks the filename extension, not
                # the response format. Use a temporary format hint and restore
                # the exact publisher URL before creating either output.
                try:
                    parts = urlsplit(src)
                except ValueError:
                    return src
                if (parts.scheme in ("https", "http") and parts.hostname == "npr.brightspotcdn.com" and
                        "/format/webp/" in parts.path and not parts.fragment):
                    alias = src + "#deck.webp"
                    npr_aliases[alias] = src
                    return alias
                return src

            captions.update(normalize_inline_figures(
                bodies[0], "div.bucketwrap.image", defer_captions=True,
                caption_selector=".credit-caption", source_transform=npr_image_source))
    if smithsonian_figures:
        # Longform pages put responsive hero duplicates in main, and the
        # actual article outside main. Only normalize its marked body.
        bodies = soup.select("article.main-content .articleWrap")
        if len(bodies) == 1 and bodies[0].select("figure.article-image"):
            captions.update(normalize_inline_figures(
                bodies[0], "figure.article-image", defer_captions=True))
            candidate = bodies[0]
    if candidate is not None:
        normalize_featured_image(candidate)
        if ars_figures:
            ars_lead = normalize_ars_figures(candidate)
            if ars_lead is not None:
                generic_lead = ars_lead
            candidate = join_article_sections(candidate, "div.post-content")
        if bbc_figures:
            captions.update(normalize_bbc_figures(candidate))
            normalize_bbc_news_blocks(candidate, captions)
        if inline_figure_selector:
            normalize_inline_figures(candidate, inline_figure_selector)
        normalize_wrapped_images(candidate)
    scope = candidate if candidate is not None else layout_scope(soup)
    if scope is not None:
        normalize_article_layout(scope)
    readability_failed = False

    def extract(node):
        nonlocal readability_failed
        cooked = None
        if parser == "readability" and not readability_failed:
            try:
                cooked = extract_readability(str(node), base_url)
            except ReadabilityError as exc:
                print(f"PARSE FALLBACK {base_url or '(no URL)'}: {exc}", file=sys.stderr, flush=True)
                readability_failed = True
            if cooked:
                extracted = BeautifulSoup(cooked, "html.parser")
                # Readability adds a generated page wrapper. Remove only
                # layout-only containers, leaving all semantic blocks intact.
                for div in reversed(extracted.find_all("div")):
                    children = div.find_all(recursive=False)
                    if children and all(child.name in {
                            "div", "article", "section", "header", "p", "h1", "h2", "h3", "h4", "h5", "h6",
                            "figure", "table", "ul", "ol", "blockquote", "pre", "hr"
                    } for child in children) and not any(
                        isinstance(child, NavigableString) and child.strip() for child in div.contents
                    ):
                        div.unwrap()
                cooked = str(extracted)
                if extracted.get_text(strip=True) or any(
                        img.get("src") in captions for img in extracted.find_all("img")):
                    return cooked
        cooked = trafilatura.extract(
            str(node), output_format="html", favor_precision=True, include_formatting=True,
            include_links=True, include_images=True, include_tables=True,
            include_comments=False)
        if not cooked:
            return None
        extracted = BeautifulSoup(cooked, "html.parser")
        return cooked if extracted.get_text(strip=True) or any(
            img.get("src") in captions for img in extracted.find_all(["img", "graphic"])) else None

    cooked = extract(candidate) if candidate is not None else None
    if not cooked and fallback_selector:
        # A known article body is preferable to a full page of recommendations.
        bodies = soup.select(fallback_selector)
        if len(bodies) == 1:
            cooked = extract(bodies[0])
    elif not cooked:
        cooked = extract(soup)
    if not cooked:
        # Only recover image-only content from an unambiguous primary article,
        # not from a failed full-page extraction of arbitrary page chrome.
        if generic_lead is None or candidate is None or len(candidate.find_all("h1")) != 1:
            raise ValueError("No article extracted")
        cooked = restore_figure("<html><body></body></html>", generic_lead)
        if not BeautifulSoup(cooked, "html.parser").find("img"):
            raise ValueError("No article extracted")
    cooked = remove_related_sections(cooked)
    cooked = restore_missing_headings(cooked, candidate)
    if captions:
        cooked = restore_photo_captions(cooked, captions)
    if npr_aliases:
        extracted = BeautifulSoup(cooked, "html.parser")
        for photo in extracted.find_all(["img", "graphic"]):
            if photo.get("src") in npr_aliases:
                photo["src"] = npr_aliases[photo["src"]]
        cooked = str(extracted)
    if candidate is not None and lead_figure_selector:
        cooked = restore_lead_figure(cooked, candidate, lead_figure_selector)
    elif generic_lead is not None:
        cooked = restore_figure(cooked, generic_lead)
    cooked = restore_metadata_lead(cooked, metadata_lead)
    return cooked_fields(cooked)


def cooked_fields(cooked):
    """Build both derived formats with a shared output-size limit."""
    markdown = markdownify(cooked, heading_style="ATX").strip()
    if not markdown:
        raise ValueError("No Markdown extracted")
    if len(cooked.encode("utf-8")) + len(markdown.encode("utf-8")) > MAX_BYTES:
        raise ValueError("Extracted article exceeds size limit")
    return {"parse.status": "succeeded", "cooked": cooked, "markdown": markdown}



LEGACY_RAW_ENCODING = "gzip-clean-html-v1"
RAW_ENCODING = "gzip-clean-html-v2"


def strip_inline_image_payloads(soup):
    """Drop embedded image URLs, leaving external and lazy-loading references intact."""
    for node in soup.find_all(True):
        for attr in ("src", "data-src", "data-original", "data-lazy-src", "href",
                     "data-href", "poster", "background", "xlink:href"):
            value = node.get(attr)
            if isinstance(value, str) and value.lstrip().lower().startswith("data:image/"):
                del node[attr]
        for attr in ("srcset", "data-srcset", "imagesrcset"):
            value = node.get(attr)
            if not isinstance(value, str) or "data:image/" not in value.lower():
                continue
            candidates = [value[start:stop].rstrip(", \t\r\n") for start, end, stop in srcset_candidates(value)
                          if not value[start:end].lower().startswith("data:image/")]
            if candidates:
                node[attr] = ", ".join(candidates)
            else:
                del node[attr]


def pack_raw_html(raw):
    """Retain HTML structure and JSON data, not executable code, CSS or inline images."""
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.find_all("script"):
        mime = (node.get("type") or "").split(";", 1)[0].strip().lower()
        if mime != "application/json" and not mime.endswith("+json"):
            node.decompose()
    for node in soup.find_all("style"):
        node.decompose()
    strip_inline_image_payloads(soup)
    # UTF-8 serialization updates any original charset declaration.
    return gzip.compress(soup.encode("utf-8"), compresslevel=6, mtime=0)


def unpack_raw_html(article):
    raw = article["raw_html"]
    encoding = article.get("raw_html_encoding")
    if encoding is None:
        return raw  # Legacy uncompressed BSON binary.
    if encoding not in (LEGACY_RAW_ENCODING, RAW_ENCODING):
        raise ValueError("Unknown stored HTML encoding")
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        decoded = stream.read(4 * MAX_BYTES + 1)
    if len(decoded) > 4 * MAX_BYTES:
        raise ValueError("Stored HTML exceeds decompression limit")
    return decoded


def compact_raw_html(db, sources=None, *, dry_run=False, limit=None):
    """Shrink legacy HTML in place without changing derived content or read state."""
    query = {"download.status": "succeeded", "raw_html": {"$type": "binData"},
             "$or": [{"raw_html_encoding": {"$exists": False}},
                     {"raw_html_encoding": LEGACY_RAW_ENCODING}]}
    if sources:
        query["sources"] = {"$in": sources}
    stages = [{"$match": query}, {"$project": {"url": 1, "inserted": 1}},
              {"$sort": {"inserted": 1, "_id": 1}}]
    if limit is not None:
        stages.append({"$limit": limit})
    counts = {"compacted": 0, "failed": 0, "changed": 0, "preview": 0, "bytes_saved": 0}
    for candidate in list(db.articles.aggregate(stages)):
        if dry_run:
            counts["preview"] += 1
            continue
        article = db.articles.find_one({"_id": candidate["_id"], **query},
                                       {"url": 1, "raw_html": 1, "raw_html_encoding": 1,
                                        "download": 1, "summary": 1})
        if article is None:
            counts["changed"] += 1
            continue
        try:
            guard = {"_id": article["_id"], "download": article["download"],
                     "raw_html_encoding": article.get("raw_html_encoding", {"$exists": False})}
            if youtube_video_id(article["url"]):
                result = store_youtube(db, article, guard)
                saved = len(article["raw_html"])
            else:
                raw = unpack_raw_html(article)
                if article.get("raw_html_encoding") == LEGACY_RAW_ENCODING and b"data:image/" not in raw.lower():
                    # The existing gzip is already clean; avoid recompression.
                    packed = article["raw_html"]
                else:
                    packed = pack_raw_html(raw)
                result = db.articles.update_one(guard, {"$set": {
                    "raw_html": packed, "raw_html_encoding": RAW_ENCODING}})
                saved = len(article["raw_html"]) - len(packed)
            if result.matched_count:
                counts["compacted"] += 1
                counts["bytes_saved"] += saved
            else:
                counts["changed"] += 1
        except Exception as exc:
            counts["failed"] += 1
            print(f"COMPACT FAILED {candidate['url']}: {type(exc).__name__}: {exc}", file=sys.stderr)
    return counts


def download_one(db, candidate, policy, session, outcomes=None):
    token = uuid4().hex
    url = candidate["url"]
    refreshing = (candidate.get("download", {}).get("status") == "succeeded" and
                  candidate.get("redownload", {}).get("status") in ("pending", "retry", "downloading"))
    claim_article = claim_redownload if refreshing else claim
    label = 'REDOWNLOAD' if refreshing else 'DOWNLOAD'

    def report(status, detail=''):
        if outcomes is not None:
            outcomes[status] = outcomes.get(status, 0) + 1
        print(f"{label} {status.upper()} {candidate['url']}" + (f": {detail}" if detail else ""), flush=True)

    def started(article):
        queue = 'redownload' if refreshing else 'download'
        print(f"{label} START {candidate['url']} (attempt {article[queue]['attempts']})", flush=True)
    if youtube_video_id(url):
        article = claim_article(db, candidate, now(), token)
        if article is None:
            return False
        started(article)
        if refreshing:
            result = finish_redownload(db, article, token, YouTubeDownloader().fields(article),
                                       success=True, youtube=True)
        else:
            result = store_youtube(db, article, {"_id": article["_id"], "download.token": token})
        report("succeeded" if result.matched_count else "changed", "metadata only")
        return bool(result.matched_count)
    if not downloader_for(url).accept_url(url):
        if refreshing:
            article = claim_article(db, candidate, now(), token)
            if article is not None:
                result = finish_redownload(db, article, token, {"redownload.status": "failed",
                                                     "redownload.error": "Non-article media page"})
                if result.matched_count:
                    report("skipped", "Non-article media page")
            return False
        # Skip queued media without claiming a site or counting a network attempt.
        result = db.articles.update_one({"_id": candidate["_id"], **eligible(now())},
            {"$set": {"download.status": "failed", "download.error": "Non-article media page",
                      "parse.status": "skipped"},
             "$unset": {"download.token": "", "download.lease_until": "", "download.next_attempt": ""}})
        if result.matched_count:
            report("skipped", "Non-article media page")
        return False
    key, delay = policy.resolve(url)
    if not acquire_site(db, key, now(), token):
        return False
    article = None
    try:
        article = claim_article(db, candidate, now(), token)
        if article is None:
            return False
        started(article)
        deadline = time.monotonic() + 90
        try:
            for hop in range(6):
                if time.monotonic() > deadline:
                    raise FetchFailure("Download deadline exceeded")
                downloader = downloader_for(url)
                if not downloader.accept_url(url):
                    raise FetchFailure("Non-article media page", permanent=True)
                record_request(db, key, token)
                raw, redirect, media = downloader.fetch(url, session, deadline)
                if redirect is None:
                    break
                release_site(db, key, token, delay)
                key, delay = policy.resolve(redirect)
                # A redirect can target the same group; wait for its cooldown
                # without holding a site lock, bounded by the article deadline.
                while not acquire_site(db, key, now(), token):
                    if time.monotonic() > deadline:
                        raise FetchFailure("Redirect site busy")
                    time.sleep(0.5)
                url = redirect
            else:
                raise FetchFailure("Too many redirects", permanent=True)
            packed = pack_raw_html(raw)
            if refreshing:
                # Parse the same cleaned bytes that will be stored, before
                # replacing any previously available article content.
                try:
                    derived = downloader_for(url).parse_html(
                        unpack_raw_html({"raw_html": packed, "raw_html_encoding": RAW_ENCODING}), base_url=url)
                except Exception as exc:
                    message = " ".join(str(exc).split())[:500]
                    raise FetchFailure(f"Replacement parse failed: {type(exc).__name__}: {message}") from exc
        except (requests.RequestException, FetchFailure, ValueError) as exc:
            extra = exc.delay if isinstance(exc, FetchFailure) else 0
            delay = max(delay, extra)
            permanent = isinstance(exc, FetchFailure) and exc.permanent
            queue = "redownload" if refreshing else "download"
            attempts = article[queue]["attempts"]
            failed = permanent or attempts >= MAX_ATTEMPTS
            fields = {queue + ".status": "failed" if failed else "retry",
                      queue + ".error": str(exc) if isinstance(exc, FetchFailure) else type(exc).__name__,
                      queue + ".next_attempt": now() + timedelta(seconds=max(extra, 300 * 2 ** (attempts - 1)))}
            retry_at = fields[queue + ".next_attempt"]
            result = finish_redownload(db, article, token, fields) if refreshing else finish(db, article, token, fields)
            if result.matched_count:
                detail = fields[queue + ".error"]
                if not failed:
                    detail += f"; next attempt {retry_at.isoformat()}"
                if refreshing:
                    detail += "; previous content retained"
                report("failed" if failed else "retry", detail)
            else:
                report("changed", "claim lost before saving result")
        else:
            fields = {"download.status": "succeeded", "download.completed": now(),
                      "download.final_url": url, "download.content_type": media, "download.error": None,
                      "raw_html": packed, "raw_html_encoding": RAW_ENCODING}
            if refreshing:
                fields.update(derived, **{"parse.completed": now()})
                result = finish_redownload(db, article, token, fields, success=True)
                if result.matched_count:
                    report("succeeded", f"{len(raw):,} bytes fetched; replacement parsed")
                else:
                    report("changed", "claim lost before saving result")
            else:
                # Durably save ordinary new raw bytes first; interrupted parsing is recoverable.
                fields["parse.status"] = "pending"
                result = finish(db, article, token, fields)
                release_site(db, key, token, delay)
                if result.matched_count:
                    parse_pending(db, {"_id": article["_id"]})
                    parsed = db.articles.find_one({"_id": article["_id"]}, {"parse.status": 1})
                    parse_status = (parsed or {}).get("parse", {}).get("status", "unknown")
                    report("succeeded", f"{len(raw):,} bytes fetched; parse {parse_status}")
                else:
                    report("changed", "claim lost before saving result")
        return True
    finally:
        release_site(db, key, token, delay)


def parse_article(db, article):
    """Regenerate derived fields atomically, without touching download state."""
    url = article["download"].get("final_url") or article["url"]
    if youtube_video_id(article["url"]):
        result = store_youtube(db, article, {"_id": article["_id"], "download": article["download"],
                   "parse": article.get("parse", {"$exists": False})})
        return "succeeded" if result.matched_count else "changed"
    adapter = downloader_for(url)
    try:
        if not adapter.accept_url(url):
            fields = {"parse.status": "skipped", "parse.error": "Non-article media page"}
        else:
            fields = adapter.parse_html(unpack_raw_html(article), base_url=url)
    except Exception as exc:
        message = " ".join(str(exc).split())[:500]
        fields = {"parse.status": "failed", "parse.error": f"{type(exc).__name__}: {message}" if message else type(exc).__name__}
    fields["parse.completed"] = now()
    unset = {"parse.text": "", "parse.html": "", "parse.error": ""}
    if "cooked" not in fields:
        unset.update(cooked="", markdown="")
        unset.pop("parse.error", None)
    # Do not overwrite a concurrent parse or changed download.
    guard = {"_id": article["_id"], "download": article["download"],
             "parse": article["parse"] if "parse" in article else {"$exists": False}}
    result = db.articles.update_one(guard, {"$set": fields, "$unset": unset})
    if result.matched_count and fields["parse.status"] in ("failed", "skipped"):
        print(f"PARSE {fields['parse.status'].upper()} {article['url']}: {fields['parse.error']}", file=sys.stderr, flush=True)
    return fields["parse.status"] if result.matched_count else "changed"


def parse_pending(db, query=None):
    for article in db.articles.find({"download.status": "succeeded", "parse.status": "pending", **(query or {})}):
        parse_article(db, article)


def reparse_worker_count():
    """Use all logical CPUs available to this process (including affinity)."""
    if hasattr(os, "sched_getaffinity"):
        try:
            return len(os.sched_getaffinity(0)) or 1
        except OSError:
            pass
    return (getattr(os, "process_cpu_count", os.cpu_count)() or 1)


def reparse(db, sources=None, *, dry_run=False, limit=None, workers=None):
    """Reprocess stored HTML, including previously completed or failed parses."""
    workers = reparse_worker_count() if workers is None else workers
    if workers < 1:
        raise ValueError("Reparse workers must be positive")
    query = {"download.status": "succeeded", "raw_html": {"$type": "binData"}}
    if sources:
        query["sources"] = {"$in": sources}
    # Sort metadata only; large raw HTML documents exceed Atlas's sort memory cap.
    stages = [{"$match": query}, {"$project": {"url": 1, "inserted": 1}},
              {"$sort": {"inserted": 1, "_id": 1}}]
    if limit is not None:
        stages.append({"$limit": limit})
    counts = {"succeeded": 0, "failed": 0, "skipped": 0, "changed": 0, "preview": 0}
    # Materialize only small metadata to avoid holding a cursor open during parsing.
    candidates = list(db.articles.aggregate(stages))

    def process(candidate):
        article = db.articles.find_one({"_id": candidate["_id"], **query},
            {"url": 1, "summary": 1, "raw_html": 1, "raw_html_encoding": 1, "download": 1, "parse": 1})
        return parse_article(db, article) if article is not None else "changed"

    def report(candidate, status):
        counts[status] += 1
        print(f"REPARSE {status.upper()} {candidate['url']}", flush=True)

    if dry_run or workers == 1 or len(candidates) <= 1:
        for candidate in candidates:
            report(candidate, "preview" if dry_run else process(candidate))
    else:
        # PyMongo clients are thread-safe. Each worker fetches only its own raw
        # document; Readability runs in a separate Node process per article.
        # At most workers tasks are outstanding, so cancellation does not drain
        # the entire backlog and memory isn't proportional to article body count.
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reparse") as pool:
            remaining = iter(candidates)
            pending = {}

            def submit_next():
                candidate = next(remaining, None)
                if candidate is not None:
                    pending[pool.submit(process, candidate)] = candidate

            try:
                for _ in range(min(workers, len(candidates))):
                    submit_next()
                while pending:
                    completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in completed:
                        report(pending.pop(future), future.result())
                    for _ in completed:
                        submit_next()
            finally:
                for future in pending:
                    future.cancel()
    return counts


def retry_failed(db, sources, *, dry_run=False):
    """Reset terminal download failures for explicitly selected sources."""
    if not sources:
        raise ValueError("Retry requires an explicit source")
    query = {"sources": {"$in": sources}, "download.status": "failed"}
    if dry_run:
        return db.articles.count_documents(query)
    return db.articles.update_many(query, {"$set": {"download.status": "pending",
        "download.attempts": 0, "download.next_attempt": now(), "download.error": None},
        "$unset": {"download.token": "", "download.lease_until": ""}}).modified_count


def queue_redownload(db, sources, *, dry_run=False):
    """Schedule every stored article in explicit sources, without hiding good copies."""
    if not sources:
        raise ValueError("Redownload requires an explicit source")
    selected = {"sources": {"$in": sources}}
    # Never reset another worker's download or replacement lease.
    good = {**selected, "download.status": "succeeded",
            "redownload.status": {"$ne": "downloading"}}
    other = {**selected, "download.status": {"$in": ["pending", "retry", "failed"]}}
    if dry_run:
        rows = db.articles.find({"$or": [good, other]}, {"url": 1}).sort("inserted", 1)
        count = 0
        for row in rows:
            print("PREVIEW REDOWNLOAD", row["url"])
            count += 1
        return count
    stamp = now()
    retained = db.articles.update_many(good, {"$set": {
        "redownload.status": "pending", "redownload.attempts": 0, "redownload.next_attempt": stamp},
        "$unset": {"redownload.token": "", "redownload.lease_until": "",
                   "redownload.last_attempt": "", "redownload.error": ""}})
    ordinary = db.articles.update_many(other, {"$set": {"download.status": "pending",
        "download.attempts": 0, "download.next_attempt": stamp, "download.error": None},
        "$unset": {"download.token": "", "download.lease_until": ""}})
    return retained.matched_count + ordinary.matched_count


def download(db, sources=None, *, dry_run=False, limit=100, policy=None):
    """Process ordinary and replacement queues; None means no per-source cap."""
    policy = policy or SitePolicy()
    selected = set(sources or [])
    counts = {}
    count = 0
    outcomes = {}

    def memberships(article):
        names = set(article.get("sources", []))
        if selected:
            names &= selected
        return names or {None}

    def available(names):
        return limit is None or all(counts.get(name, 0) < limit for name in names)

    def record(names):
        for name in names:
            counts[name] = counts.get(name, 0) + 1

    def candidates():
        stamp = now()
        return db.articles.find({"$or": [eligible(stamp, sources), redownload_eligible(stamp, sources)]},
            {"url": 1, "sources": 1, "download.status": 1, "redownload.status": 1}).sort("inserted", 1)

    query = eligible(now(), sources)
    if dry_run:
        for article in candidates():
            names = memberships(article)
            if available(names):
                print("PREVIEW", article["url"], article["download"]["status"])
                record(names)
        return 0
    ensure_indexes(db)
    db.articles.update_many({**query, "download.attempts": {"$gte": MAX_ATTEMPTS}},
        {"$set": {"download.status": "failed", "download.error": "Attempt limit reached"},
         "$unset": {"download.token": "", "download.lease_until": "", "download.next_attempt": ""}})
    db.articles.update_many({**redownload_eligible(now(), sources), "redownload.attempts": {"$gte": MAX_ATTEMPTS}},
        {"$set": {"redownload.status": "failed", "redownload.error": "Attempt limit reached"},
         "$unset": {"redownload.token": "", "redownload.lease_until": "", "redownload.next_attempt": ""}})
    parse_pending(db, {"sources": {"$in": sources}} if sources else {})
    with download_session() as session:
        # Scan past busy or capped sources; shared articles count once against
        # each selected source they belong to, but are fetched only once.
        while True:
            progress = False
            for candidate in candidates():
                names = memberships(candidate)
                if available(names) and download_one(db, candidate, policy, session, outcomes):
                    record(names)
                    count += 1
                    progress = True
            if not progress or (limit is not None and selected and all(counts.get(n, 0) >= limit for n in selected)):
                break
            # Wait briefly for ordinary site cooldowns; long backoffs are
            # deferred to the next invocation.
            time.sleep(min(policy.default, 3))
    # Make newly visible articles usable by read-only clients, including
    # feed-only items and new memberships added by the indexer.
    ReadState(db).allocate_pending(selected)
    remaining = sum(1 for article in candidates() if available(memberships(article)))
    print("Download results: " + ", ".join(f"{status}={outcomes.get(status, 0)}"
          for status in ("succeeded", "failed", "retry", "skipped", "changed"))
          + f", eligible but deferred={remaining}", flush=True)
    return count



