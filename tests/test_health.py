import unittest
from unittest.mock import patch, Mock
from pathlib import Path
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

    def test_f1technical_native_curl_feed(self):
        self.source.urls = ["https://www.f1technical.net/rss"]
        self.db.subscriptions.update_one({"_id": 1}, {"$set": {"urls": self.source.urls}})
        def run(cmd, **kwargs):
            self.assertEqual(cmd[0], "curl")
            self.assertNotIn("--user-agent", cmd)
            self.assertIn("--max-filesize", cmd)
            Path(cmd[cmd.index("--output") + 1]).write_bytes(
                b'<rss version="2.0"><channel><title>News</title><item><title>Example</title><link>/news/1</link></item></channel></rss>')
            return Mock(returncode=0, stdout=b"200\nhttps://www.f1technical.net/rss")
        with patch("deck.subprocess.run", side_effect=run):
            parsed = deck.fetch_rss(self.source.urls[0])
            self.assertEqual(parsed.entries[0].link, "https://www.f1technical.net/news/1")
            health.index_source(self.source, self.db)
        self.assertEqual(self.rows()[1]["feeds"][0]["http_status"], 200)
        self.assertEqual(self.rows()[1]["feeds"][0]["accepted"], 1)
        with patch("deck.subprocess.run", return_value=Mock(returncode=0, stdout=b"403\nhttps://www.f1technical.net/rss")):
            with self.assertRaises(RuntimeError):
                health.index_source(self.source, self.db)
        self.assertEqual(self.rows()[1]["feeds"][0]["http_status"], 403)
        self.assertEqual(self.rows()[1]["feeds"][0]["error"], "HTTP 403")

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
