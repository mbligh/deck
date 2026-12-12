import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import mongomock
from pymongo.errors import DuplicateKeyError
import deck
import catalog


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient(tz_aware=True).deck
        self.patch = patch.object(deck, "get_database", return_value=self.db)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_all_sources(self):
        sources = deck.load_sources()
        self.assertEqual(len(sources), 9)
        source_lookup = {source.name: source for source in sources}
        self.assertEqual(len(source_lookup["BBC"].urls), 6)
        self.assertEqual(source_lookup["Bloomberg"].urls, ["https://www.bloomberg.com/feeds/business/news.rss"])
        self.assertNotIn("Rugby", source_lookup)
        self.assertFalse(any(name.startswith("iplayer ") for name in source_lookup))
        self.assertIn("Car Talk", source_lookup)
        self.assertIn("LiveAuctioneers", source_lookup)

    def test_atlas_subscriptions_are_authoritative(self):
        with self.assertRaises(RuntimeError):
            deck.configured_sources(self.db)
        self.db.subscriptions.insert_one({
            "_id": "Dynamic feed", "format": "RSS",
            "urls": ["https://example.com/rss"], "section": "Custom",
            "time_enabled": False,
        })
        catalog.migrate(self.db, apply=True)
        sources = deck.configured_sources(self.db)
        self.assertEqual([source.name for source in sources], ["Dynamic feed"])
        self.assertIsInstance(sources[0], deck.SourceRSS)
        self.assertEqual(sources[0].urls, ["https://example.com/rss"])
        self.assertEqual(sources[0].section, "Custom")
        self.assertFalse(sources[0].time_enabled)
        self.db.subscriptions.delete_one({"name": "Dynamic feed"})
        self.assertEqual(deck.configured_sources(self.db), [])

    def test_atomic_upsert(self):
        source = deck.Source("Example", "https://example.com")
        source.entries = [deck.Entry(source, "id", "First", link="https://example.com/a")]
        source.update()
        first = self.db.articles.find_one()
        source.entries = [deck.Entry(source, "id", "Second", link="https://EXAMPLE.com/a#fragment")]
        source.update()
        self.assertEqual(self.db.articles.count_documents({}), 1)
        second = self.db.articles.find_one()
        self.assertEqual(second["title"], "Second")
        self.assertEqual(second["inserted"], first["inserted"])
        self.assertEqual(second["time"], first["time"])
        with self.assertRaises(DuplicateKeyError):
            self.db.articles.insert_one({"url": "https://example.com/a"})
        self.assertEqual(source.find_latest_record()["title"], "Second")

    def test_publication_time_and_unicode(self):
        source = deck.SourceRSS("Example", "https://example.com")
        parsed = deck.feedparser.parse(
                "<rss version='2.0'><channel><item><guid>test</guid>"
                "<title>Café</title><link>https://example.com/a</link>"
                "<description>Résumé</description>"
                "<pubDate>Wed, 09 Dec 2026 12:00:00 GMT</pubDate>"
                "</item></channel></rss>"
        )
        with patch("deck.feedparser.parse", return_value=parsed):
            source.update()
        row = self.db.articles.find_one()
        self.assertEqual(row["title"], "Café")
        self.assertEqual(row["summary"], "Résumé")
        self.assertEqual(row["time"], datetime.datetime(2026, 12, 9, 12, tzinfo=datetime.timezone.utc))

    def test_partial_feed_failure(self):
        source = deck.SourceRSS("Example", ["https://example.com/bad", "https://example.com/good"])
        good = deck.feedparser.parse("<rss version='2.0'><channel><item><title>Good</title><link>https://example.com/a</link></item></channel></rss>")
        with patch("deck.feedparser.parse", side_effect=[{"status": 403}, good]):
            with self.assertRaisesRegex(RuntimeError, "1 of 2 feeds failed"):
                source.update()
        self.assertEqual(self.db.articles.count_documents({}), 1)

    def test_auction_id(self):
        source = deck.SourceLiveAuctioneers("Auctions", "https://example.com")
        source.entries = [deck.EntryLiveAuctioneers(source, {
            "itemId": 123, "sellerId": 1, "catalogId": 2,
            "photos": ["photo"], "title": "Chair"
        })]
        deck.Source.update(source)
        self.assertEqual(self.db.articles.find_one()["source_metadata"]["id"], "123")

    def test_export_roundtrip(self):
        original = {"id": "example", "time": datetime.datetime.now(datetime.timezone.utc), "urls": ["one", "two"]}
        self.db.Example.insert_one(original)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export"
            deck.export_collection(self.db.Example, path)
            deck.import_collection(path, self.db.Restored)
            self.assertEqual(self.db.Example.find_one(), self.db.Restored.find_one())
            with self.assertRaises(ValueError):
                deck.import_collection(path, self.db.Restored, drop=True)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        deck.get_database.cache_clear()
        self.addCleanup(deck.get_database.cache_clear)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        self.path = home / ".mongodb" / "deck"
        self.path.parent.mkdir()
        home_patch = patch("deck.Path.home", return_value=home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def test_missing_uri(self):
        with self.assertRaisesRegex(RuntimeError, "Cannot read MongoDB credentials"):
            deck.get_database()

    def test_invalid_uri(self):
        self.path.write_text("not a URI", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Expected a MongoDB connection URI"):
            deck.get_database()

    def test_database_selection(self):
        self.path.write_text("mongodb+srv://example.invalid\n", encoding="utf-8")
        with patch("deck.pymongo.MongoClient") as client:
            self.assertIs(deck.get_database(), client.return_value["deck"])
            deck.get_database()
            client.assert_called_once_with("mongodb+srv://example.invalid", tz_aware=True)

