import unittest
from unittest.mock import patch
import mongomock
import pipeline


class ReparseTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().deck
        self.raw = b"<html><p>Article</p></html>"
        self.id = self.db.articles.insert_one({
            "url": "https://example.com/article", "sources": ["Slashdot"],
            "raw_html": self.raw, "download": {"status": "succeeded", "attempts": 1},
            "parse": {"status": "succeeded", "html": "<p>Legacy</p>"}
        }).inserted_id

    def test_reparse(self):
        before = self.db.articles.find_one()
        with patch.object(pipeline.trafilatura, "extract", return_value="<p>New article</p>"):
            counts = pipeline.reparse(self.db, ["Slashdot"])
        self.assertEqual(counts["succeeded"], 1)
        after = self.db.articles.find_one()
        self.assertEqual(after["cooked"], "<p>New article</p>")
        self.assertEqual(after["markdown"], "New article")
        self.assertNotIn("html", after["parse"])
        self.assertEqual(before["download"], after["download"])
        self.assertEqual(before["raw_html"], after["raw_html"])

    def test_reparse_uses_final_url(self):
        self.db.articles.update_one({}, {"$set": {
            "download.final_url": "https://redirect.test/news/item",
            "raw_html": b'<article><p>Article <a href="other">link</a></p></article>'}})
        with patch.object(pipeline.trafilatura, "extract", return_value="<p>New</p>") as extract:
            pipeline.reparse(self.db)
        self.assertIn('href="https://redirect.test/news/other"', extract.call_args.args[0])

    def test_preview_and_scope(self):
        before = self.db.articles.find_one()
        self.assertEqual(pipeline.reparse(self.db, ["BBC"])["succeeded"], 0)
        self.assertEqual(pipeline.reparse(self.db, dry_run=True)["preview"], 1)
        self.assertEqual(self.db.articles.find_one(), before)

    def test_failure(self):
        self.db.articles.update_one({}, {"$set": {"cooked": "old", "markdown": "old"}})
        with patch.object(pipeline.trafilatura, "extract", return_value=None):
            self.assertEqual(pipeline.reparse(self.db)["failed"], 1)
        row = self.db.articles.find_one()
        self.assertNotIn("cooked", row)
        self.assertNotIn("markdown", row)
        self.assertEqual(row["parse"]["status"], "failed")
        self.assertEqual(row["raw_html"], self.raw)

    def test_concurrent_parse(self):
        before = self.db.articles.find_one()
        self.db.articles.update_one({}, {"$set": {"parse.status": "failed"}})
        with patch.object(pipeline.trafilatura, "extract", return_value="<p>New</p>"):
            self.assertEqual(pipeline.parse_article(self.db, before), "changed")
        self.assertNotIn("cooked", self.db.articles.find_one())

    def test_reparse_sorts_metadata_before_fetch(self):
        with patch.object(self.db.articles, "aggregate", wraps=self.db.articles.aggregate) as aggregate:
            with patch.object(self.db.articles, "find_one", wraps=self.db.articles.find_one) as find:
                counts = pipeline.reparse(self.db, dry_run=True, limit=1)
                find.assert_not_called()
        self.assertEqual(counts["preview"], 1)
        stages = aggregate.call_args.args[0]
        self.assertEqual(stages[1], {"$project": {"url": 1, "inserted": 1}})
        self.assertEqual(stages[2], {"$sort": {"inserted": 1, "_id": 1}})
        self.assertEqual(stages[3], {"$limit": 1})

    def test_video_skipped_without_extraction(self):
        self.db.articles.update_one({}, {"$set": {
            "url": "https://www.bbc.co.uk/news/videos/example",
            "cooked": "stale", "markdown": "stale"}})
        with patch.object(pipeline.trafilatura, "extract") as extract:
            counts = pipeline.reparse(self.db)
        extract.assert_not_called()
        self.assertEqual(counts["skipped"], 1)
        row = self.db.articles.find_one()
        self.assertEqual(row["parse"]["status"], "skipped")
        self.assertNotIn("cooked", row)
        self.assertEqual(row["raw_html"], self.raw)

    def test_failure_diagnostic(self):
        import io
        from contextlib import redirect_stderr
        log = io.StringIO()
        with patch.object(pipeline.trafilatura, "extract", side_effect=ValueError("No useful text")):
            with redirect_stderr(log):
                pipeline.reparse(self.db)
        self.assertIn("ValueError: No useful text", log.getvalue())
        self.assertEqual(self.db.articles.find_one()["parse"]["error"], "ValueError: No useful text")


    def test_compaction_preserves_structure_and_reparse(self):
        raw = (b'<html><head><style>.a{color:red}</style><script src="x.js"></script>'
               b'<script type="application/ld+json">{"headline":"Article"}</script>'
               b'<script id="__NEXT_DATA__" type="application/json">{"body":"data"}</script>'
               b'</head><body><script>doSomething()</script><p class="a">Article '
               b'<a href="/x">link</a></p><noscript><img src="/fallback.jpg"></noscript></body></html>')
        self.db.articles.update_one({}, {"$set": {"raw_html": raw, "cooked": "existing", "read_seq": {"Slashdot": 3}}})
        before = self.db.articles.find_one()
        self.assertEqual(pipeline.compact_raw_html(self.db, dry_run=True)["preview"], 1)
        self.assertEqual(before, self.db.articles.find_one())
        self.assertEqual(pipeline.compact_raw_html(self.db)["compacted"], 1)
        row = self.db.articles.find_one()
        self.assertEqual(row["raw_html_encoding"], pipeline.RAW_ENCODING)
        cleaned = pipeline.unpack_raw_html(row)
        for item in (b'application/ld+json', b'__NEXT_DATA__', b'class="a"', b'href="/x"', b'<noscript>'):
            self.assertIn(item, cleaned)
        for item in (b'<style', b'doSomething', b'x.js'):
            self.assertNotIn(item, cleaned)
        for key in ("download", "parse", "cooked", "read_seq"):
            self.assertEqual(row[key], before[key])
        self.assertEqual(pipeline.compact_raw_html(self.db)["compacted"], 0)
        with patch.object(pipeline.trafilatura, "extract", return_value="<p>New</p>"):
            self.assertEqual(pipeline.reparse(self.db)["succeeded"], 1)

    def test_unknown_and_corrupt_encoding(self):
        for encoding in ("unknown", pipeline.RAW_ENCODING):
            with self.assertRaises((ValueError, OSError, EOFError)):
                pipeline.unpack_raw_html({"raw_html": b"not gzip", "raw_html_encoding": encoding})
