import unittest
import threading
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
import io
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
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract", return_value="<p>New article</p>"):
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
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract", return_value="<p>New</p>") as extract:
            pipeline.reparse(self.db)
        self.assertIn('href="https://redirect.test/news/other"', extract.call_args.args[0])

    def test_preview_and_scope(self):
        before = self.db.articles.find_one()
        self.assertEqual(pipeline.reparse(self.db, ["BBC"])["succeeded"], 0)
        self.assertEqual(pipeline.reparse(self.db, dry_run=True)["preview"], 1)
        self.assertEqual(self.db.articles.find_one(), before)

    def test_failure(self):
        self.db.articles.update_one({}, {"$set": {"cooked": "old", "markdown": "old"}})
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract", return_value=None):
            self.assertEqual(pipeline.reparse(self.db)["failed"], 1)
        row = self.db.articles.find_one()
        self.assertNotIn("cooked", row)
        self.assertNotIn("markdown", row)
        self.assertEqual(row["parse"]["status"], "failed")
        self.assertEqual(row["raw_html"], self.raw)

    def test_concurrent_parse(self):
        before = self.db.articles.find_one()
        self.db.articles.update_one({}, {"$set": {"parse.status": "failed"}})
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract", return_value="<p>New</p>"):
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

    def test_cpu_default_parallelism_scope_limit_and_atomic_updates(self):
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.db.articles.delete_many({})
        ids = []
        for i in range(6):
            ids.append(self.db.articles.insert_one({
                "url": f"https://example.com/{i}", "sources": ["BBC" if i == 5 else "Slashdot"],
                "inserted": stamp + timedelta(seconds=i), "raw_html": self.raw,
                "download": {"status": "succeeded", "attempts": 1},
                "parse": {"status": "pending"}, "read_seq": {"Slashdot": i},
            }).inserted_id)
        before = {row["_id"]: row for row in self.db.articles.find()}
        barrier = threading.Barrier(3, timeout=10)
        threads = set()
        calls = []
        lock = threading.Lock()
        original_parse = pipeline.parse_article

        def parse(db, article):
            with lock:
                threads.add(threading.get_ident())
                calls.append(article["_id"])
            # Three workers must reach the barrier simultaneously. A sequential
            # implementation, or one that ignores the CPU default, fails.
            if article["_id"] in ids[:3]:
                barrier.wait()
            if article["_id"] == ids[1]:
                db.articles.update_one({"_id": article["_id"]},
                                       {"$set": {"parse.status": "failed"}})
            return original_parse(db, article)

        with patch.object(pipeline, "reparse_worker_count", return_value=3), \
                patch.object(pipeline, "parse_article", side_effect=parse), \
                patch.object(pipeline, "parser_for", return_value="trafilatura"), \
                patch.object(pipeline.trafilatura, "extract", return_value="<p>New article</p>"):
            counts = pipeline.reparse(self.db, ["Slashdot"], limit=4)
        self.assertEqual(len(threads), 3)
        self.assertCountEqual(calls, ids[:4])
        self.assertEqual(counts, {"succeeded": 3, "changed": 1, "failed": 0,
                                  "skipped": 0, "preview": 0})
        for row in self.db.articles.find():
            for key in ("raw_html", "download", "read_seq"):
                self.assertEqual(row[key], before[row["_id"]][key])
            if row["_id"] in (ids[0], ids[2], ids[3]):
                self.assertEqual(row["markdown"], "New article")
            elif row["_id"] == ids[1]:
                self.assertEqual(row["parse"]["status"], "failed")
                self.assertNotIn("cooked", row)
            else:
                self.assertEqual(row, before[row["_id"]])

    def test_preview_and_single_worker_do_not_create_pool(self):
        other = self.db.articles.find_one()
        other.pop("_id")
        other["url"] = "https://example.com/another"
        self.db.articles.insert_one(other)
        with patch.object(pipeline, "ThreadPoolExecutor") as pool, \
                patch.object(pipeline, "parse_article", return_value="failed") as parse:
            counts = pipeline.reparse(self.db, dry_run=True, workers=4)
            self.assertEqual(counts["preview"], 2)
            parse.assert_not_called()
            counts = pipeline.reparse(self.db, workers=1)
            self.assertEqual(counts["failed"], 2)
            self.assertEqual(parse.call_count, 2)
            pool.assert_not_called()

    def test_parallel_reports_all_statuses(self):
        for i in range(3):
            row = self.db.articles.find_one()
            row.pop("_id")
            row["url"] = f"https://example.com/{i}"
            self.db.articles.insert_one(row)
        statuses = {"article": "succeeded", "0": "failed", "1": "skipped", "2": "changed"}
        log = io.StringIO()
        with patch.object(pipeline, "parse_article",
                          side_effect=lambda db, article: statuses[article["url"].rsplit("/", 1)[1]]), \
                redirect_stdout(log):
            counts = pipeline.reparse(self.db, workers=2)
        self.assertEqual(counts, {"succeeded": 1, "failed": 1, "skipped": 1,
                                  "changed": 1, "preview": 0})
        for url_end, status in statuses.items():
            self.assertIn(f"REPARSE {status.upper()} https://example.com/{url_end}", log.getvalue())

    def test_worker_count_and_validation(self):
        with patch.object(pipeline.os, "sched_getaffinity", return_value={0, 2, 3}, create=True):
            self.assertEqual(pipeline.reparse_worker_count(), 3)
        with self.assertRaises(ValueError):
            pipeline.reparse(self.db, workers=0)

    def test_video_skipped_without_extraction(self):
        self.db.articles.update_one({}, {"$set": {
            "url": "https://www.bbc.co.uk/news/videos/example",
            "cooked": "stale", "markdown": "stale"}})
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract") as extract:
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
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract", side_effect=ValueError("No useful text")):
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
        with patch.object(pipeline, "parser_for", return_value="trafilatura"), patch.object(pipeline.trafilatura, "extract", return_value="<p>New</p>"):
            self.assertEqual(pipeline.reparse(self.db)["succeeded"], 1)

    def test_unknown_and_corrupt_encoding(self):
        for encoding in ("unknown", pipeline.RAW_ENCODING):
            with self.assertRaises((ValueError, OSError, EOFError)):
                pipeline.unpack_raw_html({"raw_html": b"not gzip", "raw_html_encoding": encoding})

    def test_inline_images_stripped_preserving_image_references(self):
        raw = b'''<article><img src="data:image/png;base64,AAAA" data-src="/real.jpg">
          <picture><source srcset="data:image/png;base64,BBBB 1x, /large.jpg 2x">
            <img src="/fallback.jpg" data-srcset="/small.jpg 1x, data:image/jpeg;base64,CCCC 2x"></picture>
          <img src="DATA:IMAGE/JPEG;base64,DDDD" alt="Embedded">
          <a href="https://example.com/photo.jpg">Link</a>
          <script type="application/json">{"body":"data:image/png;base64,keep"}</script>
          </article>'''
        packed = pipeline.pack_raw_html(raw)
        cleaned = pipeline.unpack_raw_html({"raw_html": packed,
                                            "raw_html_encoding": pipeline.RAW_ENCODING})
        soup = pipeline.BeautifulSoup(cleaned, "html.parser")
        self.assertNotIn("src", soup.img.attrs)
        self.assertEqual(soup.img["data-src"], "/real.jpg")
        self.assertEqual(soup.source["srcset"], "/large.jpg 2x")
        self.assertEqual(soup.picture.img["data-srcset"], "/small.jpg 1x")
        self.assertNotIn("src", soup.find_all("img")[-1].attrs)
        self.assertEqual(soup.a["href"], "https://example.com/photo.jpg")
        self.assertIn("data:image/png;base64,keep", soup.script.string)
        pipeline.normalize_lazy_images(soup)
        self.assertEqual(soup.img["src"], "/real.jpg")

    def test_v1_compaction_strips_image_payload_and_skips_v2(self):
        import gzip
        raw = b'<article><p>Article</p><img src="data:image/png;base64,AAAA"></article>'
        old = gzip.compress(raw, mtime=0)
        self.db.articles.update_one({}, {"$set": {
            "raw_html": old, "raw_html_encoding": pipeline.LEGACY_RAW_ENCODING,
            "cooked": "<p>Existing</p>", "markdown": "Existing"}})
        before = self.db.articles.find_one()
        self.assertEqual(pipeline.unpack_raw_html(before), raw)
        self.assertEqual(pipeline.compact_raw_html(self.db, dry_run=True)["preview"], 1)
        self.assertEqual(self.db.articles.find_one(), before)
        self.assertEqual(pipeline.compact_raw_html(self.db)["compacted"], 1)
        after = self.db.articles.find_one()
        self.assertEqual(after["raw_html_encoding"], pipeline.RAW_ENCODING)
        self.assertNotIn(b"data:image/", pipeline.unpack_raw_html(after))
        for key in ("download", "parse", "cooked", "markdown"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(pipeline.compact_raw_html(self.db)["compacted"], 0)

    def test_clean_v1_keeps_existing_gzip(self):
        import gzip
        packed = gzip.compress(self.raw, mtime=0)
        self.db.articles.update_one({}, {"$set": {
            "raw_html": packed, "raw_html_encoding": pipeline.LEGACY_RAW_ENCODING}})
        counts = pipeline.compact_raw_html(self.db)
        self.assertEqual(counts["bytes_saved"], 0)
        self.assertEqual(self.db.articles.find_one()["raw_html"], packed)



class ReparseCommandTests(unittest.TestCase):
    def test_default_and_explicit_worker_count_and_compact_only(self):
        import runpy
        from pathlib import Path
        from unittest.mock import Mock
        import deck

        main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "reparse"))["main"]
        db = Mock()
        with patch.object(deck, "get_database", return_value=db), \
                patch.object(deck, "configured_sources", return_value=[]), \
                patch.object(pipeline, "reparse_worker_count", return_value=8), \
                patch.object(pipeline, "reparse", return_value={"failed": 0, "changed": 0}) as reparse, \
                patch.object(pipeline, "compact_raw_html", return_value={"failed": 0, "changed": 0}) as compact, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--all"]), 0)
            reparse.assert_called_with(db, [], dry_run=False, limit=None, workers=8)
            self.assertEqual(main(["--all", "--workers", "2", "--limit", "10"]), 0)
            reparse.assert_called_with(db, [], dry_run=False, limit=10, workers=2)
            self.assertEqual(main(["--all", "--compact-only"]), 0)
            compact.assert_called_once_with(db, [], dry_run=False, limit=None)

    def test_invalid_worker_options_rejected_before_database_access(self):
        import runpy
        from pathlib import Path
        from contextlib import redirect_stderr
        import deck

        main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "reparse"))["main"]
        with patch.object(deck, "get_database") as get_db, redirect_stderr(io.StringIO()):
            for opts in (["--workers", "0"], ["--workers", "-1"],
                         ["--compact-only", "--workers", "2"]):
                with self.assertRaises(SystemExit) as exc:
                    main(["--all", *opts])
                self.assertEqual(exc.exception.code, 2)
            get_db.assert_not_called()
