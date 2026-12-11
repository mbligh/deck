"""Bounded RSS/Atom discovery for the trusted-LAN dashboard."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import feedparser
import requests

FEEDLY = "https://cloud.feedly.com/v3/search/feeds"
FEEDSEARCH = "https://origin.feedsearch.dev/api/v1/search"
MAX_BYTES = 2 * 1024 * 1024
MIME_TYPES = {"application/rss+xml", "application/atom+xml"}
PATHS = ("rss", "feed", "feeds", "rss.xml", "feed.xml", "atom.xml", "index.xml")


def http_url(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 or c == "\\" for c in value):
        return ""
    try:
        p = urlsplit(value)
        if p.scheme in ("http", "https") and p.hostname and not p.username and not p.password:
            return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
    except ValueError:
        pass
    return ""


def fetch(url, params=None):
    """Limit response size and redirect count; no persistent cookies or credentials."""
    with requests.Session() as session:
        session.max_redirects = 5
        with session.get(url, params=params, timeout=(4, 6), stream=True,
                         headers={"User-Agent": "Deck RSS discovery/1.0"}) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise ValueError("Discovery response too large")
            return response.url, bytes(body)


def feed_result(url, body, origin):
    parsed = feedparser.parse(body)
    if not parsed.version.startswith(("rss", "atom")):
        return None
    return {"url": url, "title": str(parsed.feed.get("title") or urlsplit(url).hostname)[:200],
            "origin": origin}


def inspect(url, origin="Website"):
    try:
        final, body = fetch(url)
        final = http_url(final)
        if final:
            return feed_result(final, body, origin)
    except (requests.RequestException, ValueError):
        pass
    return None


def unique(results):
    seen = set()
    output = []
    for result in results:
        if result and result["url"] not in seen:
            seen.add(result["url"])
            output.append(result)
    return output


def validate(candidates, origin):
    urls = list(dict.fromkeys(filter(None, map(http_url, candidates))))[:20]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return unique(pool.map(lambda url: inspect(url, origin), urls))


def website(url):
    candidates = []
    base = url
    try:
        final, body = fetch(url)
        base = http_url(final) or url
        direct = feed_result(base, body, "Direct feed")
        if direct:
            return [direct]
        soup = BeautifulSoup(body, "html.parser")
        for link in soup.find_all("link", href=True):
            if "alternate" in link.get("rel", []) and link.get("type", "").lower().split(";")[0] in MIME_TYPES:
                candidates.append(urljoin(base, link["href"]))
        for link in soup.find_all("a", href=True):
            if re.search(r"(?:rss|atom|feed)(?:[./?_-]|$)|\.xml(?:$|[?#])", link["href"], re.I):
                candidates.append(urljoin(base, link["href"]))
    except (requests.RequestException, ValueError):
        pass
    found = validate(candidates, "Website")
    if found:
        return found
    parts = urlsplit(base)
    page = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/", "", ""))
    root = urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    return validate([urljoin(prefix, suffix) for prefix in (page, root) for suffix in PATHS], "Common feed path")


def directory(endpoint, params, origin):
    try:
        _, body = fetch(endpoint, params)
        data = json.loads(body)
        if origin == "Feedly":
            rows = data.get("results", []) if isinstance(data, dict) else []
            candidates = [r["feedId"][5:] for r in rows if isinstance(r, dict)
                          and isinstance(r.get("feedId"), str) and r["feedId"].startswith("feed/")]
        else:
            candidates = [r.get("url") for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        return validate(candidates, origin), False
    except (requests.RequestException, ValueError, TypeError):
        return [], True


def discover(query):
    if not isinstance(query, str) or not query.strip() or len(query) > 2048:
        raise ValueError("Enter a website, feed URL or publication name")
    query = query.strip()
    url = http_url(query)
    if not url and re.fullmatch(r"[^\s/]+\.[^\s/]+(?:/[^\s]*)?", query) and "://" not in query:
        url = http_url("https://" + query)
    if "://" in query and not url:
        raise ValueError("Enter a valid HTTP(S) URL")
    warnings = []
    if url:
        results = website(url)
        if results:
            return {"feeds": results, "warnings": warnings}
        results, failed = directory(FEEDSEARCH, {"url": url}, "Feedsearch")
        if failed:
            warnings.append("Feedsearch unavailable")
        if results:
            return {"feeds": results, "warnings": warnings}
    results, failed = directory(FEEDLY, {"query": url or query, "count": 15}, "Feedly")
    if failed:
        warnings.append("Feedly unavailable")
    return {"feeds": results, "warnings": warnings}
