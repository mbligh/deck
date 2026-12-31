"""Exercise the Android request paths with only deck-android's grants."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import mongomock
from dashboard.read_state import ReadState
from dashboard.server import DashboardData

module = importlib.util.spec_from_file_location("atlas_reader",
    Path(__file__).resolve().parents[1] / "android/app/src/atlas/python/atlas_reader.py")
atlas = importlib.util.module_from_spec(module)
module.loader.exec_module(atlas)


class AndroidReaderTest(unittest.TestCase):
    def setUp(self):
        self.db = db = mongomock.MongoClient().deck
        db.schema.insert_one({"_id": "numeric_catalog", "version": 2})
        db.folders.insert_one({"_id": 1, "name": "News"})
        db.subscriptions.insert_many([
            {"_id": 1, "folder_id": 1, "name": "Feed", "format": "RSS", "urls": ["https://example.org"]},
            {"_id": 2, "folder_id": 1, "name": "Hidden", "exclude_from_all": True}])
        self.id = str(db.articles.insert_one({"sources": [1], "read_seq": {"1": 1}, "title": "Mobile",
            "download": {"status": "succeeded"}, "cooked": "<p>Text</p><script>alert(1)</script>"}).inserted_id)
        db.articles.insert_one({"sources": [2], "read_seq": {"2": 1}, "title": "Hidden",
                                "download": {"status": "succeeded"}})
        with patch.object(atlas, "connect", return_value=db):
            self.client = atlas.Client("fixture")

    def request(self, path, body=None):
        response = json.loads(self.client.request(json.dumps({"id": 42, "path": path, "body": body})))
        self.assertEqual(response["id"], 42)
        self.assertNotIn("error", response)
        return response["data"]

    def test_mobile_and_desktop_share_state(self):
        before = {n: list(self.db[n].find()) for n in self.db.list_collection_names()}
        self.assertEqual(self.request("/api/sources")["total"], 1)
        self.assertEqual(self.request("/api/source-rss?id=1")["name"], "Feed")
        self.assertEqual([a["id"] for a in self.request("/api/articles")["articles"]], [self.id])
        self.assertEqual(self.request("/api/articles/" + self.id)["html"], "<p>Text</p>")
        self.request("/api/read", {"id": self.id, "read": True})
        self.request("/api/bookmark", {"id": self.id, "bookmarked": True})
        self.request("/api/archive", {"id": self.id, "archived": True})
        self.assertEqual(self.request("/api/refresh?view=unarchived&limit=500")["articles"], [])
        self.assertTrue(self.request("/api/articles?view=bookmarked")["articles"][0]["archived"])
        self.request("/api/archive", {"action": "all", "folder_id": 1})
        self.request("/api/read", {"action": "all", "sources": [1]})
        for name, rows in before.items():
            self.assertEqual(list(self.db[name].find()), rows)
        self.assertEqual(set(self.db.list_collection_names()) - set(before),
                         {"archive_state", "bookmarks", "read_state"})
        desktop = DashboardData(self.db)
        detail = desktop.detail(self.id)
        self.assertTrue(detail["archived"] and detail["read"] and detail["bookmarked"])
        desktop.change_archive({"id": self.id, "archived": False})
        self.assertFalse(self.request("/api/articles/" + self.id)["archived"])

    def test_no_privileged_writes_or_raw_queries(self):
        self.db.articles.update_many({}, {"$unset": {"read_seq": ""}})
        self.request("/api/sources")
        detail = self.request("/api/articles/" + self.id)
        self.assertEqual(detail["html"], "<p>Text</p>")
        self.assertFalse(detail["state_ready"])
        for path, body in [("/api/archive", {"id": self.id, "archived": True}),
                           ("/api/source-action", {"action": "delete", "id": 1}),
                           ("/api/query", {"collection": "articles"})]:
            self.assertIn("error", json.loads(self.client.request(json.dumps({"id": 1, "path": path, "body": body}))))
        self.assertFalse(self.db.read_counters.find_one())
        self.assertFalse(self.db.archive_state.find_one())
        ReadState(self.db).allocate_pending({1})
        self.assertTrue(self.request("/api/articles/" + self.id)["state_ready"])
        self.request("/api/archive", {"id": self.id, "archived": True})
        self.assertNotIn("read_seq", self.db.articles.find_one({"sources": 2}))

    def test_concurrent_edits_merge(self):
        state = ReadState(self.db)
        state.set(1, 1, True)
        original = state.collection.find_one
        def stale(*args):
            row = original(*args)
            state.collection.update_one({"source": 1}, {"$set": {"read_through": 2}})
            return row
        with patch.object(state.collection, "find_one", side_effect=stale):
            state.set(1, 3, True)
        self.assertEqual(original({"source": 1})["read_through"], 3)
