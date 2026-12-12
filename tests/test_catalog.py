import unittest
from unittest.mock import patch
from copy import deepcopy

import mongomock
import catalog
import deck
import commands
from dashboard.server import DashboardData


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().deck
        self.db.subscriptions.insert_many([
            {"_id": "Digg", "display_name": "Digg.com", "section": "News",
             "format": "RSS", "urls": ["https://digg.example/rss"]},
            {"_id": "12", "section": "News", "format": "RSS",
             "urls": ["https://12.example/rss"]},
        ])
        self.db.subscriptions.create_index("urls", unique=True)
        self.article = self.db.articles.insert_one({
            "sources": ["Digg", "12", "Deleted"],
            "read_seq": {"Digg": 7, "12": 2, "Deleted": 4},
            "raw_html": b"original", "cooked": "<p>content</p>",
            "download": {"status": "succeeded"}, "url": "https://example.org/a"
        }).inserted_id
        self.db.read_state.insert_many([
            {"_id": {"user": "mbligh", "source": "Digg"}, "user": "mbligh",
             "source": "Digg", "read_through": 5, "read_ranges": [[7, 9]]},
            {"_id": {"user": "other", "source": "Deleted"}, "user": "other",
             "source": "Deleted", "read_through": 3, "read_ranges": [[5, 5]]},
        ])
        self.db.read_counters.insert_many([
            {"_id": "12", "next": 2}, {"_id": "Digg", "next": 10},
            {"_id": "Deleted", "next": 5}])

    def assert_migrated(self):
        db = self.db
        active = {s.name: s for s in deck.configured_sources(db)}
        self.assertEqual(set(active), {"Digg.com", "12"})
        digg, numeric = active["Digg.com"], active["12"]
        retired = db.retired_sources.find_one({"name": "Deleted"})["_id"]
        self.assertEqual((numeric.id, retired, digg.id), (1, 2, 3))
        row = db.articles.find_one({"_id": self.article})
        self.assertEqual(row["sources"], [3, 1, 2])
        self.assertEqual(row["read_seq"], {"3": 7, "1": 2, "2": 4})
        self.assertEqual(row["raw_html"], b"original")
        self.assertEqual(row["cooked"], "<p>content</p>")
        self.assertTrue(digg.rss_filter({"kicker": "SPONSORED"}))
        self.assertEqual(db.read_state.count_documents({}), 2)
        self.assertEqual(db.read_state.find_one({"source": 3})["read_ranges"], [[7, 9]])
        self.assertEqual(db.read_state.find_one({"source": 2})["user"], "other")
        self.assertEqual(db.read_counters.find_one({"_id": 3})["next"], 10)
        data = DashboardData(db)
        self.assertTrue(data.detail(str(self.article))["read"])
        self.assertEqual(data.sources()["source_names"], {1: "12", 2: "Deleted", 3: "Digg.com"})
        data.change_source(3, "rename", new_name="Tech. / $")
        self.assertEqual(data.sources()["source_names"][3], "Tech. / $")
        self.assertTrue(data.detail(str(self.article))["read"])
        self.assertEqual(db.articles.find_one({"_id": self.article}), row)
        self.assertEqual(catalog.allocate(db, "sources"), 4)

    def test_preview_and_apply(self):
        before = deepcopy(list(self.db.articles.find()))
        self.assertEqual(catalog.migrate(self.db)["status"], "preview")
        self.assertEqual(list(self.db.articles.find()), before)
        self.assertIsNone(self.db.schema.find_one())
        with self.assertRaisesRegex(RuntimeError, "migration required"):
            DashboardData(self.db)
        self.assertEqual(catalog.migrate(self.db, apply=True)["status"], "migrated")
        self.assertEqual(catalog.migrate(self.db, apply=True)["status"], "already migrated")
        self.assert_migrated()

    def test_resume_after_subscription_delete(self):
        with patch.object(self.db.subscriptions, "replace_one", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                catalog.migrate(self.db, apply=True)
        self.assertEqual(self.db.schema.find_one()["version"], 1)
        self.assertEqual(self.db.subscriptions.count_documents({}), 1)
        with self.assertRaises(RuntimeError):
            deck.configured_sources(self.db)
        catalog.migrate(self.db, apply=True)
        self.assert_migrated()

    def test_index_after_rename_and_folder_rename_only_modify_catalog(self):
        catalog.migrate(self.db, apply=True)
        data = DashboardData(self.db)
        before_subs = list(self.db.subscriptions.find())
        before_article = self.db.articles.find_one()
        folder = self.db.folders.find_one({"name": "News"})
        data.change_source(folder["_id"], "rename-folder", new_name="Headlines")
        self.assertEqual(list(self.db.subscriptions.find()), before_subs)
        self.assertEqual(self.db.articles.find_one(), before_article)
        data.change_source(3, "rename", new_name="Renamed Digg")
        source = next(s for s in deck.configured_sources(self.db) if s.id == 3)
        self.assertEqual(source.section, "Headlines")
        source.entries = [deck.Entry(source, "new", "New article", link="https://example.org/new")]
        deck.Source.update(source, db=self.db)
        self.assertEqual(self.db.articles.find_one({"url": "https://example.org/new"})["sources"], [3])
        data.change_source(3, "delete")
        self.assertEqual(data.sources()["source_names"][3], "Renamed Digg")
        new = catalog.insert_source(self.db, "Renamed Digg", ["https://digg.example/rss"],
                                    "Headlines", format="RSS")
        self.assertEqual(new, 4)

    def test_cli_resolves_new_name_to_id(self):
        catalog.migrate(self.db, apply=True)
        DashboardData(self.db).change_source(3, "rename", new_name="New Digg")
        with patch.object(deck, "get_database", return_value=self.db), patch("pipeline.download", return_value=0) as download:
            self.assertEqual(commands.main("download", ["New Digg", "--limit", "2"]), 0)
            self.assertEqual(download.call_args.args[1], [3])
            with self.assertRaises(SystemExit):
                commands.main("download", ["Digg"])
