import json
import unittest
from unittest.mock import patch

import requests
from dashboard import discovery

RSS = b'<rss version="2.0"><channel><title>iFixit News</title><link>https://example.com</link></channel></rss>'
ATOM = b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom news</title></feed>'


class DiscoveryTests(unittest.TestCase):
    def test_direct_feed(self):
        with patch.object(discovery, "fetch", return_value=("https://example.com/rss", RSS)) as fetch:
            result = discovery.discover("https://example.com/rss")
        self.assertEqual(result["feeds"][0]["origin"], "Direct feed")
        self.assertEqual(result["feeds"][0]["title"], "iFixit News")
        fetch.assert_called_once()

    def test_autodiscovery_relative_and_duplicate(self):
        def fetch(url, params=None):
            if url == "https://example.com/News":
                return url, b'<link rel="alternate" type="application/rss+xml" href="/News/rss"><a href="/News/rss">RSS</a>'
            self.assertEqual(url, "https://example.com/News/rss")
            return url, RSS
        with patch.object(discovery, "fetch", side_effect=fetch):
            result = discovery.discover("example.com/News")
        self.assertEqual(len(result["feeds"]), 1)
        self.assertEqual(result["feeds"][0]["url"], "https://example.com/News/rss")

    def test_probe(self):
        def fetch(url, params=None):
            return url, ATOM if url.endswith("/News/rss") else b'<html></html>'
        with patch.object(discovery, "fetch", side_effect=fetch):
            result = discovery.discover("https://example.com/News")
        self.assertEqual(result["feeds"][0]["origin"], "Common feed path")
        self.assertEqual(result["feeds"][0]["title"], "Atom news")

    def test_keyword_search_validates(self):
        def fetch(url, params=None):
            if url == discovery.FEEDLY:
                self.assertEqual(params["query"], "ifixit")
                return url, json.dumps({"results": [
                    {"feedId": "feed/https://example.com/rss"},
                    {"feedId": "feed/https://example.com/notrss"},
                    {"feedId": "feed/https://example.com/rss"},
                ]}).encode()
            return url, RSS if url.endswith("/rss") else b'<html></html>'
        with patch.object(discovery, "fetch", side_effect=fetch):
            result = discovery.discover("ifixit")
        self.assertEqual(len(result["feeds"]), 1)
        self.assertEqual(result["feeds"][0]["origin"], "Feedly")

    def test_feedsearch_fallback(self):
        with patch.object(discovery, "website", return_value=[]), patch.object(discovery, "fetch") as fetch:
            fetch.side_effect = [
                (discovery.FEEDSEARCH, b'[{"url":"https://example.com/rss"}]'),
                ("https://example.com/rss", RSS),
            ]
            result = discovery.discover("https://example.com")
        self.assertEqual(result["feeds"][0]["origin"], "Feedsearch")

    def test_unavailable_and_invalid(self):
        with patch.object(discovery, "fetch", side_effect=requests.ConnectionError):
            self.assertEqual(discovery.discover("ifixit"), {"feeds": [], "warnings": ["Feedly unavailable"]})
        for query in ("", "file:///etc/passwd", None):
            with self.assertRaises(ValueError):
                discovery.discover(query)
