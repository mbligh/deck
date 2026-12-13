import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import time
import requests
import mongomock
import pipeline as p

URL = "https://lwn.net/Articles/1112689/"


class LWNTest(unittest.TestCase):
    def test_dispatch_and_canonical_https(self):
        self.assertIsInstance(p.downloader_for(URL), p.LWNDownloader)
        self.assertIs(type(p.downloader_for("https://lwn.net.evil.test/a")), p.Downloader)
        adapter = p.downloader_for(URL)
        with patch.object(p, "fetch") as fetch:
            self.assertEqual(adapter.fetch("http://www.lwn.net/Articles/1/", Mock(), 123),
                             (None, "https://lwn.net/Articles/1/", None))
            fetch.assert_not_called()

    def test_login_once_and_reuse(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p.Path, "home", return_value=Path(tmp)):
            auth_dir = Path(tmp) / ".auth"
            auth_dir.mkdir()
            (auth_dir / "lwn").write_text("test password  \n")
            with p.download_session() as session:
                auth = session.deck_lwn
                self.assertIsNot(auth.session, session)
                response = Mock(status_code=302)
                def post(*args, **kwargs):
                    auth.session.cookies.set("LWNSession1", "mock-cookie", domain="lwn.net", path="/", secure=True)
                    result = Mock()
                    result.__enter__ = Mock(return_value=response)
                    result.__exit__ = Mock(return_value=False)
                    return result
                with patch.object(auth.session, "post", side_effect=post) as login, patch.object(p, "fetch", side_effect=[
                    p.FetchFailure("HTTP 403", permanent=True), (b"article", None, "text/html"), (b"other", None, "text/html")]):
                    adapter = p.downloader_for(URL)
                    deadline = time.monotonic() + 90
                    self.assertEqual(adapter.fetch(URL, session, deadline)[0], b"article")
                    self.assertEqual(adapter.fetch(URL, session, deadline)[0], b"other")
                    login.assert_called_once()
                    self.assertEqual(login.call_args.kwargs["data"]["pword"], "test password  ")
                    self.assertFalse(login.call_args.kwargs["allow_redirects"])
                    self.assertEqual(len(session.cookies), 0)

    def test_missing_file_keeps_public_downloads_working(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p.Path, "home", return_value=Path(tmp)):
            with p.download_session() as session, patch.object(p, "fetch", side_effect=[
                (b"public", None, "text/html"), p.FetchFailure("HTTP 403")]):
                adapter = p.downloader_for(URL)
                self.assertEqual(adapter.fetch(URL, session, 123)[0], b"public")
                with self.assertRaisesRegex(p.FetchFailure, "password file unavailable"):
                    adapter.fetch(URL, session, 123)

    def test_lwn_retry_scoped(self):
        db = mongomock.MongoClient().deck
        for i, url in enumerate([URL, "https://lwn.net.evil.test/a", URL+"b"]):
            db.articles.insert_one({"url": url, "sources": [76 if i < 2 else 77],
                "download": {"status": "failed", "error": "HTTP 403"}})
        self.assertEqual(p.retry_failed(db, [76], dry_run=True), 2)
        self.assertEqual(p.retry_failed(db, [76]), 2)

    def test_login_rejects_redirect_replay_and_missing_cookie(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p.Path, "home", return_value=Path(tmp)):
            auth_dir = Path(tmp) / ".auth"
            auth_dir.mkdir()
            (auth_dir / "lwn").write_text("secret\n")
            for status, message in [(307, "LWN login HTTP 307"), (200, "LWN login failed")]:
                with p.download_session() as session:
                    auth = session.deck_lwn
                    response = Mock(status_code=status, headers={"Location": "https://other.test/"})
                    result = Mock()
                    result.__enter__ = Mock(return_value=response)
                    result.__exit__ = Mock(return_value=False)
                    with patch.object(auth.session, "post", return_value=result) as post:
                        for _ in range(2):
                            with self.assertRaisesRegex(p.FetchFailure, message):
                                auth.login(time.monotonic()+90)
                        post.assert_called_once()
                        self.assertFalse(post.call_args.kwargs["allow_redirects"])
