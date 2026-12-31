"""Reading and state changes shared by the dashboard and the Android client."""
import datetime
import html
import threading
from contextlib import nullcontext
from urllib.parse import urljoin, urlsplit

from bson import ObjectId
from bs4 import BeautifulSoup, NavigableString, Tag, Comment

import catalog
from dashboard.read_state import ReadState, USER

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


class ArticleIndexing(ValueError):
    """A downloaded article is waiting for its stable state sequences."""


class Reader:
    def __init__(self, db, user=USER, *, allocate_sequences=False):
        catalog.require_ready(db)
        self.db = db
        self.articles = db.articles
        self.read_lock = threading.RLock()
        self.allocate_sequences = allocate_sequences
        self.sequence_cache = {}
        self.read_state = ReadState(db, user)
        self.archive_state = ReadState(db, user, collection="archive_state")
        self.user = user

    def subscriptions(self):
        return list(self.db.subscriptions.find({}, {"name": 1, "folder_id": 1, "format": 1,
                                                   "urls": 1, "exclude_from_all": 1}).sort("name_key", 1))

    def source_names(self, configured):
        return {source["_id"]: source["name"] for source in configured}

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
        rows, states = self.read_state.snapshot(allocate=allocate and self.allocate_sequences)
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
            if not self.allocate_sequences:
                raise ArticleIndexing("Article still indexing. Refresh shortly.")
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
            configured = self.subscriptions()
            if scope == "folder_id":
                if not self.db.folders.find_one({"_id": identifier}, {"_id": 1}):
                    raise ValueError("Folder not found")
                selected = {source["_id"] for source in configured if source["folder_id"] == identifier}
            else:
                selected = {source["_id"] for source in configured if source["_id"] == identifier}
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
        configured = self.subscriptions() if configured is None else configured
        active = {source["_id"] for source in configured}
        folders = list(self.db.folders.find())
        direct = {s["_id"] for s in configured if s.get("exclude_from_all")}
        hidden = {f["_id"] for f in folders if f.get("exclude_from_all")}
        excluded = direct | {s["_id"] for s in configured if s["folder_id"] in hidden}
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
        groups = {r["_id"]: {"id": r["_id"], "name": r["name"], "sources": [],
                             "exclude_from_all": bool(r.get("exclude_from_all"))} for r in folders}
        for source in configured:
            groups[source["folder_id"]]["sources"].append({"id": source["_id"], "name": source["name"],
                                                        "exclude_from_all": source["_id"] in direct,
                                                        "count": counts.get(source["_id"], 0),
                                                        "all_count": all_counts.get(source["_id"], 0),
                                                        "bookmark_count": bookmark_counts.get(source["_id"], 0),
                                                        "unarchived_count": unarchived_counts.get(source["_id"], 0)})
        order = sorted(groups.values(), key=lambda g: (
            DEFAULT_SECTIONS.index(g["name"]) if g["name"] in DEFAULT_SECTIONS else len(DEFAULT_SECTIONS),
            g["name"].casefold()))
        return {"total": sum(v for k, v in counts.items() if k not in excluded), "total_all": sum(v for k, v in all_counts.items() if k not in excluded),
                "total_bookmarked": sum(bookmark_counts.values()) + archived["bookmark_count"],
                "total_unarchived": sum(v for k, v in unarchived_counts.items() if k not in excluded),
                "groups": order,
                "archived": archived, "overlap": overlap, "included_overlap": included_overlap,
                "sections": [g["name"] for g in order],
                "source_names": self.source_names(configured),
                "rss_sources": [source["_id"] for source in configured
                                if source.get("format") == "RSS" and source.get("urls")]}

    def source_rss(self, identifier):
        """Return configured RSS/Atom URLs only for a single active RSS source."""
        row = self.db.subscriptions.find_one({"_id": identifier, "format": "RSS"},
                                             {"name": 1, "urls": 1})
        if not row or not row.get("urls"):
            return None
        return {"name": row["name"], "urls": row["urls"]}

    def change_read(self, body):
        if body.get("action") != "all":
            return self.change_article_state(body, "read", self.read_state)
        with self.read_lock:
            rows, states = self.read_state.snapshot(allocate=self.allocate_sequences)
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
        configured = self.subscriptions()
        return {"counts": self.sources(snapshot=snapshot, configured=configured),
                **self.list(sources, 0, view=view, snapshot=snapshot, limit=limit,
                            active={source["_id"] for source in configured})}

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
            # Read-only clients can display content even before sequence
            # allocation. Only state changes require complete sequences.
            if self.allocate_sequences:
                metadata = self.article_sequences(row["_id"], row=row)
            else:
                metadata = self.sequence_metadata(row)
                result["state_ready"] = {str(n) for n in metadata["sources"]}.issubset(metadata["read_seq"])
            result["read"] = self.read_state.is_read(metadata, self.read_state.states())
            result["archived"] = self.archive_state.is_set(metadata, self.archive_state.states())
            result["bookmarked"] = self.db.bookmarks.find_one({"_id": {"user": self.user, "article": row["_id"]}}, {"_id": 1}) is not None
        base = safe_url(row.get("download", {}).get("final_url")) or result["url"]
        parsed = row.get("parse", {})
        result["html"] = sanitize(row.get("cooked") or parsed.get("html"), base)
        result["parse_status"] = parsed.get("status", "pending")
        return result
