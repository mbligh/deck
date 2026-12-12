import unittest
from unittest.mock import Mock, patch
import time
import mongomock
import browser_fetch
import pipeline as p


URL = "https://www.autosport.com/f1/news/a/"


class BrowserTests(unittest.TestCase):
    def test_dispatch_and_lazy_session(self):
        self.assertIsInstance(p.downloader_for(URL), p.BrowserDownloader)
        self.assertIsInstance(p.downloader_for("https://autosport.com/a"), p.BrowserDownloader)
        self.assertIs(type(p.downloader_for("https://autosport.com.evil.test/a")), p.Downloader)
        for url in ("https://www.nytimes.com/wirecutter/money/a/", "https://www.nytimes.com/2026/12/12/a.html", "http://nytimes.com/a"):
            self.assertIsInstance(p.downloader_for(url), p.BrowserDownloader)
        for url in ("https://www.nytimes.com.evil.test/a", "https://notnytimes.com/a"):
            self.assertIs(type(p.downloader_for(url)), p.Downloader)
        with patch("browser_fetch.subprocess.Popen") as popen:
            with p.download_session() as session:
                self.assertIsNone(session.deck_browser.process)
            popen.assert_not_called()

    def test_status_validation_and_retry_after(self):
        adapter = p.downloader_for(URL)
        session = Mock()
        result = session.deck_browser.fetch
        result.return_value = {"status": 200, "media": "text/html", "html": "<p>article</p>"}
        self.assertEqual(adapter.fetch(URL, session, 123), (b"<p>article</p>", None, "text/html"))
        result.return_value = {"redirect": "/other"}
        self.assertEqual(adapter.fetch(URL, session, 123), (None, "https://www.autosport.com/other", None))
        for data, permanent, delay in [
            ({"status": 403, "media": "text/html"}, True, 0),
            ({"status": 429, "retry_after": "600"}, False, 600),
            ({"status": 200, "media": "application/pdf"}, True, 0),
            ({"oversize": True}, True, 0),
            ({"error": "Browser navigation failed"}, False, 0)
        ]:
            result.return_value = data
            with self.assertRaises(p.FetchFailure) as error:
                adapter.fetch(URL, session, 123)
            self.assertEqual(error.exception.permanent, permanent)
            self.assertEqual(error.exception.delay, delay)
        result.side_effect = browser_fetch.BrowserFailure("Browser worker unavailable")
        with self.assertRaisesRegex(p.FetchFailure, "Browser worker unavailable"):
            adapter.fetch(URL, session, 123)

    def test_worker_cleanup_on_missing_runtime(self):
        worker = browser_fetch.BrowserWorker()
        with patch("browser_fetch.subprocess.Popen", side_effect=FileNotFoundError):
            with self.assertRaises(browser_fetch.BrowserFailure):
                worker.fetch(URL, time.monotonic()+1)
        self.assertIsNone(worker.process)

    def test_page_redirect_intercept(self):
        browser = Mock()
        context = browser.new_context.return_value
        cdp = context.new_cdp_session.return_value
        cdp.send.return_value = {"frameTree": {"frame": {"id": "main"}}}
        page = context.new_page.return_value
        def goto(*args, **kwargs):
            cdp.on.call_args.args[1]({"requestId": "1", "resourceType": "Document", "frameId": "main",
                "responseStatusCode": 302, "responseHeaders": [{"name": "Location", "value": "/next"}]})
            return Mock()
        page.goto.side_effect = goto
        self.assertEqual(browser_fetch.fetch_page(browser, URL, 10), {"redirect": "/next"})
        self.assertTrue(any(c.args[0] == "Fetch.fulfillRequest" for c in cdp.send.call_args_list))
        context.close.assert_called_once()

    def test_retry_is_scoped_and_preserves_data(self):
        db = mongomock.MongoClient().deck
        for url, source, status, error in [
            (URL, 15, "failed", "HTTP 403"),
            (URL+"b", 15, "succeeded", None),
            (URL+"c", 15, "failed", "HTTP 404"),
            (URL+"d", 16, "failed", "HTTP 403"),
            ("https://example.com/a", 15, "failed", "HTTP 403")]:
            db.articles.insert_one({"url": url, "sources": [source], "read_seq": {str(source): 1},
                "download": {"status": status, "error": error, "attempts": 5}})
        self.assertEqual(p.retry_failed(db, [15], dry_run=True), 1)
        self.assertEqual(db.articles.count_documents({"download.status": "pending"}), 0)
        self.assertEqual(p.retry_failed(db, [15]), 1)
        row = db.articles.find_one({"url": URL})
        self.assertEqual(row["download"]["status"], "pending")
        self.assertEqual(row["download"]["attempts"], 0)
        self.assertEqual(row["read_seq"], {"15": 1})
        self.assertEqual(p.retry_failed(db, [15]), 0)
        with self.assertRaises(ValueError):
            p.retry_failed(db, [])

    def test_nytimes_retry_scope(self):
        db = mongomock.MongoClient().deck
        for url, source in [
            ("https://www.nytimes.com/wirecutter/a", 158),
            ("https://nytimes.com/news/a", 158),
            ("https://www.nytimes.com.evil.test/a", 158),
            ("https://www.nytimes.com/news/b", 159)]:
            db.articles.insert_one({"url": url, "sources": [source],
                "download": {"status": "failed", "error": "HTTP 403", "attempts": 1}})
        self.assertEqual(p.retry_failed(db, [158], dry_run=True), 2)
        self.assertEqual(p.retry_failed(db, [158]), 2)
        self.assertEqual(db.articles.count_documents({"download.status": "failed"}), 2)
