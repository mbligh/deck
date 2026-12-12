import unittest
from unittest.mock import patch
import mongomock
import feedparser
import health
import deck


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().deck
        self.db.subscriptions.insert_many([
            {"_id": 1, "name": "Empty", "urls": ["https://example.org/rss"]},
            {"_id": 2, "name": "Blocked", "urls": []},
            {"_id": 3, "name": "Unknown", "urls": []},
        ])
        self.source = deck.SourceRSS("Empty", ["https://example.org/rss"])
        self.source.id = 1

    def rows(self):
        return {r["id"]: r for r in health.report(self.db)}

    def test_empty_and_download_errors(self):
        self.db.articles.insert_one({"sources": [2, 2], "download": {"status": "failed", "error": "HTTP 403"}})
        self.assertEqual(self.rows()[1]["diagnosis"], "No articles; index unverified")
        with patch("deck.feedparser.parse", return_value=feedparser.parse(b'<rss version="2.0"><channel><title>Empty</title></channel></rss>')):
            health.index_source(self.source, self.db)
        rows = self.rows()
        self.assertEqual(rows[1]["diagnosis"], "Empty feed")
        self.assertEqual(rows[2]["diagnosis"], "Download failed")
        self.assertEqual(rows[2]["errors"][0]["count"], 1)
        self.assertEqual(rows[2]["errors"][0]["error"], "HTTP 403")

    def test_non_feed_and_404(self):
        for response, label in [(feedparser.parse(b"<html></html>"), "Response is not an RSS/Atom feed"),
                                (feedparser.FeedParserDict(status=404, entries=[]), "HTTP 404")]:
            with patch("deck.feedparser.parse", return_value=response):
                with self.assertRaises(RuntimeError):
                    health.index_source(self.source, self.db)
            row = self.rows()[1]
            self.assertEqual(row["diagnosis"], "Index failed")
            self.assertEqual(row["feeds"][0]["error"], label)

    def test_preview_is_read_only(self):
        with patch("deck.feedparser.parse", return_value=feedparser.parse(b'<rss version="2.0"><channel/></rss>')):
            health.index_source(self.source, self.db, dry_run=True)
        self.assertEqual(self.db.index_health.count_documents({}), 0)

    def test_partial_feed(self):
        self.source.urls.append("https://example.org/missing")
        self.db.subscriptions.update_one({"_id": 1}, {"$set": {"urls": self.source.urls}})
        with patch("deck.feedparser.parse", side_effect=[feedparser.parse(b'<rss version="2.0"><channel/></rss>'), feedparser.FeedParserDict(status=404, entries=[])]):
            with self.assertRaises(RuntimeError):
                health.index_source(self.source, self.db)
        self.assertEqual([f["status"] for f in self.rows()[1]["feeds"]], ["succeeded", "failed"])

if __name__ == "__main__":
    unittest.main()
