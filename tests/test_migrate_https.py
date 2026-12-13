import importlib.machinery
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch, Mock

import mongomock

loader = importlib.machinery.SourceFileLoader("migrate_https", str(Path(__file__).resolve().parents[1] / "migrate_https"))
spec = importlib.util.spec_from_loader(loader.name, loader)
migration = importlib.util.module_from_spec(spec)
loader.exec_module(migration)


class HttpsMigrationTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().deck
        self.db.schema.insert_one({"_id": "numeric_catalog", "version": 2})
        self.db.subscriptions.insert_many([
            {"_id": 1, "name": "Mixed", "format": "RSS", "folder_id": 9,
             "urls": ["http://example.com/a", "http://example.com/b", "http://example.com/c"]},
            {"_id": 2, "name": "Existing", "format": "RSS", "urls": ["https://example.com/c"]},
            {"_id": 3, "name": "Other", "format": "RSS", "urls": ["http://example.org/feed"]},
        ])
        self.db.articles.insert_one({"sources": [1], "url": "http://example.com/story"})
        self.probe = lambda url: "HTTP 403" if url.endswith("/b") else None

    def test_preview_and_apply_preserve_source_identity(self):
        before = list(self.db.subscriptions.find())
        self.assertEqual(migration.migrate(self.db, sources=["Mixed"], probe=self.probe),
                         {"would_migrate": 1, "failed": 1, "conflicts": 1})
        self.assertEqual(list(self.db.subscriptions.find()), before)
        self.assertEqual(migration.migrate(self.db, apply=True, sources=["Mixed"], probe=self.probe),
                         {"migrated": 1, "failed": 1, "conflicts": 1})
        self.assertEqual(self.db.subscriptions.find_one({"_id": 1})["urls"],
                         ["https://example.com/a", "http://example.com/b", "http://example.com/c"])
        self.assertEqual(self.db.subscriptions.find_one({"_id": 1})["folder_id"], 9)
        self.assertEqual(self.db.subscriptions.find_one({"_id": 3}), before[2])
        self.assertEqual(self.db.articles.find_one()["sources"], [1])

    def test_concurrent_source_edit_not_overwritten(self):
        def probe(url):
            self.db.subscriptions.update_one({"_id": 3}, {"$set": {"urls": ["https://changed.test/feed"]}})
            return None
        self.assertEqual(migration.migrate(self.db, apply=True, sources=["Other"], probe=probe)["conflicts"], 1)
        self.assertEqual(self.db.subscriptions.find_one({"_id": 3})["urls"], ["https://changed.test/feed"])

    def test_validation_rejects_nonfeeds_and_http_errors(self):
        url = "https://example.org/feed"
        for raw, code, expected in [
            (b'<rss version="2.0"><channel><title>News</title></channel></rss>', 200, None),
            (b"<html>Not RSS</html>", 200, "not an RSS/Atom feed"),
            (b"", 403, "HTTP 403"),
        ]:
            def run(cmd, **kwargs):
                self.assertIn("=https", cmd)
                self.assertEqual(cmd[cmd.index("--proto-redir") + 1], "=https")
                Path(cmd[cmd.index("--output") + 1]).write_bytes(raw)
                return Mock(returncode=0, stdout=f"{code}\n{url}\napplication/rss+xml".encode())
            with patch.object(migration.subprocess, "run", side_effect=run):
                self.assertEqual(migration.validate(url), expected)
