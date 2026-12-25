"""Compact per-user, per-source sequence state for read and archive flags."""
from pymongo import ReturnDocument

USER = "mbligh"


def contains(state, seq):
    return seq <= state.get("read_through", 0) or any(
        lo <= seq <= hi for lo, hi in state.get("read_ranges", []))


def change(state, seq, read):
    """Canonicalize disjoint inclusive ranges; removing a point splits a range."""
    intervals = [list(r) for r in state.get("read_ranges", [])]
    through = state.get("read_through", 0)
    if through:
        intervals.append([1, through])
    if read:
        intervals.append([seq, seq])
    else:
        intervals = [part for lo, hi in intervals for part in
                     ([[lo, hi]] if not lo <= seq <= hi else
                      ([[lo, seq - 1]] if lo < seq else []) + ([[seq + 1, hi]] if seq < hi else []))]
    merged = []
    for lo, hi in sorted(intervals):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    through = merged.pop(0)[1] if merged and merged[0][0] == 1 else 0
    return {"read_through": through, "read_ranges": merged}


class ReadState:
    def __init__(self, db, user=USER, *, collection="read_state"):
        self.db = db
        self.user = user
        self.collection = db[collection]

    def snapshot(self, *, allocate=True):
        # Metadata only: sequence allocation is lazy, when downloaded articles
        # first become visible. Reserve contiguous blocks per source.
        rows = list(self.db.articles.aggregate([
            {"$match": {"download.status": "succeeded"}},
            {"$project": {"sources": 1, "read_seq": 1, "download.completed": 1, "inserted": 1}},
            {"$sort": {"download.completed": 1, "inserted": 1, "_id": 1}}]))
        if allocate:
            self.allocate(rows)
        return rows, self.states()

    def allocate(self, rows):
        """Assign missing sequences in just the supplied article metadata."""
        missing = {}
        for row in rows:
            seqs = row.setdefault("read_seq", {})
            for name in set(row.get("sources", [])):
                if str(name) not in seqs:
                    missing.setdefault(name, []).append(row)
        for name, pending in missing.items():
            field = "read_seq." + str(name)
            for start in range(0, len(pending), 250):
                batch = pending[start:start + 250]
                end = self.db.read_counters.find_one_and_update(
                    {"_id": name}, {"$inc": {"next": len(batch)}},
                    upsert=True, return_document=ReturnDocument.AFTER)["next"]
                branches = []
                for n, row in enumerate(batch, end - len(batch) + 1):
                    row["read_seq"][str(name)] = n
                    branches.append({"case": {"$eq": ["$_id", row["_id"]]}, "then": n})
                result = self.db.articles.update_many(
                    {"_id": {"$in": [row["_id"] for row in batch]}, field: {"$exists": False}},
                    [{"$set": {field: {"$switch": {"branches": branches, "default": None}}}}])
                if result.matched_count != len(batch):
                    # Another process assigned a sequence first; reload actual values.
                    actual = {r["_id"]: r.get("read_seq", {}) for r in self.db.articles.find(
                        {"_id": {"$in": [r["_id"] for r in batch]}}, {"read_seq": 1})}
                    for row in batch:
                        row["read_seq"] = actual.get(row["_id"], {})
        return rows

    def states(self):
        return {str(r["source"]): r for r in self.collection.find({"user": self.user})}

    @staticmethod
    def is_set(row, states):
        return any(contains(states.get(name, {}), seq)
                   for name, seq in row.get("read_seq", {}).items())

    is_read = is_set  # Existing read-state callers.

    def set(self, name, seq, read):
        key = {"_id": {"user": self.user, "source": name}}
        old = self.collection.find_one(key) or {}
        previous = contains(old, seq)
        if previous != read:
            self.collection.update_one(key, {"$set": {"user": self.user, "source": name, **change(old, seq, read)}}, upsert=True)
        return previous

    def mark_all(self, rows, names):
        maxima = {}
        for row in rows:
            for name, seq in row.get("read_seq", {}).items():
                name = int(name)
                if not names or name in names:
                    maxima[name] = max(seq, maxima.get(name, 0))
        for name, seq in maxima.items():
            key = {"_id": {"user": self.user, "source": name}}
            old = self.collection.find_one(key) or {}
            through = max(seq, old.get("read_through", 0))
            ranges = [[max(lo, through + 1), hi] for lo, hi in old.get("read_ranges", []) if hi > through]
            self.collection.update_one(key, {"$set": {"user": self.user, "source": name, "read_through": through, "read_ranges": ranges}}, upsert=True)

