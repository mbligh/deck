"""Deck reader and trusted-LAN RSS subscription manager."""
import argparse
import datetime
import html
import json
import sys
import threading
import re
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

from bson import ObjectId
from bs4 import BeautifulSoup, NavigableString, Tag, Comment
from pymongo.errors import PyMongoError, DuplicateKeyError
import deck
import catalog
import pipeline
import health
from dashboard.read_state import ReadState, USER
from dashboard.discovery import discover
from dashboard.pdf_export import PAPER, PDFError, pdf_filename, render_pdf

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {"/": ("index.html", "text/html"), "/mobile": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript"),
          "/favicon.svg": ("favicon.svg", "image/svg+xml")}
PROJECTION = {k: 1 for k in ("title", "summary", "sources", "url", "time", "inserted", "first_downloaded")}
VISIBLE_ARTICLES = {"download.status": "succeeded"}
ARTICLE_PAGE_SIZE = 500
DEFAULT_SECTIONS = catalog.DEFAULT_FOLDERS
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
    def sort_stamp(value):
        if not isinstance(value, datetime.datetime):
            return None
        return (value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)).timestamp()
    date = row.get("time") or row.get("inserted")
    return {"id": str(row["_id"]), "title": plain(row.get("title")) or "(Untitled)",
            "summary": plain(row.get("summary")), "sources": row.get("sources", []),
            "url": safe_url(row.get("url")),
            "sort_time": sort_stamp(row.get("first_downloaded") or row.get("inserted")), "sort_inserted": sort_stamp(row.get("inserted")),
            "date": (date if date.tzinfo else date.replace(tzinfo=datetime.timezone.utc)).isoformat() if isinstance(date, datetime.datetime) else None}


class DashboardData:
    def __init__(self, db, user=USER):
        catalog.require_ready(db)
        self.db = db
        self.articles = db.articles
        # Older indexers refreshed YouTube completion times on every feed poll.
        # Only seed successful articles, never replace an existing first download.
        self.articles.update_many(
            {**VISIBLE_ARTICLES, "first_downloaded": None,
             "$or": [{"inserted": {"$type": "date"}}, {"download.completed": {"$type": "date"}}]},
            [{"$set": {"first_downloaded": {"$cond": [
                {"$eq": [{"$ifNull": ["$download.content_type", ""]}, "application/rss+xml"]},
                {"$ifNull": ["$inserted", "$download.completed"]},
                {"$ifNull": ["$download.completed", "$inserted"]}]}}}])
        self.jobs = {}
        self.job_lock = threading.Lock()
        self.read_lock = threading.RLock()
        self.pdf_slots = threading.BoundedSemaphore(2)
        self.sequence_cache = {}
        self.read_state = ReadState(db, user)
        self.archive_state = ReadState(db, user, collection="archive_state")
        self.user = user
        self.db.bookmarks.create_index("user")

    def bookmarked_ids(self):
        return {r["article"] for r in self.db.bookmarks.find({"user": self.user}, {"article": 1})}

    def change_bookmark(self, body):
        identifier, bookmarked = body.get("id"), body.get("bookmarked")
        if not isinstance(identifier, str) or not ObjectId.is_valid(identifier) or type(bookmarked) is not bool:
            raise ValueError("Invalid bookmark state")
        article = ObjectId(identifier)
        with self.read_lock:
            if not self.articles.find_one({"_id": article, **VISIBLE_ARTICLES}, {"_id": 1}):
                raise ValueError("Article not found")
            key = {"_id": {"user": self.user, "article": article}}
            if bookmarked:
                self.db.bookmarks.update_one(key, {"$setOnInsert": {
                    "user": self.user, "article": article}}, upsert=True)
            else:
                self.db.bookmarks.delete_one(key)
            return self.sources()

    @staticmethod
    def sequence_metadata(row):
        return {"_id": row["_id"], "sources": list(row.get("sources", [])),
                "read_seq": dict(row.get("read_seq", {}))}

    def state_snapshot(self, *, allocate=True):
        rows, states = self.read_state.snapshot(allocate=allocate)
        # Build a fresh metadata-only cache from an already-needed list or poll
        # snapshot. Incomplete sequences are allocated only on foreground use.
        self.sequence_cache = {row["_id"]: self.sequence_metadata(row) for row in rows}
        return rows, states, self.bookmarked_ids(), self.archive_state.states()

    def article_sequences(self, identifier, *, row=None):
        """Use server-owned stable sequences; never trust client-supplied IDs."""
        if row is None:
            row = self.sequence_cache.get(identifier)
            if row is None or not {str(n) for n in row["sources"]}.issubset(row["read_seq"]):
                row = self.articles.find_one({"_id": identifier, **VISIBLE_ARTICLES},
                                             {"sources": 1, "read_seq": 1})
        if row is None:
            raise ValueError("Article not found")
        metadata = self.sequence_metadata(row)
        if not {str(n) for n in metadata["sources"]}.issubset(metadata["read_seq"]):
            self.read_state.allocate([metadata])
        self.sequence_cache[identifier] = metadata
        return metadata

    def change_article_state(self, body, field, state):
        identifier, value = body.get("id"), body.get(field)
        if not isinstance(identifier, str) or not ObjectId.is_valid(identifier) or type(value) is not bool:
            raise ValueError(f"Invalid {field} state")
        with self.read_lock:
            row = self.article_sequences(ObjectId(identifier))
            # All memberships must be updated even if one was already set.
            previous = False
            for name, seq in row["read_seq"].items():
                previous |= state.set(int(name), seq, value)
            # The browser already has sidebar counts. Return an authoritative
            # transition for this article instead of rescanning the catalog.
            return {"state_change": {"id": identifier, "sources": row["sources"],
                                     "field": field, "previous": previous, "value": value}}

    def change_archive(self, body):
        if body.get("action") != "all":
            return self.change_article_state(body, "archived", self.archive_state)
        scopes = [key for key in ("folder_id", "source_id") if key in body]
        if len(scopes) != 1:
            raise ValueError("Specify one folder or source")
        scope = scopes[0]
        identifier = body[scope]
        if type(identifier) is not int or identifier < 1:
            raise ValueError("Invalid folder or source ID")
        with self.read_lock:
            configured = deck.configured_sources(self.db)
            if scope == "folder_id":
                if not self.db.folders.find_one({"_id": identifier}, {"_id": 1}):
                    raise ValueError("Folder not found")
                selected = {source.id for source in configured if source.folder_id == identifier}
            else:
                selected = {source.id for source in configured if source.id == identifier}
                if not selected:
                    raise ValueError("Source not found")
            rows, states, bookmarks, archives = self.state_snapshot()
            # Never pass an empty selection to mark_all (that means all sources).
            if selected:
                self.archive_state.mark_all(rows, selected)
                archives = self.archive_state.states()
            return self.sources(snapshot=(rows, states, bookmarks, archives), configured=configured)

    def excluded_sources(self):
        folders = {r["_id"] for r in self.db.folders.find({"exclude_from_all": True})}
        return {r["_id"] for r in self.db.subscriptions.find()
                if r.get("exclude_from_all") or r.get("folder_id") in folders}

    def sources(self, *, snapshot=None, configured=None):
        configured = deck.configured_sources(self.db) if configured is None else configured
        active = {source.id for source in configured}
        excluded = self.excluded_sources()
        with self.read_lock if snapshot is None else nullcontext():
            rows, states, bookmarks, archives = snapshot if snapshot is not None else self.state_snapshot()
            counts, all_counts, bookmark_counts, unarchived_counts = {}, {}, {}, {}
            archived = dict.fromkeys(("count", "all_count", "bookmark_count", "unarchived_count"), 0)
            overlap = archived.copy()
            included_overlap = archived.copy()
            for row in rows:
                names = active.intersection(row.get("sources", []))
                bookmarked = row["_id"] in bookmarks
                is_unread = not self.read_state.is_read(row, states)
                is_unarchived = not self.archive_state.is_set(row, archives)
                # Count feed memberships, not distinct articles, for the
                # sidebar total. Track historical-only rows and shared
                # memberships for the tooltip and unsubscribed bookmarks.
                breakdown = archived if not names else overlap
                extra = 1 if not names else len(names) - 1
                included_extra = max(0, len(names - excluded) - 1)
                included_overlap["all_count"] += included_extra
                if bookmarked:
                    included_overlap["bookmark_count"] += included_extra
                if is_unread:
                    included_overlap["count"] += included_extra
                if is_unarchived:
                    included_overlap["unarchived_count"] += included_extra
                breakdown["all_count"] += extra
                if bookmarked:
                    breakdown["bookmark_count"] += extra
                if is_unread:
                    breakdown["count"] += extra
                if is_unarchived:
                    breakdown["unarchived_count"] += extra
                for name in names:
                    all_counts[name] = all_counts.get(name, 0) + 1
                    if bookmarked:
                        bookmark_counts[name] = bookmark_counts.get(name, 0) + 1
                    if is_unread:
                        counts[name] = counts.get(name, 0) + 1
                    if is_unarchived:
                        unarchived_counts[name] = unarchived_counts.get(name, 0) + 1
        folders = list(self.db.folders.find())
        direct = {r["_id"] for r in self.db.subscriptions.find({"exclude_from_all": True})}
        groups = {r["_id"]: {"id": r["_id"], "name": r["name"], "sources": [],
                             "exclude_from_all": bool(r.get("exclude_from_all"))} for r in folders}
        for source in configured:
            groups[source.folder_id]["sources"].append({"id": source.id, "name": source.name,
                                                        "exclude_from_all": source.id in direct,
                                                        "count": counts.get(source.id, 0),
                                                        "all_count": all_counts.get(source.id, 0),
                                                        "bookmark_count": bookmark_counts.get(source.id, 0),
                                                        "unarchived_count": unarchived_counts.get(source.id, 0)})
        order = sorted(groups.values(), key=lambda g: (
            DEFAULT_SECTIONS.index(g["name"]) if g["name"] in DEFAULT_SECTIONS else len(DEFAULT_SECTIONS),
            g["name"].casefold()))
        return {"total": sum(v for k, v in counts.items() if k not in excluded), "total_all": sum(v for k, v in all_counts.items() if k not in excluded),
                "total_bookmarked": sum(bookmark_counts.values()) + archived["bookmark_count"],
                "total_unarchived": sum(v for k, v in unarchived_counts.items() if k not in excluded),
                "groups": order,
                "archived": archived, "overlap": overlap, "included_overlap": included_overlap,
                "sections": [g["name"] for g in order],
                "source_names": catalog.source_names(self.db),
                "rss_sources": [source.id for source in configured
                                if isinstance(source, deck.SourceRSS) and source.urls]}

    def change_source(self, identifier, action, section=None, new_name=None):
        if type(identifier) is not int or identifier < 1:
            raise ValueError("Invalid source or folder ID")
        with self.job_lock:
            if action in ("rename", "rename-folder"):
                new_name = catalog.validate_name(new_name)
                collection = self.db.subscriptions if action == "rename" else self.db.folders
                if collection.find_one({"name_key": new_name.casefold(), "_id": {"$ne": identifier}}):
                    raise ValueError("Name already exists")
                try:
                    found = collection.update_one({"_id": identifier},
                        {"$set": {"name": new_name, "name_key": new_name.casefold()}}).matched_count
                except DuplicateKeyError:
                    raise ValueError("Name already exists") from None
            elif action in ("exclude", "include", "exclude-folder", "include-folder"):
                collection = self.db.folders if action.endswith("-folder") else self.db.subscriptions
                found = collection.update_one({"_id": identifier},
                    {"$set": {"exclude_from_all": action.startswith("exclude")}}).matched_count
            elif action in ("delete", "delete-folder"):
                if action == "delete-folder":
                    if not self.db.folders.find_one({"_id": identifier}):
                        raise ValueError("Folder not found")
                    members = list(self.db.subscriptions.find({"folder_id": identifier}))
                else:
                    members = list(self.db.subscriptions.find({"_id": identifier}))
                if any(self.jobs.get(r["_id"], {}).get("status") in ("indexing", "downloading") for r in members):
                    raise ValueError("Wait for current imports to finish before deleting")
                # Keep the historical label for articles from deleted feeds.
                for row in members:
                    self.db.retired_sources.replace_one({"_id": row["_id"]},
                        {"_id": row["_id"], "name": row["name"]}, upsert=True)
                    self.db.subscriptions.delete_one({"_id": row["_id"]})
                found = (self.db.folders.delete_one({"_id": identifier}).deleted_count
                         if action == "delete-folder" else len(members))
            elif action == "move":
                if not self.db.subscriptions.find_one({"_id": identifier}):
                    raise ValueError("Source not found")
                found = self.db.subscriptions.update_one({"_id": identifier},
                    {"$set": {"folder_id": catalog.folder_id(self.db, section)}}).matched_count
            else:
                raise ValueError("Invalid source action")
            if not found:
                raise ValueError("Source not found")
        return {"id": identifier}

    def source_rss(self, identifier):
        """Return configured RSS/Atom URLs only for a single active RSS source."""
        row = self.db.subscriptions.find_one({"_id": identifier, "format": "RSS"},
                                             {"name": 1, "urls": 1})
        if not row or not row.get("urls"):
            return None
        return {"name": row["name"], "urls": row["urls"]}

    def export_opml(self):
        root = ET.Element("opml", version="2.0")
        ET.SubElement(ET.SubElement(root, "head"), "title").text = "Deck subscriptions"
        body = ET.SubElement(root, "body")
        folders = {}
        for source in deck.configured_sources(self.db):
            if not isinstance(source, deck.SourceRSS):
                continue
            if source.section not in folders:
                folders[source.section] = ET.SubElement(body, "outline", text=source.section, title=source.section)
            for url in source.urls:
                ET.SubElement(folders[source.section], "outline", text=source.name,
                              title=source.name, type="rss", xmlUrl=url)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    def import_opml(self, xml):
        if not isinstance(xml, str) or not xml.strip() or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.I):
            raise ValueError("Invalid OPML (DTD and entity declarations are not allowed)")
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise ValueError("Invalid OPML XML") from exc
        def local(tag):
            return tag.rsplit("}", 1)[-1]
        body = next((node for node in root if local(node.tag) == "body"), None)
        if local(root.tag) != "opml" or body is None:
            raise ValueError("Expected an OPML document with a body")
        added = duplicates = invalid = 0
        with self.job_lock:
            existing = deck.configured_sources(self.db)
            names = {source.name.casefold() for source in existing}
            urls = {pipeline.normalize_url(url) for source in existing for url in source.urls}
            catalog.ensure_indexes(self.db)
            # Iterative traversal avoids recursion limits on nested folders.
            stack = [(node, "") for node in reversed(list(body))]
            while stack:
                node, section = stack.pop()
                if local(node.tag) != "outline":
                    continue
                label = (node.get("title") or node.get("text") or "").strip()
                raw_url = node.get("xmlUrl")
                if raw_url is None:
                    folder = re.sub(r"[\x00-\x1f]", " ", label).strip()
                    section = (section + " / " + folder if section and folder else folder or section)[:100]
                    stack.extend((child, section) for child in reversed(list(node)))
                    continue
                try:
                    if len(raw_url) > 2048:
                        raise ValueError("URL too long")
                    url = pipeline.normalize_url(raw_url)
                except ValueError:
                    invalid += 1
                    continue
                if url in urls:
                    duplicates += 1
                    continue
                base = re.sub(r'[\x00-\x1f\x7f]', " ", label or urlsplit(url).hostname).strip()[:90] or "RSS feed"
                name, suffix = base, 2
                while name.casefold() in names:
                    name = f"{base} ({suffix})"
                    suffix += 1
                try:
                    catalog.insert_source(self.db, name, [url], section or "Other sources",
                                          format="RSS", time_enabled=True, **({"rss_filter": "digg"} if name == "Digg" else {}))
                except DuplicateKeyError:
                    duplicates += 1
                    continue
                names.add(name.casefold())
                urls.add(url)
                added += 1
        return {"added": added, "duplicates": duplicates, "invalid": invalid}

    def add_source(self, name, url):
        if not isinstance(url, str) or len(url) > 2048 or not safe_url(url.strip()):
            raise ValueError("Enter a valid HTTP(S) RSS URL")
        url = pipeline.normalize_url(url)
        if not isinstance(name, str):
            raise ValueError("Invalid source name")
        name = name.strip() or re.sub(r"[^\w -]", " ", urlsplit(url).hostname).strip()
        if not name or len(name) > 100 or any(ord(c) < 32 for c in name):
            raise ValueError("Invalid source name")
        source = deck.SourceRSS(name, [url])
        with self.job_lock:
            configured = deck.configured_sources(self.db)
            if any(name.casefold() == s.name.casefold() or
                   any(pipeline.normalize_url(u) == url for u in s.urls) for s in configured):
                raise ValueError("Source name or URL already exists")
            catalog.ensure_indexes(self.db)
            try:
                identifier = catalog.insert_source(self.db, name, [url], "Other sources", format="RSS", time_enabled=True,
                                                   **({"rss_filter": "digg"} if name == "Digg" else {}))
                source.id = identifier
            except DuplicateKeyError:
                raise ValueError("Source name or URL already exists") from None
            self.jobs[identifier] = {"status": "indexing"}
        def work():
            try:
                indexed = health.index_source(source, self.db)
                with self.job_lock:
                    self.jobs[identifier] = {"status": "downloading", "indexed": indexed}
                attempts = pipeline.download(self.db, [identifier], limit=100)
                with self.job_lock:
                    self.jobs[identifier] = {"status": "complete", "indexed": indexed, "attempts": attempts}
            except Exception as exc:
                print("RSS import failed:", name, type(exc).__name__, file=sys.stderr)
                with self.job_lock:
                    self.jobs[identifier] = {"status": "failed", "error": "Import failed; source saved for scheduled retry"}
        threading.Thread(target=work, daemon=True).start()
        return {"id": identifier, "name": name, "status": "indexing"}

    def source_job(self, identifier):
        with self.job_lock:
            return dict(self.jobs.get(identifier, {"status": "unknown"}))

    def change_read(self, body):
        if body.get("action") != "all":
            return self.change_article_state(body, "read", self.read_state)
        with self.read_lock:
            rows, states = self.read_state.snapshot()
            names = body.get("sources", [])
            if not isinstance(names, list) or not all(type(n) is int and n > 0 for n in names):
                raise ValueError("Invalid sources")
            active = {r["_id"] for r in self.db.subscriptions.find({}, {"_id": 1})}
            selected = active.intersection(names) if names else (
                active if body.get("view") == "bookmarked" else active - self.excluded_sources())
            if selected:
                self.read_state.mark_all(rows, selected)
            # Global bookmark view includes unsubscribed bookmarks, but
            # never mark unrelated unsubscribed articles as read.
            if not names and body.get("view") == "bookmarked":
                bookmarks = self.bookmarked_ids()
                for row in rows:
                    if row["_id"] in bookmarks and not active.intersection(row.get("sources", [])):
                        for name, seq in row.get("read_seq", {}).items():
                            self.read_state.set(int(name), seq, True)
            return self.sources()

    def list(self, sources, offset, view_read=None, *, view=None, snapshot=None, limit=None, active=None):
        limit = ARTICLE_PAGE_SIZE if limit is None else limit
        # Keep old clients' view_read parameter working.
        view = view if view is not None else ("unarchived" if view_read is None else "all" if view_read else "unread")
        if view not in ("unread", "unarchived", "all", "bookmarked"):
            raise ValueError("Invalid article view")
        query = dict(VISIBLE_ARTICLES)
        selected = set(sources)
        if view != "bookmarked":
            # Global All/Unarchived and legacy Unread filters exclude articles
            # that have no active subscription (including an empty catalog).
            if active is None:
                active = {r["_id"] for r in self.db.subscriptions.find({}, {"_id": 1})}
            selected = active.intersection(selected) if sources else active - self.excluded_sources()
            query["sources"] = {"$in": list(selected)}
        elif sources:
            query["sources"] = {"$in": list(selected)}
        # Project before sorting: raw/cooked HTML can exceed Atlas's sort memory cap.
        with self.read_lock if snapshot is None else nullcontext():
            rows, states, bookmarks, archives = snapshot if snapshot is not None else self.state_snapshot()
            by_id = {row["_id"]: row for row in rows}
            if view != "all" or snapshot is not None:
                ids = [row["_id"] for row in reversed(rows)
                       if ((view == "bookmarked" and not sources) or selected.intersection(row.get("sources", [])))
                       and (row["_id"] in bookmarks if view == "bookmarked" else
                            not self.archive_state.is_set(row, archives) if view == "unarchived" else
                            view == "all" or not self.read_state.is_read(row, states))]
                query["_id"] = {"$in": ids[offset:offset + limit + 1]}
                offset = 0
        rows = list(self.articles.aggregate([
            {"$match": query},
            {"$project": PROJECTION if snapshot is None else {
                k: PROJECTION[k] for k in ("title", "sources", "time", "inserted", "first_downloaded")}},
            {"$sort": {"first_downloaded": -1, "inserted": -1, "_id": -1}},
            {"$skip": offset},
            {"$limit": limit + 1},
        ]))
        return {"articles": [{**article_meta(r), "read": self.read_state.is_read(by_id.get(r["_id"], {}), states), "bookmarked": r["_id"] in bookmarks, "archived": self.archive_state.is_set(by_id.get(r["_id"], {}), archives)} for r in rows[:limit]], "more": len(rows) > limit}

    def refresh(self, sources, view, limit):
        # A polling request never allocates read sequences or holds read_lock.
        # Articles without a sequence are unread until foreground allocation.
        if not 1 <= limit <= 100000 or view not in ("all", "unread", "unarchived", "bookmarked"):
            raise ValueError("Invalid refresh request")
        snapshot = self.state_snapshot(allocate=False)
        configured = deck.configured_sources(self.db)
        return {"counts": self.sources(snapshot=snapshot, configured=configured),
                **self.list(sources, 0, view=view, snapshot=snapshot, limit=limit,
                            active={source.id for source in configured})}

    def detail(self, identifier):
        if not ObjectId.is_valid(identifier):
            return None
        row = self.articles.find_one({"_id": ObjectId(identifier), **VISIBLE_ARTICLES}, {
            **PROJECTION, "cooked": 1, "parse.html": 1, "parse.status": 1,
            "download.final_url": 1, "read_seq": 1})
        if row is None:
            return None
        result = article_meta(row)
        with self.read_lock:
            metadata = self.article_sequences(row["_id"], row=row)
            result["read"] = self.read_state.is_read(metadata, self.read_state.states())
            result["archived"] = self.archive_state.is_set(metadata, self.archive_state.states())
            result["bookmarked"] = self.db.bookmarks.find_one({"_id": {"user": self.user, "article": row["_id"]}}, {"_id": 1}) is not None
        base = safe_url(row.get("download", {}).get("final_url")) or result["url"]
        parsed = row.get("parse", {})
        result["html"] = sanitize(row.get("cooked") or parsed.get("html"), base)
        result["parse_status"] = parsed.get("status", "pending")
        return result


def make_handler(data, origin=None):
    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, body, mime="application/json", filename=None):
            self.send_response(status)
            self.send_header("Content-Type", mime if mime == "application/pdf" else mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src http: https:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def json(self, status, value):
            self.respond(status, json.dumps(value, ensure_ascii=False).encode())

        def do_POST(self):
            if self.path not in ("/api/sources", "/api/source-action", "/api/opml", "/api/read", "/api/bookmark", "/api/archive", "/api/discover", "/api/pdf"):
                return self.json(404, {"error": "Not found"})
            # JSON-only same-origin requests; reject cross-site browser writes.
            if self.headers.get("Origin") != (origin or "http://" + self.headers.get("Host", "")):
                return self.json(403, {"error": "Same-origin request required"})
            if self.headers.get_content_type() != "application/json":
                return self.json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= (2 * 1024 * 1024 if self.path == "/api/opml" else 8192):
                    raise ValueError("Invalid request size")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("Invalid request")
                if self.path == "/api/pdf":
                    identifier, paper = body.get("id"), body.get("paper")
                    if not isinstance(identifier, str) or not isinstance(paper, str) or paper not in PAPER:
                        raise ValueError("Invalid PDF request")
                    if not data.pdf_slots.acquire(blocking=False):
                        return self.json(503, {"error": "PDF exporter busy; try again shortly"})
                    try:
                        article = data.detail(identifier)
                        if article is None:
                            return self.json(404, {"error": "Article not found"})
                        pdf = render_pdf(article, paper)
                        return self.respond(200, pdf, "application/pdf", filename=pdf_filename(article["title"]))
                    except PDFError as exc:
                        return self.json(503, {"error": str(exc)})
                    finally:
                        data.pdf_slots.release()
                if self.path == "/api/discover":
                    return self.json(200, discover(body.get("query")))
                if self.path == "/api/read":
                    return self.json(200, data.change_read(body))
                if self.path == "/api/archive":
                    return self.json(200, data.change_archive(body))
                if self.path == "/api/bookmark":
                    return self.json(200, data.change_bookmark(body))
                if self.path == "/api/opml":
                    return self.json(200, data.import_opml(body.get("xml")))
                if self.path == "/api/source-action":
                    return self.json(200, data.change_source(body.get("id"), body.get("action"), body.get("section"), body.get("new_name")))
                return self.json(202, data.add_source(body.get("name", ""), body.get("url")))
            except (ValueError, UnicodeError) as exc:
                return self.json(400, {"error": str(exc)})
            except PyMongoError:
                return self.json(503, {"error": "Database unavailable"})

        def do_GET(self):
            try:
                url = urlsplit(self.path)
                if url.path in ASSETS:
                    filename, mime = ASSETS[url.path]
                    return self.respond(200, (STATIC / filename).read_bytes(), mime)
                if url.path == "/api/opml":
                    return self.respond(200, data.export_opml(), "text/x-opml", filename="deck.opml")
                if url.path == "/api/source-rss":
                    identifier = int(parse_qs(url.query).get("id", ["0"])[0])
                    result = data.source_rss(identifier)
                    return self.json(200, result) if result is not None else self.json(404, {"error": "RSS source not found"})
                if url.path == "/api/source-health":
                    return self.json(200, health.report(data.db))
                if url.path == "/api/sources":
                    return self.json(200, data.sources())
                if url.path == "/api/source-job":
                    return self.json(200, data.source_job(int(parse_qs(url.query).get("id", ["0"])[0])))
                if url.path == "/api/refresh":
                    params = parse_qs(url.query, max_num_fields=100)
                    return self.json(200, data.refresh(
                        [int(n) for n in params.get("source", [])],
                        params.get("view", ["unarchived"])[0],
                        int(params.get("limit", [str(ARTICLE_PAGE_SIZE)])[0])))
                if url.path == "/api/articles":
                    params = parse_qs(url.query, max_num_fields=100)
                    offset = int(params.get("offset", ["0"])[0])
                    if not 0 <= offset <= 100000:
                        raise ValueError("Invalid offset")
                    return self.json(200, data.list([int(n) for n in params.get("source", [])], offset, (params["view_read"][0] == "1" if "view_read" in params else None), view=params.get("view", [None])[0]))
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
    parser.add_argument("--user", default=USER, help="Trusted-LAN read, archive and bookmark profile")
    parser.add_argument("--origin", help="External origin (scheme and host, optionally a port) for a reverse proxy")
    args = parser.parse_args(argv)
    if args.origin:
        try:
            parts = urlsplit(args.origin)
            if (not safe_url(args.origin) or parts.path or parts.query or parts.fragment or
                    parts.port == 0 or args.origin != parts.scheme + "://" + parts.netloc):
                raise ValueError
        except ValueError:
            parser.error("--origin must be an HTTP(S) origin, e.g. https://deck.example.org")
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        db = deck.get_database()
        db.command("ping")
        with ThreadingHTTPServer((args.bind, args.port), make_handler(DashboardData(db, user=args.user), args.origin)) as server:
            print(f"Deck dashboard listening on http://{args.bind}:{args.port}/", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, OSError, PyMongoError) as exc:
        print(f"Deck dashboard: {exc}" if isinstance(exc, RuntimeError) else f"Deck dashboard: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


