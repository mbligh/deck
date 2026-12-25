import unittest
from unittest.mock import Mock, patch
from datetime import timedelta

import mongomock
import pipeline as p
import commands
import deck


class RedownloadTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient(tz_aware=True).deck
        self.raw = b"<html><article><p>Original article content.</p></article></html>"
        self.fresh = b"<html><article><p>Replacement article content.</p></article></html>"
        self.id = self.insert("https://example.com/a", [1, 2])
        self.db.read_state.insert_one({"user": "u", "source": 1, "read_through": 7})
        self.db.bookmarks.insert_one({"user": "u", "article": self.id})
        self.original = self.db.articles.find_one({"_id": self.id})

    def insert(self, url, sources, status="succeeded", **fields):
        row = {"url": url, "sources": sources, "inserted": p.now(),
               "read_seq": {"1": 7}, "raw_html": p.pack_raw_html(self.raw),
               "raw_html_encoding": p.RAW_ENCODING,
               "cooked": "<p>Original article content.</p>", "markdown": "Original article content.",
               "download": {"status": status, "attempts": 1, "completed": p.now(),
                            "next_attempt": p.EPOCH},
               "parse": {"status": "succeeded", "completed": p.now()}}
        row.update(fields)
        return self.db.articles.insert_one(row).inserted_id

    def row(self, identifier=None):
        return self.db.articles.find_one({"_id": identifier or self.id})

    def assert_original(self, row):
        for key in ("_id", "sources", "read_seq", "download", "parse", "raw_html", "raw_html_encoding", "cooked", "markdown"):
            self.assertEqual(row[key], self.original[key], key)

    def test_queue_scope_dry_run_and_active_leases(self):
        unrelated = self.insert("https://other.test/b", [3])
        failed = self.insert("https://other.test/c", [1], status="failed")
        pending = self.insert("https://other.test/d", [1], status="retry")
        active = self.insert("https://other.test/e", [1], status="downloading")
        replacing = self.insert("https://other.test/f", [1], redownload={
            "status": "downloading", "token": "other", "attempts": 1, "lease_until": p.now()+p.LEASE})
        before = list(self.db.articles.find()), self.db.articles.index_information()
        self.assertEqual(p.queue_redownload(self.db, [1, 2], dry_run=True), 3)
        self.assertEqual(before, (list(self.db.articles.find()), self.db.articles.index_information()))
        self.assertEqual(p.queue_redownload(self.db, [1, 2]), 3)
        self.assert_original(self.row())
        self.assertEqual(self.row()["redownload"]["status"], "pending")
        for identifier in (failed, pending):
            self.assertEqual(self.row(identifier)["download"]["status"], "pending")
            self.assertEqual(self.row(identifier)["download"]["attempts"], 0)
        self.assertNotIn("redownload", self.row(unrelated))
        self.assertEqual(self.row(active)["download"]["status"], "downloading")
        self.assertEqual(self.row(replacing)["redownload"]["token"], "other")
        with self.assertRaises(ValueError):
            p.queue_redownload(self.db, [])

    def test_atomic_success_and_user_state(self):
        self.db.articles.update_one({"_id": self.id}, {"$set": {"first_downloaded": p.EPOCH}})
        p.queue_redownload(self.db, [1])
        states = list(self.db.read_state.find()), list(self.db.bookmarks.find())
        def fetch(*args):
            self.assert_original(self.row())
            self.assertEqual(self.row()["redownload"]["status"], "downloading")
            return self.fresh, None, "text/html"
        with patch.object(p, "fetch", side_effect=fetch):
            self.assertTrue(p.download_one(self.db, self.row(), p.SitePolicy(), Mock()))
        row = self.row()
        self.assertNotIn("redownload", row)
        self.assertEqual(row["download"]["status"], "succeeded")
        self.assertEqual(row["parse"]["status"], "succeeded")
        self.assertEqual(p.unpack_raw_html(row), self.fresh)
        self.assertIn("Replacement article content", row["cooked"])
        self.assertIn("Replacement article content", row["markdown"])
        self.assertEqual(row["read_seq"], self.original["read_seq"])
        self.assertEqual(row["first_downloaded"], p.EPOCH)
        self.assertEqual(row["sources"], [1, 2])
        self.assertEqual(states, (list(self.db.read_state.find()), list(self.db.bookmarks.find())))

    def test_http_failure_and_parse_failure_keep_previous_copy(self):
        cases = [(p.FetchFailure("HTTP 429", delay=600), "retry"),
                 (p.FetchFailure("HTTP 404", permanent=True), "failed"),
                 (None, "retry")]
        for error, status in cases:
            with self.subTest(error=error):
                p.queue_redownload(self.db, [1])
                self.db.sites.delete_many({})
                with patch.object(p, "fetch", side_effect=error,
                                  return_value=(b"<html></html>", None, "text/html")):
                    self.assertTrue(p.download_one(self.db, self.row(), p.SitePolicy(), Mock()))
                row = self.row()
                self.assert_original(row)
                self.assertEqual(row["redownload"]["status"], status)
                self.assertNotIn("token", row["redownload"])
                if error is None:
                    self.assertIn("Replacement parse failed", row["redownload"]["error"])
                if status == "retry":
                    self.assertGreater(row["redownload"]["next_attempt"], p.now())
                else:
                    self.assertNotIn("next_attempt", row["redownload"])

    def test_claim_fencing_and_exhausted_lease(self):
        p.queue_redownload(self.db, [1])
        stamp = p.now()
        first = p.claim_redownload(self.db, self.row(), stamp, "first")
        self.assertIsNone(p.claim_redownload(self.db, self.row(), stamp, "second"))
        second = p.claim_redownload(self.db, self.row(), stamp+p.LEASE, "second")
        self.assertEqual(second["redownload"]["attempts"], 2)
        self.assertEqual(p.finish_redownload(self.db, first, "first", {"cooked": "stale"}, success=True).matched_count, 0)
        self.assert_original(self.row())
        self.db.articles.update_one({"_id": self.id}, {"$set": {
            "redownload.attempts": p.MAX_ATTEMPTS, "redownload.lease_until": p.EPOCH}})
        self.assertEqual(p.download(self.db, [1]), 0)
        self.assert_original(self.row())
        self.assertEqual(self.row()["redownload"]["status"], "failed")

    def test_limit_and_normal_download_resumes_replacement_queue(self):
        second = self.insert("https://another.test/a", [1])
        self.assertEqual(p.queue_redownload(self.db, [1]), 2)
        with patch.object(p, "fetch", return_value=(self.fresh, None, "text/html")), patch.object(p.time, "sleep"):
            self.assertEqual(p.download(self.db, [1], limit=1), 1)
            self.assertEqual(self.db.articles.count_documents({"redownload.status": "pending"}), 1)
            self.assertEqual(p.download(self.db, [1]), 1)
        for identifier in (self.id, second):
            self.assertIn("Replacement", self.row(identifier)["cooked"])
            self.assertNotIn("redownload", self.row(identifier))

    def test_unlimited_invocation_processes_successful_and_failed_articles(self):
        failed = self.insert("https://another.test/a", [1], status="failed")
        self.assertEqual(p.queue_redownload(self.db, [1]), 2)
        with patch.object(p, "fetch", return_value=(self.fresh, None, "text/html")), patch.object(p.time, "sleep"):
            self.assertEqual(p.download(self.db, [1], limit=None), 2)
        self.assertEqual(self.row(failed)["first_downloaded"], self.row(failed)["download"]["completed"])
        for identifier in (self.id, failed):
            self.assertEqual(self.row(identifier)["download"]["status"], "succeeded")
            self.assertIn("Replacement", self.row(identifier)["cooked"])

    def test_youtube_uses_metadata_policy(self):
        video = self.insert("https://www.youtube.com/watch?v=abcdefghijk", [3], summary="New description")
        p.queue_redownload(self.db, [3])
        with patch.object(p, "fetch", side_effect=AssertionError("unexpected network fetch")):
            self.assertEqual(p.download(self.db, [3], limit=1), 1)
        row = self.row(video)
        self.assertNotIn("redownload", row)
        self.assertNotIn("raw_html", row)
        self.assertIn("New description", row["cooked"])


class RedownloadCLITests(unittest.TestCase):
    def test_explicit_source_default_unlimited_and_preview(self):
        db = mongomock.MongoClient().deck
        source = Mock()
        source.name, source.id = "LWN", 17
        with patch.object(deck, "get_database", return_value=db), \
             patch.object(deck, "configured_sources", return_value=[source]), \
             patch.object(p, "queue_redownload", return_value=5) as queue, \
             patch.object(p, "download", return_value=5) as download:
            with self.assertRaises(SystemExit):
                commands.main("download", ["--redownload"])
            with self.assertRaises(SystemExit):
                commands.main("download", ["LWN", "--redownload", "--retry-failed"])
            self.assertEqual(commands.main("download", ["--source", "LWN", "--redownload", "--dry-run"]), 0)
            queue.assert_called_once_with(db, [17], dry_run=True)
            download.assert_not_called()
            self.assertEqual(commands.main("download", ["--source", "LWN", "--redownload"]), 0)
            self.assertIsNone(download.call_args.kwargs["limit"])
            self.assertEqual(commands.main("download", ["LWN", "--redownload", "--limit", "2"]), 0)
            self.assertEqual(download.call_args.kwargs["limit"], 2)
            self.assertEqual(commands.main("download", ["LWN"]), 0)
            self.assertEqual(download.call_args.kwargs["limit"], 100)
