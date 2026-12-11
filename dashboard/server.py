"""Read-only Deck reader. No database writes or external server-side fetches."""
import argparse
import datetime
import html
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

from bson import ObjectId
from bs4 import BeautifulSoup, NavigableString, Tag, Comment
from pymongo.errors import PyMongoError
import deck

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}
PROJECTION = {k: 1 for k in ("title", "summary", "sources", "url", "time", "inserted")}
GROUPS = {
    "News": ["BBC", "Bloomberg", "Economist", "Economist Science",
             "Economist Report", "Wall Street Journal"],
    "Technology": ["Slashdot"],
    "Other": ["Car Talk", "LiveAuctioneers"],
}
TAGS = set("p h1 h2 h3 h4 h5 h6 blockquote pre code ul ol li dl dt dd strong b em i u s br hr a img figure figcaption table caption thead tbody tfoot tr th td sub sup div span".split())
DROP = set("script style iframe object embed svg math form input button select textarea template noscript video audio".split())
VOID = {"img", "br", "hr"}


def safe_url(value, base=""):
    if not isinstance(value, str) or not value or any(ord(c) < 33 or c == "\\" for c in value):
        return ""
    try:
        url = urljoin(base, value)
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password:
            return url
    except ValueError:
        pass
    return ""


def sanitize(value, base):
    if not isinstance(value, str) or not value:
        return ""
    # Rebuild markup, never serialize untrusted tags or attributes directly.
    def emit(node):
        if isinstance(node, Comment):
            return ""
        if isinstance(node, NavigableString):
            return html.escape(str(node))
        if not isinstance(node, Tag) or node.name in DROP:
            return ""
        # Trafilatura may serialize extracted images as TEI-style graphic tags.
        name = "img" if node.name == "graphic" else node.name
        if name not in TAGS:
            return "".join(map(emit, node.children))
        attrs = ""
        if name in ("a", "img"):
            key = "href" if name == "a" else "src"
            url = safe_url(node.get(key), base)
            if url:
                attrs += f' {key}="{html.escape(url, quote=True)}"'
            if name == "a":
                attrs += ' target="_blank" rel="noopener noreferrer"'
            else:
                if not url:
                    return ""
                attrs += ' loading="lazy" referrerpolicy="no-referrer"'
                attrs += ' alt="' + html.escape(str(node.get("alt", "")), quote=True) + '"'
        if name in VOID:
            return f"<{name}{attrs}>"
        return f"<{name}{attrs}>" + "".join(map(emit, node.children)) + f"</{name}>"
    try:
        return "".join(map(emit, BeautifulSoup(value, "html.parser").children))
    except RecursionError:
        return ""


def plain(value):
    return BeautifulSoup(value, "html.parser").get_text(" ", strip=True) if isinstance(value, str) else ""


def article_meta(row):
    date = row.get("time") or row.get("inserted")
    return {"id": str(row["_id"]), "title": plain(row.get("title")) or "(Untitled)",
            "summary": plain(row.get("summary")), "sources": row.get("sources", []),
            "url": safe_url(row.get("url")),
            "date": (date if date.tzinfo else date.replace(tzinfo=datetime.timezone.utc)).isoformat() if isinstance(date, datetime.datetime) else None}


class DashboardData:
    def __init__(self, db):
        self.articles = db.articles

    def sources(self):
        counts = {r["_id"]: r["count"] for r in self.articles.aggregate([
            {"$unwind": "$sources"}, {"$group": {"_id": "$sources", "count": {"$sum": 1}}}])}
        names = set(deck.source_lookup) | set(counts)
        groups = []
        for group, members in GROUPS.items():
            included = sorted(names.intersection(members))
            names.difference_update(included)
            if included:
                groups.append({"name": group, "sources": [{"name": n, "count": counts.get(n, 0)} for n in included]})
        if names:
            groups.append({"name": "Other sources", "sources": [{"name": n, "count": counts.get(n, 0)} for n in sorted(names)]})
        return {"total": self.articles.count_documents({}), "groups": groups}

    def list(self, sources, offset):
        query = {"sources": {"$in": sources}} if sources else {}
        # Project before sorting: raw/cooked HTML can exceed Atlas's sort memory cap.
        rows = list(self.articles.aggregate([
            {"$match": query},
            {"$project": PROJECTION},
            {"$sort": {"time": -1, "inserted": -1, "_id": -1}},
            {"$skip": offset},
            {"$limit": 101},
        ]))
        return {"articles": [article_meta(r) for r in rows[:100]], "more": len(rows) > 100}

    def detail(self, identifier):
        if not ObjectId.is_valid(identifier):
            return None
        row = self.articles.find_one({"_id": ObjectId(identifier)}, {
            **PROJECTION, "cooked": 1, "parse.html": 1, "parse.status": 1,
            "download.final_url": 1})
        if row is None:
            return None
        result = article_meta(row)
        base = safe_url(row.get("download", {}).get("final_url")) or result["url"]
        parsed = row.get("parse", {})
        result["html"] = sanitize(row.get("cooked") or parsed.get("html"), base)
        result["parse_status"] = parsed.get("status", "pending")
        return result


def make_handler(data):
    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, body, mime="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src http: https:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def json(self, status, value):
            self.respond(status, json.dumps(value, ensure_ascii=False).encode())

        def do_GET(self):
            try:
                url = urlsplit(self.path)
                if url.path in ASSETS:
                    filename, mime = ASSETS[url.path]
                    return self.respond(200, (STATIC / filename).read_bytes(), mime)
                if url.path == "/api/sources":
                    return self.json(200, data.sources())
                if url.path == "/api/articles":
                    params = parse_qs(url.query, max_num_fields=100)
                    offset = int(params.get("offset", ["0"])[0])
                    if not 0 <= offset <= 100000:
                        raise ValueError("Invalid offset")
                    return self.json(200, data.list(params.get("source", []), offset))
                if url.path.startswith("/api/articles/"):
                    result = data.detail(url.path.rsplit("/", 1)[1])
                    if result is not None:
                        return self.json(200, result)
                return self.json(404, {"error": "Not found"})
            except ValueError:
                return self.json(400, {"error": "Invalid request"})
            except PyMongoError as exc:
                print("Dashboard database error:", type(exc).__name__,
                      "code:", getattr(exc, "code", None), file=sys.stderr)
                return self.json(503, {"error": "Database unavailable"})
    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        db = deck.get_database()
        db.command("ping")
        with ThreadingHTTPServer((args.bind, args.port), make_handler(DashboardData(db))) as server:
            print(f"Deck dashboard listening on http://{args.bind}:{args.port}/", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, OSError, PyMongoError) as exc:
        print(f"Deck dashboard: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0
