"""Small stable-ID catalog, and offline resumable migration from named keys."""
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

DEFAULT_FOLDERS = ("News", "Technology", "Other", "Other sources")
SCHEMA = "numeric_catalog"


def validate_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 100
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("Invalid name")
    return name.strip()


def require_ready(db):
    if (db.schema.find_one({"_id": SCHEMA}) or {}).get("version") != 2:
        raise RuntimeError("Numeric catalog migration required: stop Deck writers and run ./migrate_catalog --apply")


def allocate(db, kind):
    return db.catalog_counters.find_one_and_update(
        {"_id": kind}, {"$inc": {"next": 1}}, upsert=True,
        return_document=ReturnDocument.AFTER)["next"]


def folder_id(db, name):
    name = validate_name(name)
    row = db.folders.find_one({"name_key": name.casefold()})
    if row is not None:
        return row["_id"]
    identifier = allocate(db, "folders")
    try:
        db.folders.insert_one({"_id": identifier, "name": name, "name_key": name.casefold()})
    except DuplicateKeyError:
        row = db.folders.find_one({"name_key": name.casefold()})
        if row is None:
            raise
        return row["_id"]
    return identifier


def insert_source(db, name, urls, section, **fields):
    name = validate_name(name)
    identifier = allocate(db, "sources")
    db.subscriptions.insert_one({"_id": identifier, "name": name,
        "name_key": name.casefold(), "folder_id": folder_id(db, section),
        "urls": urls, **fields})
    return identifier


def ensure_indexes(db):
    db.folders.create_index("name_key", unique=True)
    db.subscriptions.create_index("name_key", unique=True)
    db.subscriptions.create_index("urls", unique=True)


def source_names(db):
    names = {r["_id"]: r["name"] for r in db.retired_sources.find({}, {"name": 1})}
    names.update({r["_id"]: r["name"] for r in db.subscriptions.find({}, {"name": 1})})
    return names


def migration_plan(db):
    if any(db[name].find_one() for name in ("folders", "retired_sources", "catalog_counters")):
        raise RuntimeError("Unexpected existing catalog data without a migration checkpoint")
    rows = list(db.subscriptions.find())
    if any(not isinstance(r["_id"], str) for r in rows):
        raise RuntimeError("Unexpected numeric subscriptions without a migration checkpoint")
    labels = {r["_id"]: validate_name(r.get("display_name") or r["_id"]) for r in rows}
    if len({v.casefold() for v in labels.values()}) != len(labels):
        raise ValueError("Duplicate active source names; resolve before migration")
    folders = sorted({r.get("section", "Other sources") for r in rows}, key=str.casefold)
    if len({v.casefold() for v in folders}) != len(folders):
        raise ValueError("Ambiguous folder names; resolve before migration")
    names = set(labels)
    for r in db.articles.find({}, {"sources": 1, "read_seq": 1}):
        names.update(r.get("sources", []))
        names.update(r.get("read_seq", {}))
    names.update(r["_id"] for r in db.read_counters.find({}, {"_id": 1}))
    names.update(r["source"] for r in db.read_state.find({}, {"source": 1}))
    if any(not isinstance(n, str) for n in names):
        raise RuntimeError("Unexpected numeric references without migration checkpoint")
    return {"_id": SCHEMA, "version": 1, "subscriptions": rows,
            "sources": [{"old": n, "id": i} for i, n in enumerate(sorted(names), 1)],
            "folders": [{"name": n, "id": i} for i, n in enumerate(folders, 1)]}


def migrate(db, *, apply=False, progress=None):
    """Run with all other Deck processes stopped. Checkpoint makes retries safe."""
    plan = db.schema.find_one({"_id": SCHEMA})
    if plan and plan.get("version") == 2:
        return {"status": "already migrated"}
    if plan is None:
        plan = migration_plan(db)
        if apply:
            db.schema.insert_one(plan)
    summary = {"status": "preview", "sources": len(plan["sources"]),
               "folders": len(plan["folders"]), "articles": db.articles.count_documents({})}
    if not apply:
        return summary
    ids = {r["old"]: r["id"] for r in plan["sources"]}
    folders = {r["name"]: r["id"] for r in plan["folders"]}
    active = {r["_id"]: r for r in plan["subscriptions"]}
    # Each article conversion is atomic. A marker disambiguates numeric-looking old names.
    processed = 0
    while True:
        batch = list(db.articles.find({"source_schema": {"$ne": 2}},
                    {"sources": 1, "read_seq": 1}).limit(250))
        if not batch:
            break
        for row in batch:
            fields = {"sources": [ids[n] for n in row.get("sources", [])], "source_schema": 2}
            if "read_seq" in row:
                fields["read_seq"] = {str(ids[n]): v for n, v in row["read_seq"].items()}
            db.articles.update_one({"_id": row["_id"], "source_schema": {"$ne": 2}}, {"$set": fields})
        processed += len(batch)
        if progress:
            progress(f"Converted {processed} article references this run")
    # Copy before deleting old immutable IDs. Replaying a checkpoint is harmless.
    for row in list(db.read_state.find({"source": {"$type": "string"}})):
        old = row["_id"]
        row["source"] = ids[row["source"]]
        row["_id"] = {"user": row["user"], "source": row["source"]}
        db.read_state.replace_one({"_id": row["_id"]}, row, upsert=True)
        db.read_state.delete_one({"_id": old})
    for row in list(db.read_counters.find({"_id": {"$type": "string"}})):
        old = row["_id"]
        row["_id"] = ids[old]
        db.read_counters.replace_one({"_id": row["_id"]}, row, upsert=True)
        db.read_counters.delete_one({"_id": old})
    for name, identifier in folders.items():
        db.folders.replace_one({"_id": identifier},
            {"_id": identifier, "name": name, "name_key": name.casefold()}, upsert=True)
    for old, identifier in ids.items():
        if old not in active:
            db.retired_sources.replace_one({"_id": identifier}, {"_id": identifier, "name": old}, upsert=True)
            continue
        row = dict(active[old])
        name = validate_name(row.pop("display_name", None) or old)
        row.update(_id=identifier, name=name, name_key=name.casefold(),
                   folder_id=folders[row.pop("section", "Other sources")])
        # Keep the old Digg-specific rule independent of the mutable label.
        if old == "Digg":
            row["rss_filter"] = "digg"
        # Existing unique URLs index means the old row must be removed first.
        # The full original is durable in the checkpoint before that happens.
        db.subscriptions.delete_one({"_id": old})
        db.subscriptions.replace_one({"_id": identifier}, row, upsert=True)
    for kind, end in (("sources", len(ids)), ("folders", len(folders))):
        db.catalog_counters.update_one({"_id": kind}, {"$max": {"next": end}}, upsert=True)
    ensure_indexes(db)
    db.schema.replace_one({"_id": SCHEMA}, {"_id": SCHEMA, "version": 2})
    return {**summary, "status": "migrated"}
