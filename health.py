"""Bounded, read-only health reporting and index attempt telemetry."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit
from urllib.error import URLError


class FeedError(RuntimeError):
    """Controlled, credential-free feed diagnostic."""


def stamp():
    return datetime.now(timezone.utc)


def error_label(exc):
    # Never store arbitrary exception messages (may contain credentials or bodies).
    status = getattr(getattr(exc, "response", None), "status_code", None)
    status = status or getattr(exc, "code", None)
    if isinstance(status, int) and 400 <= status <= 599:
        return f"HTTP {status}"
    if isinstance(exc, FeedError):
        return str(exc)[:200]
    if isinstance(exc, URLError) and isinstance(exc.reason, BaseException):
        return type(exc.reason).__name__
    return type(exc).__name__


def key(source, url=None):
    return {"source": source.id, "endpoint": sha256(url.encode()).hexdigest() if url is not None else "index"}


def begin(db, source, url=None):
    token = stamp()
    if db is not None:
        db.index_health.update_one({"_id": key(source, url)}, {"$set": {
            "last_attempt": token, "status": "running", "error": None},
            "$unset": {"received": "", "accepted": "", "http_status": "", "indexed": "", "completed": ""}}, upsert=True)
    return token


def finish(db, source, token, status, url=None, **details):
    if db is None:
        return
    fields = {"status": status, "completed": stamp(), "error": None, **details}
    if status == "succeeded":
        fields["last_success"] = fields["completed"]
    db.index_health.update_one({"_id": key(source, url), "last_attempt": token}, {"$set": fields})


def index_source(source, db, *, dry_run=False):
    if dry_run:
        return source.update(db=db, dry_run=True)
    token = begin(db, source)
    try:
        count = source.update(db=db)
    except Exception as exc:
        finish(db, source, token, "failed", error=error_label(exc))
        raise
    finish(db, source, token, "succeeded", indexed=count)
    return count


def date(value):
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return None


def public_url(url):
    # Hide userinfo, query values and fragments; endpoint identity uses the full URL.
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}{parts.path}" + ("?[redacted]" if parts.query else "")
    except ValueError:
        return "(invalid URL)"


def report(db):
    subscriptions = list(db.subscriptions.find({}, {"name": 1, "urls": 1, "format": 1, "folder_id": 1}))
    folders = {r["_id"]: r["name"] for r in db.folders.find({}, {"name": 1})}
    states = {(r["_id"]["source"], r["_id"]["endpoint"]): r for r in db.index_health.find()}
    counts = defaultdict(Counter)
    errors = defaultdict(Counter)
    last_attempt = {}
    # Project metadata only; no large raw/cooked fields cross the network.
    for article in db.articles.find({}, {"sources": 1, "download.status": 1, "download.error": 1,
                                         "download.last_attempt": 1, "parse.status": 1}):
        download = article.get("download", {})
        status = download.get("status", "unknown")
        for source in set(article.get("sources", [])):
            counts[source][status] += 1
            if status in ("failed", "retry"):
                errors[source][(status, str(download.get("error") or "Unknown")[:200])] += 1
            if status == "succeeded" and article.get("parse", {}).get("status") == "failed":
                counts[source]["parse_failed"] += 1
            attempt = date(download.get("last_attempt"))
            if attempt and attempt > last_attempt.get(source, ""):
                last_attempt[source] = attempt
    def outcome(row):
        return {"status": row.get("status", "unknown"), "error": row.get("error"),
                "last_attempt": date(row.get("last_attempt")), "last_success": date(row.get("last_success")),
                "completed": date(row.get("completed")), "indexed": row.get("indexed"),
                "received": row.get("received"), "accepted": row.get("accepted"),
                "http_status": row.get("http_status")}
    result = []
    for sub in sorted(subscriptions, key=lambda row: row["name"].casefold()):
        sid = sub["_id"]
        c = counts[sid]
        index = outcome(states.get((sid, "index"), {}))
        feeds = []
        for url in sub.get("urls", []):
            row = states.get((sid, sha256(url.encode()).hexdigest()), {})
            feeds.append({"url": public_url(url), **outcome(row)})
        total = sum(n for status, n in c.items() if status != "parse_failed")
        if not total:
            if index["status"] == "succeeded" and feeds and all(f["status"] == "succeeded" and f["received"] == 0 for f in feeds):
                diagnosis = "Empty feed"
            elif index["status"] == "failed":
                diagnosis = "Index failed"
            elif index["status"] == "succeeded":
                diagnosis = "No accepted articles"
            else:
                diagnosis = "No articles; index unverified"
        elif not c["succeeded"]:
            diagnosis = "Download failed" if c["failed"] == total else "No available articles"
        elif index["status"] == "failed" or c["failed"] or c["retry"] or c["parse_failed"]:
            diagnosis = "Partial failure"
        else:
            diagnosis = "Available"
        result.append({"id": sid, "name": sub["name"], "folder": folders.get(sub.get("folder_id"), ""),
                       "diagnosis": diagnosis, "total": total, "counts": dict(c), "index": index,
                       "feeds": feeds, "last_download_attempt": last_attempt.get(sid),
                       "errors": [{"status": status, "error": error, "count": n}
                                  for (status, error), n in errors[sid].most_common()]})
    return result
