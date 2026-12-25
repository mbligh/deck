import json
import threading
import unittest
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer
from urllib.request import urlopen, Request
from urllib.error import HTTPError

import mongomock
import catalog
from dashboard.server import DashboardData, make_handler, sanitize, safe_url


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().deck
        self.db.subscriptions.insert_many([{"_id": "BBC", "format": "RSS", "urls": ["https://bbc.example/rss"], "section": "News"}, {"_id": "Slashdot", "format": "RSS", "urls": ["https://slashdot.example/rss"], "section": "Technology"}])
        catalog.migrate(self.db, apply=True)
        self.news = self.db.folders.find_one({"name": "News"})["_id"]
        self.id = self.db.articles.insert_one({
            "title": "Example &amp; news", "sources": [1, 2],
            "url": "https://example.org/news/a", "summary": "<p>Summary</p>",
            "time": datetime.now(timezone.utc), "raw_html": b"private",
            "download": {"status": "succeeded"},
            "cooked": '<p>Hello <a href="/b">world</a></p><script>bad()</script>'
        }).inserted_id
        self.data = DashboardData(self.db)

    def test_download_order_and_legacy_backfill(self):
        early, middle, late = (datetime(2026, 1, day) for day in (1, 2, 3))
        self.db.articles.update_one({"_id": self.id}, {"$set": {
            "inserted": middle, "time": late}})
        delayed = self.db.articles.insert_one({
            "sources": [1], "inserted": early, "time": early,
            "download": {"status": "succeeded", "completed": late}}).inserted_id
        pending = self.db.articles.insert_one({
            "sources": [1], "inserted": early, "download": {"status": "pending"}}).inserted_id
        data = DashboardData(self.db)
        self.assertEqual(self.db.articles.find_one({"_id": self.id})["first_downloaded"], middle)
        self.assertNotIn("first_downloaded", self.db.articles.find_one({"_id": pending}))
        self.db.articles.update_one({"_id": self.id}, {"$set": {"download.completed": late + timedelta(days=1)}})
        data = DashboardData(self.db)
        for view in ("all", "unarchived"):
            first = data.list([1], 0, view=view, limit=1)["articles"][0]
            self.assertEqual(first["id"], str(delayed))
            self.assertEqual(first["sort_time"], late.replace(tzinfo=timezone.utc).timestamp())
            self.assertTrue(first["date"].startswith("2026-01-01"))
            self.assertEqual(data.list([1], 1, view=view, limit=1)["articles"][0]["id"], str(self.id))
            self.assertEqual(data.refresh([1], view, 1)["articles"][0]["id"], str(delayed))

    def test_video_seed_ignores_feed_refresh_time(self):
        indexed = datetime(2026, 1, 1)
        self.db.articles.update_one({"_id": self.id}, {"$set": {
            "inserted": indexed, "download.content_type": "application/rss+xml",
            "download.completed": indexed + timedelta(days=14)}})
        DashboardData(self.db)
        self.assertEqual(self.db.articles.find_one()["first_downloaded"], indexed)

    def test_sources_and_list(self):
        self.assertEqual(self.data.sources()["total"], 2)
        self.assertEqual(len(self.data.list([1, 2], 0)["articles"]), 1)
        self.assertEqual(self.data.list([999], 0)["articles"], [])
        row = self.data.list([], 0)["articles"][0]
        self.assertEqual(row["title"], "Example & news")
        self.assertNotIn("raw_html", row)
        self.assertNotIn("cooked", row)

    def test_exclude_from_all_is_source_or_folder_and_does_not_hide_direct_views(self):
        # The shared article must remain visible globally while any included
        # subscription still carries it. Dedicated articles test both sides.
        one = self.db.articles.insert_one({
            "title": "BBC only", "sources": [1],
            "download": {"status": "succeeded"}}).inserted_id
        two = self.db.articles.insert_one({
            "title": "Slashdot only", "sources": [2],
            "download": {"status": "succeeded"}}).inserted_id
        ids = {str(self.id), str(one), str(two)}
        self.data.change_bookmark({"id": str(one), "bookmarked": True})

        def global_ids(view="all"):
            return {r["id"] for r in self.data.list([], 0, view=view)["articles"]}

        def verify_global(expected, memberships):
            self.assertEqual(global_ids(), expected)
            self.assertEqual(global_ids("unarchived"), expected)
            self.assertEqual(global_ids("unread"), expected)
            self.assertEqual({r["id"] for r in self.data.refresh([], "all", 500)["articles"]}, expected)
            self.assertEqual(self.data.sources()["total_all"], memberships)
            self.assertEqual(self.data.sources()["total_unarchived"], memberships)
            self.assertEqual(self.data.sources()["total"], memberships)

        verify_global(ids, 4)
        self.assertEqual(self.data.sources()["included_overlap"]["all_count"], 1)
        self.assertFalse(next(s for g in self.data.sources()["groups"]
                              for s in g["sources"] if s["id"] == 1)["exclude_from_all"])

        self.data.change_source(1, "exclude")
        self.assertTrue(self.db.subscriptions.find_one({"_id": 1})["exclude_from_all"])
        self.data.change_read({"action": "all", "sources": [], "view": "unarchived"})
        self.assertFalse(self.data.detail(str(one))["read"])
        self.assertTrue(self.data.detail(str(two))["read"])
        self.data.change_read({"id": str(self.id), "read": False})
        self.data.change_read({"id": str(two), "read": False})
        verify_global({str(self.id), str(two)}, 2)
        self.assertEqual(self.data.sources()["included_overlap"]["all_count"], 0)
        self.assertEqual({r["id"] for r in self.data.list([1], 0, view="all")["articles"]},
                         {str(self.id), str(one)})
        self.assertEqual({r["id"] for r in self.data.list([], 0, view="bookmarked")["articles"]},
                         {str(one)})
        self.assertEqual(self.data.sources()["total_bookmarked"], 1)
        # New DashboardData instances inherit persistent settings.
        self.assertEqual(DashboardData(self.db).excluded_sources(), {1})

        # Folder and source settings are independent and combined with OR.
        self.data.change_source(self.news, "exclude-folder")
        self.data.change_source(1, "include")
        self.assertFalse(self.db.subscriptions.find_one({"_id": 1})["exclude_from_all"])
        self.assertTrue(self.db.folders.find_one({"_id": self.news})["exclude_from_all"])
        verify_global({str(self.id), str(two)}, 2)
        self.data.change_source(1, "exclude")
        self.data.change_source(self.news, "include-folder")
        verify_global({str(self.id), str(two)}, 2)
        self.data.change_source(1, "include")
        verify_global(ids, 4)

        self.data.change_source(self.news, "exclude-folder")
        new_source = catalog.insert_source(self.db, "New feed", ["https://new.example/rss"],
                                           "News", format="RSS")
        later = self.db.articles.insert_one({
            "title": "Future game", "sources": [new_source],
            "download": {"status": "succeeded"}}).inserted_id
        verify_global(ids - {str(one)}, 2)
        self.assertIn(str(later), {r["id"] for r in self.data.list([new_source], 0, view="all")["articles"]})
        self.data.change_source(self.news, "include-folder")
        verify_global(ids | {str(later)}, 5)

        for action, identifier in (("exclude", 999), ("exclude-folder", 999),
                                   ("include", 999), ("include-folder", 999)):
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    self.data.change_source(identifier, action)

    def test_source_rss_urls_only_for_active_rss_sources(self):
        urls = ["https://bbc.example/rss?token=example&format=xml",
                "https://bbc.example/another.xml"]
        self.db.subscriptions.update_one({"_id": 1}, {"$set": {"urls": urls}})
        nonrss = catalog.insert_source(self.db, "Non-RSS", ["https://example.org/rugby"],
                                       "News", format="Rugby")
        self.assertEqual(self.data.source_rss(1), {"name": "BBC", "urls": urls})
        self.assertIsNone(self.data.source_rss(nonrss))
        self.assertIsNone(self.data.source_rss(999))
        counts = self.data.sources()
        self.assertEqual(set(counts["rss_sources"]), {1, 2})
        self.assertNotIn(urls[0], json.dumps(counts))
        self.data.change_source(1, "rename", new_name="BBC News")
        self.assertEqual(self.data.source_rss(1), {"name": "BBC News", "urls": urls})
        self.data.change_source(1, "delete")
        self.assertIsNone(self.data.source_rss(1))

    def test_sidebar_count_breakdown(self):
        # One article is shared by two active feeds; another belongs only
        # to a removed subscription. A shared active/retired article is
        # not archived and contributes only one active membership.
        retired_id = catalog.insert_source(self.db, "Old feed", ["https://old.test/rss"],
                                        "News", format="RSS")
        archived = self.db.articles.insert_one({
            "sources": [retired_id], "download": {"status": "succeeded"}}).inserted_id
        mixed = self.db.articles.insert_one({
            "sources": [1, retired_id], "download": {"status": "succeeded"}}).inserted_id
        self.data.change_source(retired_id, "delete")
        self.data.change_bookmark({"id": str(archived), "bookmarked": True})
        self.data.change_bookmark({"id": str(self.id), "bookmarked": True})
        self.data.change_read({"id": str(mixed), "read": True})
        counts = self.data.sources()
        self.assertEqual(counts["archived"], {"count": 1, "all_count": 1, "bookmark_count": 1, "unarchived_count": 1})
        self.assertEqual(counts["overlap"], {"count": 1, "all_count": 1, "bookmark_count": 1, "unarchived_count": 1})
        for key, total in (("count", "total"), ("all_count", "total_all"),
                           ("bookmark_count", "total_bookmarked"), ("unarchived_count", "total_unarchived")):
            memberships = sum(s[key] for g in counts["groups"] for s in g["sources"])
            self.assertEqual(counts[total], memberships + (counts["archived"][key] if total == "total_bookmarked" else 0))
        self.assertEqual((counts["total"], counts["total_all"], counts["total_bookmarked"]), (2, 3, 3))
        expected = {"unread": {str(self.id)}, "all": {str(self.id), str(mixed)},
                    "bookmarked": {str(self.id), str(archived)}, "unarchived": {str(self.id), str(mixed)}}
        for view, ids in expected.items():
            with self.subTest(view=view):
                self.assertEqual({r["id"] for r in self.data.list([], 0, view=view)["articles"]}, ids)
                refresh = self.data.refresh([], view, 500)
                self.assertEqual({r["id"] for r in refresh["articles"]}, ids)
                self.assertEqual(refresh["counts"], counts)
        for view in ("unread", "unarchived", "all"):
            self.assertEqual(self.data.list([retired_id], 0, view=view)["articles"], [])
            self.assertEqual(self.data.refresh([retired_id], view, 500)["articles"], [])
        # An archived unread article must not be marked by global unread.
        self.data.change_read({"action": "all", "sources": [], "view": "unread"})
        self.assertFalse(self.data.detail(str(archived))["read"])
        self.assertTrue(self.data.detail(str(self.id))["read"])
        # Empty catalog: only bookmarked articles are shown and counted.
        for source in (1, 2):
            self.data.change_source(source, "delete")
        counts = self.data.sources()
        self.assertEqual((counts["total"], counts["total_all"], counts["total_bookmarked"]), (0, 0, 2))
        for view in ("unread", "unarchived", "all"):
            self.assertEqual(self.data.list([], 0, view=view)["articles"], [])
            self.assertEqual(self.data.refresh([], view, 500)["articles"], [])
        self.assertEqual({r["id"] for r in self.data.list([], 0, view="bookmarked")["articles"]},
                         {str(self.id), str(archived)})
        self.data.change_read({"action": "all", "sources": [], "view": "bookmarked"})
        self.assertTrue(self.data.detail(str(archived))["read"])

    def test_archive_is_independent_persistent_and_shared(self):
        article = str(self.id)
        self.data.change_read({"id": article, "read": True})
        self.data.change_bookmark({"id": article, "bookmarked": True})
        self.assertEqual(self.data.sources()["total_unarchived"], 2)
        self.assertTrue(self.data.list([], 0)["articles"][0]["read"])
        original = self.db.articles.find_one({"_id": self.id})
        read_before = list(self.db.read_state.find())
        change = self.data.change_archive({"id": article, "archived": True})
        self.assertEqual(change["state_change"], {"id": article, "sources": [1, 2], "field": "archived", "previous": False, "value": True})
        counts = self.data.sources()
        self.assertEqual(counts["total_unarchived"], 0)
        self.assertEqual(counts["total_all"], 2)
        self.assertEqual(counts["total_bookmarked"], 2)
        self.assertEqual(self.db.articles.find_one({"_id": self.id}), original)
        self.assertEqual(list(self.db.read_state.find()), read_before)
        self.assertEqual(self.db.archive_state.count_documents({}), 2)
        self.assertEqual(self.data.list([], 0)["articles"], [])
        self.assertEqual(self.data.refresh([], "unarchived", 500)["articles"], [])
        for view in ("all", "bookmarked"):
            row = self.data.list([], 0, view=view)["articles"][0]
            self.assertTrue(row["archived"])
            self.assertTrue(row["read"])
            self.assertTrue(row["bookmarked"])
        self.assertTrue(DashboardData(self.db).detail(article)["archived"])
        other = DashboardData(self.db, user="other")
        self.assertFalse(other.detail(article)["archived"])
        self.data.change_read({"id": article, "read": False})
        self.assertTrue(self.data.detail(article)["archived"])
        self.data.change_archive({"id": article, "archived": False})
        row = self.data.list([], 0)["articles"][0]
        self.assertFalse(row["archived"])
        self.assertFalse(row["read"])
        self.assertTrue(row["bookmarked"])
        self.assertEqual(self.data.sources()["total_unarchived"], 2)
        for body in ({"id": "bad", "archived": True}, {"id": article, "archived": 1},
                     {"id": "000000000000000000000000", "archived": True}):
            with self.assertRaises(ValueError):
                self.data.change_archive(body)

    def test_archive_late_download_and_bulk_read_independence(self):
        self.data.change_archive({"id": str(self.id), "archived": True})
        late = self.db.articles.insert_one({"title": "Late", "sources": [1],
            "download": {"status": "succeeded"}}).inserted_id
        before = list(self.db.archive_state.find())
        rows = self.data.refresh([], "unarchived", 500)["articles"]
        self.assertEqual([r["id"] for r in rows], [str(late)])
        self.assertFalse(rows[0]["archived"])
        self.assertEqual(list(self.db.archive_state.find()), before)
        self.data.change_read({"action": "all", "sources": [1], "view": "unarchived"})
        row = self.data.list([], 0)["articles"][0]
        self.assertEqual(row["id"], str(late))
        self.assertTrue(row["read"])
        self.assertEqual(list(self.db.archive_state.find()), before)

    def test_archive_section_scopes_to_current_feeds_and_preserves_other_state(self):
        extra = catalog.insert_source(self.db, "News extra", ["https://extra.example/rss"], "News", format="RSS")
        def add(title, sources, status="succeeded"):
            return self.db.articles.insert_one({"title": title, "sources": sources,
                "download": {"status": status}}).inserted_id
        news = add("News only", [1])
        second = add("Second feed", [extra])
        outside = add("Technology only", [2])
        pending = add("Not downloaded yet", [1], "pending")
        self.data.change_read({"id": str(news), "read": True})
        self.data.change_bookmark({"id": str(second), "bookmarked": True})
        self.data.sources()
        read_before = list(self.db.read_state.find())
        bookmark_before = list(self.db.bookmarks.find())
        articles_before = list(self.db.articles.find())
        counts = self.data.change_archive({"action": "all", "folder_id": self.news})
        self.assertEqual(counts["total_unarchived"], 1)
        self.assertEqual(counts["total_all"], 5)
        self.assertEqual(counts["total_bookmarked"], 1)
        self.assertEqual(list(self.db.read_state.find()), read_before)
        self.assertEqual(list(self.db.bookmarks.find()), bookmark_before)
        self.assertEqual(list(self.db.articles.find()), articles_before)
        self.assertEqual([r["id"] for r in self.data.list([], 0)["articles"]], [str(outside)])
        for identifier in (self.id, news, second):
            self.assertTrue(self.data.detail(str(identifier))["archived"])
        self.assertFalse(self.data.detail(str(self.id))["read"])
        self.assertTrue(self.data.detail(str(news))["read"])
        self.assertTrue(self.data.list([], 0, view="bookmarked")["articles"][0]["archived"])
        self.assertFalse(DashboardData(self.db, user="other").detail(str(news))["archived"])
        # Repeat harmlessly; new downloads receive higher sequence numbers.
        self.assertEqual(self.data.change_archive({"action": "all", "folder_id": self.news}), counts)
        self.db.articles.update_one({"_id": pending}, {"$set": {"download.status": "succeeded"}})
        self.assertFalse(self.data.detail(str(pending))["archived"])
        self.data.change_archive({"id": str(news), "archived": False})
        self.assertFalse(self.data.detail(str(news))["archived"])

    def test_archive_feed_does_not_archive_other_feeds_in_same_section(self):
        extra = catalog.insert_source(self.db, "Other news", ["https://another.example/rss"], "News", format="RSS")
        sibling = self.db.articles.insert_one({"title": "Other feed", "sources": [extra],
            "download": {"status": "succeeded"}}).inserted_id
        outside = self.db.articles.insert_one({"title": "Technology only", "sources": [2],
            "download": {"status": "succeeded"}}).inserted_id
        self.data.change_bookmark({"id": str(self.id), "bookmarked": True})
        self.data.sources()
        before = list(self.db.read_state.find())
        counts = self.data.change_archive({"action": "all", "source_id": 1})
        self.assertEqual(counts["total_unarchived"], 2)
        self.assertTrue(self.data.detail(str(self.id))["archived"])
        self.assertFalse(self.data.detail(str(self.id))["read"])
        self.assertTrue(self.data.detail(str(self.id))["bookmarked"])
        self.assertFalse(self.data.detail(str(sibling))["archived"])
        self.assertFalse(self.data.detail(str(outside))["archived"])
        self.assertEqual(list(self.db.read_state.find()), before)
        self.assertEqual({r["id"] for r in self.data.list([], 0)["articles"]}, {str(sibling), str(outside)})
        for body in ({"action": "all"}, {"action": "all", "folder_id": self.news, "source_id": 1},
                     *({"action": "all", "source_id": value} for value in (None, True, "1", 0, 999))):
            with self.assertRaises(ValueError):
                self.data.change_archive(body)
        self.assertEqual(self.data.sources(), counts)

    def test_archive_empty_or_invalid_section_never_archives_all(self):
        empty = catalog.folder_id(self.db, "Empty")
        counts = self.data.sources()
        self.assertEqual(self.data.change_archive({"action": "all", "folder_id": empty}), counts)
        for identifier in (None, True, "1", 0, 999):
            with self.assertRaises(ValueError):
                self.data.change_archive({"action": "all", "folder_id": identifier})
        self.assertEqual(self.db.archive_state.count_documents({}), 0)

    def test_single_state_writes_use_cached_sequences_without_catalog_queries(self):
        self.data.sources()  # already-needed metadata/count snapshot
        article = str(self.id)
        with patch.object(self.data.read_state, "snapshot", side_effect=AssertionError("full snapshot")), \
                patch.object(self.data, "sources", side_effect=AssertionError("count scan")), \
                patch.object(self.data.articles, "find_one", side_effect=AssertionError("article lookup")), \
                patch.object(self.data.articles, "aggregate", side_effect=AssertionError("article scan")):
            for method, field in ((self.data.change_read, "read"), (self.data.change_archive, "archived")):
                for value, previous in ((True, False), (True, True), (False, True), (False, False)):
                    change = method({"id": article, field: value, "read_seq": {"1": 99999}})
                    self.assertEqual(change["state_change"],
                                     {"id": article, "sources": [1, 2], "field": field,
                                      "previous": previous, "value": value})
        self.assertFalse(self.data.detail(article)["read"])
        self.assertFalse(self.data.detail(article)["archived"])
        self.assertTrue(all(r["read_through"] == 0 and r["read_ranges"] == []
                            for r in self.db.read_state.find()))

    def test_cache_miss_allocates_only_one_article_and_background_cache_refresh(self):
        self.data.sources()
        first = self.db.articles.insert_one({"sources": [1], "download": {"status": "succeeded"}}).inserted_id
        second = self.db.articles.insert_one({"sources": [1], "download": {"status": "succeeded"}}).inserted_id
        # Background polling may see a new article before any sequence allocation.
        self.data.refresh([], "unarchived", 500)
        self.assertNotIn("read_seq", self.db.articles.find_one({"_id": first}))
        with patch.object(self.data.read_state, "snapshot", side_effect=AssertionError("full snapshot")), \
                patch.object(self.data.articles, "aggregate", side_effect=AssertionError("article scan")):
            change = self.data.change_archive({"id": str(first), "archived": True})
            self.assertFalse(change["state_change"]["previous"])
            self.data.change_read({"id": str(first), "read": True})
        self.assertIn("read_seq", self.db.articles.find_one({"_id": first}))
        self.assertNotIn("read_seq", self.db.articles.find_one({"_id": second}))
        self.assertTrue(self.data.detail(str(first))["archived"])
        self.assertTrue(self.data.detail(str(first))["read"])
        with patch.object(self.data.read_state, "snapshot", side_effect=AssertionError("full snapshot")):
            self.assertFalse(self.data.detail(str(second))["read"])

    def test_background_refresh_read_only_and_independent_of_interactive_lock(self):
        # Allocate only the preexisting article's sequence; the poll must not
        # allocate for a new download or advance any user's read state.
        self.data.change_read({"id": str(self.id), "read": True})
        self.data.change_bookmark({"id": str(self.id), "bookmarked": True})
        stamp = datetime.now(timezone.utc)
        new_id = self.db.articles.insert_one({
            "title": "New", "sources": [1], "time": stamp + timedelta(seconds=1),
            "download": {"status": "succeeded"}, "raw_html": b"private",
            "cooked": "<p>Private</p>"}).inserted_id
        before = list(self.db.read_counters.find()), list(self.db.read_state.find())
        results, errors = [], []
        def worker():
            try:
                results.append(self.data.refresh([1], "unread", 500))
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=worker, daemon=True)
        with self.data.read_lock:
            thread.start()
            thread.join(3)
            self.assertFalse(thread.is_alive(), "background refresh waited on the interactive lock")
        self.assertEqual(errors, [])
        result = results[0]
        self.assertEqual(result["counts"]["total"], 1)
        self.assertEqual(result["counts"]["total_all"], 3)
        self.assertEqual(result["counts"]["total_bookmarked"], 2)
        self.assertEqual([r["id"] for r in result["articles"]], [str(new_id)])
        self.assertFalse(result["articles"][0]["read"])
        self.assertNotIn("raw_html", result["articles"][0])
        self.assertNotIn("cooked", result["articles"][0])
        self.assertNotIn("read_seq", self.db.articles.find_one({"_id": new_id}))
        self.assertEqual((list(self.db.read_counters.find()), list(self.db.read_state.find())), before)
        # The previously read and bookmarked article is still available in
        # these views, and the refresh prefix follows the normal sort order.
        all_rows = self.data.refresh([1], "all", 1)
        self.assertEqual([r["id"] for r in all_rows["articles"]], [str(new_id)])
        self.assertTrue(all_rows["more"])
        self.assertEqual([r["id"] for r in self.data.refresh([1], "all", 2)["articles"]],
                         [str(new_id), str(self.id)])
        self.assertEqual([r["id"] for r in self.data.refresh([1], "bookmarked", 500)["articles"]],
                         [str(self.id)])
        self.assertEqual(self.data.refresh([999], "all", 500)["articles"], [])
        for limit, view in ((0, "all"), (100001, "all"), (1, "invalid")):
            with self.assertRaises(ValueError):
                self.data.refresh([], view, limit)

    def test_pending_downloads_hidden(self):
        for status in ("pending", "retry", "downloading", "failed", None):
            row = {"title": "Not ready", "sources": [1]}
            if status:
                row["download"] = {"status": status}
            identifier = self.db.articles.insert_one(row).inserted_id
            self.assertIsNone(self.data.detail(str(identifier)))
        self.assertEqual(self.data.sources()["total"], 2)
        bbc = next(s for g in self.data.sources()["groups"] for s in g["sources"] if s["name"] == "BBC")
        self.assertEqual(bbc["count"], 1)
        self.assertEqual(len(self.data.list([], 0)["articles"]), 1)
        self.assertEqual(len(self.data.list([1], 0)["articles"]), 1)

    def test_list_projects_before_sort(self):
        from unittest.mock import patch
        with patch.object(self.data.articles, "aggregate", wraps=self.data.articles.aggregate) as aggregate:
            self.data.list([1], 0)
        stages = aggregate.call_args.args[0]
        self.assertEqual(list(stages[1]), ["$project"])
        self.assertNotIn("raw_html", stages[1]["$project"])
        self.assertNotIn("cooked", stages[1]["$project"])
        self.assertEqual(list(stages[2]), ["$sort"])
        self.assertEqual(stages[3], {"$skip": 0})
        self.assertEqual(stages[4], {"$limit": 501})

    def test_article_page_size_500(self):
        self.db.articles.update_one({"_id": self.id}, {"$set": {
            "read_seq": {"1": 1, "2": 1}}})
        self.db.articles.insert_many([
            {"title": f"Article {n}", "sources": [1],
             "time": datetime.now(timezone.utc), "download": {"status": "succeeded"},
             "read_seq": {"1": n + 2}}
            for n in range(501)])
        # Hide one row in unread-only mode; both modes must paginate at 500.
        self.data.read_state.set(1, 502, True)
        for view_read, remaining in ((False, 1), (True, 2)):
            first = self.data.list([1], 0, view_read=view_read)
            second = self.data.list([1], 500, view_read=view_read)
            self.assertEqual(len(first["articles"]), 500)
            self.assertTrue(first["more"])
            self.assertEqual(len(second["articles"]), remaining)
            self.assertFalse(second["more"])
            self.assertTrue({r["id"] for r in first["articles"]}.isdisjoint(
                r["id"] for r in second["articles"]))

    def test_bookmarks_are_independent_per_user_and_persist(self):
        article = str(self.id)
        self.assertFalse(self.data.detail(article)["bookmarked"])
        self.assertEqual(self.data.list([], 0, view="bookmarked")["articles"], [])
        self.data.change_bookmark({"id": article, "bookmarked": True})
        self.data.change_bookmark({"id": article, "bookmarked": True})
        self.assertEqual(self.db.bookmarks.count_documents({}), 1)
        self.assertTrue(DashboardData(self.db).detail(article)["bookmarked"])
        self.assertFalse(self.data.detail(article)["read"])
        self.data.change_read({"id": article, "read": True})
        self.assertEqual(self.data.list([], 0, view="unread")["articles"], [])
        for view in ("all", "bookmarked"):
            rows = self.data.list([1, 2], 0, view=view)["articles"]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["bookmarked"])
            self.assertTrue(rows[0]["read"])
        self.assertEqual(self.data.list([999], 0, view="bookmarked")["articles"], [])
        counts = self.data.sources()
        self.assertEqual((counts["total"], counts["total_all"], counts["total_bookmarked"]), (0, 2, 2))
        self.assertTrue(all(s["bookmark_count"] == 1 for g in counts["groups"] for s in g["sources"]))
        other = DashboardData(self.db, user="other")
        self.assertFalse(other.detail(article)["bookmarked"])
        self.assertFalse(other.detail(article)["read"])
        other.change_bookmark({"id": article, "bookmarked": True})
        self.data.change_bookmark({"id": article, "bookmarked": False})
        self.data.change_bookmark({"id": article, "bookmarked": False})
        self.assertFalse(self.data.detail(article)["bookmarked"])
        self.assertTrue(self.data.detail(article)["read"])
        self.assertTrue(other.detail(article)["bookmarked"])
        self.assertEqual(self.db.bookmarks.count_documents({}), 1)
        other.change_source(1, "delete")
        self.assertTrue(other.detail(article)["bookmarked"])
        self.assertEqual(len(other.list([], 0, view="bookmarked")["articles"]), 1)

    def test_bookmarked_pagination_and_validation(self):
        from unittest.mock import patch
        ids = [self.id]
        for n in range(3):
            ids.append(self.db.articles.insert_one({"sources": [1], "time": datetime.now(timezone.utc),
                "download": {"status": "succeeded"}}).inserted_id)
        for identifier in ids:
            self.data.change_bookmark({"id": str(identifier), "bookmarked": True})
        with patch("dashboard.reader.ARTICLE_PAGE_SIZE", 2):
            first = self.data.list([1], 0, view="bookmarked")
            second = self.data.list([1], 2, view="bookmarked")
            self.assertTrue(first["more"])
            self.assertFalse(second["more"])
            self.assertEqual({r["id"] for r in first["articles"] + second["articles"]}, set(map(str, ids)))
        for body in ({"id": "bad", "bookmarked": True}, {"id": str(self.id), "bookmarked": 1},
                     {"id": "000000000000000000000000", "bookmarked": True}):
            with self.assertRaises(ValueError):
                self.data.change_bookmark(body)
        with self.assertRaises(ValueError):
            self.data.list([], 0, view="bogus")

    def test_detail_and_legacy(self):
        row = self.data.detail(str(self.id))
        self.assertIn('href="https://example.org/b"', row["html"])
        self.assertNotIn("script", row["html"])
        self.assertNotIn("raw_html", row)
        self.db.articles.update_one({}, {"$unset": {"cooked": ""}, "$set": {"parse.html": "<p>Legacy</p>"}})
        self.assertEqual(self.data.detail(str(self.id))["html"], "<p>Legacy</p>")
        self.db.articles.update_one({}, {"$unset": {"parse": ""}})
        self.assertEqual(self.data.detail(str(self.id))["html"], "")
        self.assertEqual(self.data.detail("bad"), None)

    def test_trafilatura_graphics(self):
        result = sanitize('<p>Before</p><graphic src="/photo.jpg" alt="A &amp; B" '
                          'onerror="bad()" srcset="https://evil.example/x 2x"/>'
                          '<graphic src="//cdn.example/second.png"/>'
                          '<graphic src="javascript:bad()"/><graphic src="data:x"/>'
                          '<graphic/><p>After</p>', "https://example.org/news/article")
        self.assertIn('<img src="https://example.org/photo.jpg"', result)
        self.assertIn('<img src="https://cdn.example/second.png"', result)
        self.assertIn('alt="A &amp; B"', result)
        self.assertIn('loading="lazy"', result)
        self.assertIn('<p>After</p>', result)
        self.assertEqual(result.count("<img "), 2)
        for bad in ("graphic", "onerror", "srcset", "javascript:", "data:", "evil.example"):
            self.assertNotIn(bad, result)

    def test_sanitizer(self):
        result = sanitize('<svg><script>x</script></svg><p style="color:red" onclick="x()">Text &amp; more</p>'
                          '<a href="javascript:alert(1)">bad</a><img src="data:x" onerror="x()">'
                          '<img src="/photo.jpg"><iframe src="/evil"></iframe>', "https://example.org")
        self.assertIn("<p>Text &amp; more</p>", result)
        self.assertIn('src="https://example.org/photo.jpg"', result)
        for bad in ("svg", "script", "onclick", "style=", "javascript:", "data:", "onerror", "iframe"):
            self.assertNotIn(bad, result)
        self.assertEqual(safe_url("https://user:pass@example.org"), "")

    def test_http(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.data)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(base + "/") as response:
                    page = response.read()
                    self.assertIn(b'id="deck"', page)
                    self.assertIn(b'href="/favicon.png"', page)
                    self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                with urlopen(base + "/mobile") as response:
                    self.assertIn(b'id="mobile-toolbar"', response.read())
                    self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                with urlopen(base + "/favicon.png") as response:
                    self.assertEqual(response.headers.get_content_type(), "image/png")
                    self.assertEqual(response.read(8), b"\x89PNG\r\n\x1a\n")
                from unittest.mock import patch
                request = Request(base + "/api/discover", data=json.dumps({"query": "ifixit"}).encode(),
                                  headers={"Origin": base, "Content-Type": "application/json"})
                with patch("dashboard.server.discover", return_value={"feeds": [], "warnings": []}) as discover:
                    with urlopen(request) as response:
                        self.assertEqual(json.load(response), {"feeds": [], "warnings": []})
                    discover.assert_called_once_with("ifixit")
                with urlopen(base + "/api/refresh?source=1&view=unread&limit=1") as response:
                    refresh = json.load(response)
                    self.assertEqual(refresh["counts"]["total"], 2)
                    self.assertEqual(refresh["articles"][0]["id"], str(self.id))
                with self.assertRaises(HTTPError) as invalid_refresh:
                    urlopen(base + "/api/refresh?limit=0")
                self.assertEqual(invalid_refresh.exception.code, 400)
                with urlopen(base + "/api/articles?source=1") as response:
                    self.assertEqual(len(json.load(response)["articles"]), 1)
                with urlopen(base + "/api/articles/" + str(self.id)) as response:
                    self.assertIn("Hello", json.load(response)["html"])
                req = Request(base + "/api/source-action", data=json.dumps({"id": 1, "action": "move", "section": "Custom"}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(self.db.folders.find_one({"_id": self.db.subscriptions.find_one({"_id": 1})["folder_id"]})["name"], "Custom")
                req = Request(base + "/api/source-action", data=json.dumps({"id": 1, "action": "rename", "new_name": "BBC News"}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(response.status, 200)
                req = Request(base + "/api/source-action", data=json.dumps({"id": self.db.folders.find_one({"name": "Custom"})["_id"], "action": "rename-folder", "new_name": "World"}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(self.db.folders.find_one({"_id": self.db.subscriptions.find_one({"_id": 1})["folder_id"]})["name"], "World")
                with urlopen(base + "/api/sources") as response:
                    groups = json.load(response)["groups"]
                    self.assertIn({"id": 1, "name": "BBC News", "exclude_from_all": False, "count": 1, "all_count": 1, "bookmark_count": 0, "unarchived_count": 1},
                                  next(g["sources"] for g in groups if g["name"] == "World"))
                with urlopen(base + "/api/source-rss?id=1") as response:
                    self.assertEqual(json.load(response), {"name": "BBC News", "urls": ["https://bbc.example/rss"]})
                with self.assertRaises(HTTPError) as missing:
                    urlopen(base + "/api/source-rss?id=999")
                self.assertEqual(missing.exception.code, 404)
                with self.assertRaises(HTTPError) as invalid:
                    urlopen(base + "/api/source-rss?id=invalid")
                self.assertEqual(invalid.exception.code, 400)
                with urlopen(base + "/api/opml") as response:
                    self.assertIn("attachment", response.headers["Content-Disposition"])
                    self.assertIn(b"xmlUrl", response.read())
                req = Request(base + "/api/opml", data=json.dumps({"xml": '<opml><body><outline text="Imported" xmlUrl="https://example.org/imported"/></body></opml>'}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(json.load(response)["added"], 1)
                req = Request(base + "/api/read", data=json.dumps({"id": str(self.id), "read": True}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(json.load(response)["state_change"]["value"], True)
                with urlopen(base + "/api/articles?source=1") as response:
                    self.assertTrue(json.load(response)["articles"][0]["read"])
                with urlopen(base + "/api/articles?source=1&view_read=0") as response:
                    self.assertEqual(json.load(response)["articles"], [])
                with urlopen(base + "/api/articles?source=1&view_read=1") as response:
                    self.assertEqual(len(json.load(response)["articles"]), 1)
                req = Request(base + "/api/bookmark", data=json.dumps({"id": str(self.id), "bookmarked": True}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(json.load(response)["total_bookmarked"], 2)
                with urlopen(base + "/api/articles?view=bookmarked") as response:
                    self.assertTrue(json.load(response)["articles"][0]["bookmarked"])
                with urlopen(base + "/api/articles?view=all") as response:
                    self.assertEqual(len(json.load(response)["articles"]), 1)
                req = Request(base + "/api/archive", data=json.dumps({"id": str(self.id), "archived": True}).encode(), headers={"Origin": base, "Content-Type": "application/json"})
                with urlopen(req) as response:
                    self.assertEqual(json.load(response)["state_change"]["field"], "archived")
                with urlopen(base + "/api/articles?view=unarchived") as response:
                    self.assertEqual(json.load(response)["articles"], [])
                with urlopen(base + "/api/articles?view=bookmarked") as response:
                    self.assertTrue(json.load(response)["articles"][0]["archived"])
                def post_archive(body):
                    return urlopen(Request(base + "/api/archive", data=json.dumps(body).encode(),
                        headers={"Origin": base, "Content-Type": "application/json"}))
                with post_archive({"id": str(self.id), "archived": False}) as response:
                    self.assertFalse(json.load(response)["state_change"]["value"])
                with post_archive({"action": "all", "folder_id": self.db.folders.find_one({"name": "World"})["_id"]}) as response:
                    self.assertEqual(json.load(response)["total_unarchived"], 0)
                with self.assertRaises(HTTPError) as error:
                    post_archive({"action": "all"})
                self.assertEqual(error.exception.code, 400)
                with self.assertRaises(HTTPError) as error:
                    urlopen(base + "/api/articles?view=invalid")
                self.assertEqual(error.exception.code, 400)
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(base + "/api/bookmark", data=b'{}', headers={"Origin": "http://example.com", "Content-Type": "application/json"}))
                self.assertEqual(error.exception.code, 403)
                with self.assertRaises(HTTPError) as error:
                    urlopen(base + "/api/articles?offset=-1")
                self.assertEqual(error.exception.code, 400)
            finally:
                server.shutdown()
                thread.join()

    def test_add_source_persistent_and_duplicate(self):
        from unittest.mock import patch
        import deck
        with patch("dashboard.server.threading.Thread") as thread:
            result = self.data.add_source("Example Feed", "https://example.org/rss")
            thread.return_value.start.assert_called_once()
        self.assertEqual(result["name"], "Example Feed")
        self.assertIn("Example Feed", [s.name for s in deck.configured_sources(self.db)])
        with self.assertRaises(ValueError):
            self.data.add_source("Other", "https://example.org/rss")
        with self.assertRaises(ValueError):
            self.data.add_source("Bad", "file:///etc/passwd")

    def test_read_state_persistent_shared_and_late(self):
        self.assertFalse(self.data.list([], 0)["articles"][0]["read"])
        self.data.change_read({"id": str(self.id), "read": True})
        self.assertEqual(self.data.sources()["total"], 0)
        self.assertTrue(DashboardData(self.db).detail(str(self.id))["read"])
        self.data.change_read({"id": str(self.id), "read": False})
        self.assertEqual(self.data.sources()["total"], 2)
        self.data.change_read({"action": "all", "sources": [1]})
        self.assertTrue(self.data.detail(str(self.id))["read"])
        late = self.db.articles.insert_one({"sources": [1], "time": datetime(2000, 1, 1), "download": {"status": "succeeded"}}).inserted_id
        self.assertFalse(self.data.detail(str(late))["read"])
        self.assertEqual(self.data.sources()["total"], 1)

    def test_unread_filter_and_folder_delete(self):
        self.data.change_read({"id": str(self.id), "read": True})
        self.assertEqual(self.data.list([], 0, view_read=False)["articles"], [])
        self.assertEqual(len(self.data.list([], 0, view_read=True)["articles"]), 1)
        other = catalog.insert_source(self.db, "Other news", ["https://example.org/news"], "News", format="RSS")
        self.data.jobs[other] = {"status": "downloading"}
        with self.assertRaises(ValueError):
            self.data.change_source(self.news, "delete-folder")
        self.data.jobs.clear()
        self.data.change_source(self.news, "delete-folder")
        self.assertEqual(self.db.subscriptions.count_documents({"folder_id": self.news}), 0)
        self.assertIsNotNone(self.db.subscriptions.find_one({"_id": 2}))
        self.assertIsNotNone(self.data.detail(str(self.id)))

    def test_read_ranges(self):
        from dashboard.read_state import change, contains
        state = {}
        for number in [5, 4, 3, 1, 2]:
            state = change(state, number, True)
        self.assertEqual(state, {"read_through": 5, "read_ranges": []})
        state = change(state, 3, False)
        self.assertEqual(state, {"read_through": 2, "read_ranges": [[4, 5]]})
        self.assertFalse(contains(state, 3))
        self.assertEqual(change(state, 3, True), {"read_through": 5, "read_ranges": []})

    def test_opml_import_export(self):
        xml = '<opml version="2.0"><body><outline text="Tech"><outline text="Nested"><outline text="Example" xmlUrl="https://example.org/feed"/><outline text="Example" xmlUrl="https://example.org/feed2"/><outline text="Duplicate" xmlUrl="https://example.org/feed?utm_source=x"/><outline text="Bad" xmlUrl="file:///etc/passwd"/></outline></outline></body></opml>'
        result = self.data.import_opml(xml)
        self.assertEqual(result, {"added": 2, "duplicates": 1, "invalid": 1})
        self.assertEqual(self.db.folders.find_one({"_id": self.db.subscriptions.find_one({"name": "Example"})["folder_id"]})["name"], "Tech / Nested")
        self.assertIsNotNone(self.db.subscriptions.find_one({"name": "Example (2)"}))
        self.assertEqual(self.data.import_opml(xml)["added"], 0)
        import xml.etree.ElementTree as ET
        exported = ET.fromstring(self.data.export_opml())
        self.assertIn("https://example.org/feed", [n.get("xmlUrl") for n in exported.iter("outline")])
        with self.assertRaises(ValueError):
            self.data.import_opml('<!DOCTYPE opml [<!ENTITY x "bad">]><opml><body/></opml>')

    def test_move_delete_subscription(self):
        self.data.change_source(1, "move", "New section")
        self.assertIn("BBC", [s["name"] for g in self.data.sources()["groups"] if g["name"] == "New section" for s in g["sources"]])
        self.data.change_source(1, "delete")
        self.assertNotIn("BBC", [s["name"] for g in self.data.sources()["groups"] for s in g["sources"]])
        self.assertEqual(self.data.sources()["total"], 1)
        self.assertIsNotNone(self.data.detail(str(self.id)))
        self.assertFalse(self.db.subscriptions.find_one({"_id": 1}))

    def test_rename_source_preserves_identity_and_read_state(self):
        import deck
        import xml.etree.ElementTree as ET
        self.data.change_read({"id": str(self.id), "read": True})
        article = self.db.articles.find_one({"_id": self.id})
        read_state = list(self.db.read_state.find())
        counters = list(self.db.read_counters.find())
        subscription = self.db.subscriptions.find_one({"_id": 1})
        self.data.jobs[1] = {"status": "downloading"}

        self.data.change_source(1, "rename", new_name=" BBC News.com ")
        self.assertEqual(self.db.subscriptions.find_one({"_id": 1}),
                         {**subscription, "name": "BBC News.com", "name_key": "bbc news.com"})
        source = next(s for s in deck.configured_sources(self.db) if s.id == 1)
        self.assertEqual(source.name, "BBC News.com")
        self.assertEqual(self.db.articles.find_one({"_id": self.id}), article)
        self.assertEqual(list(self.db.read_state.find()), read_state)
        self.assertEqual(list(self.db.read_counters.find()), counters)
        self.assertEqual(self.data.jobs[1], {"status": "downloading"})
        self.assertEqual(self.data.list([1], 0, view_read=False)["articles"], [])
        self.assertTrue(self.data.list([1], 0, view_read=True)["articles"][0]["read"])
        entry = next(s for g in self.data.sources()["groups"] for s in g["sources"]
                     if s["id"] == 1)
        self.assertEqual(entry, {"id": 1, "name": "BBC News.com", "exclude_from_all": False, "count": 0, "all_count": 1, "bookmark_count": 0, "unarchived_count": 1})
        outline = next(n for n in ET.fromstring(self.data.export_opml()).iter("outline")
                       if n.get("xmlUrl") == "https://bbc.example/rss")
        self.assertEqual(outline.get("text"), "BBC News.com")
        for invalid in ("", "   ", "Slashdot", "slashdot", "a\nb", "x" * 101):
            with self.assertRaises(ValueError):
                self.data.change_source(1, "rename", new_name=invalid)
        with self.assertRaises(ValueError):
            self.data.change_source(2, "rename", new_name="bbc news.com")
        with self.assertRaises(ValueError):
            self.data.change_source(999, "rename", new_name="New")
        self.assertEqual(self.db.subscriptions.find_one({"_id": 1})["name"],
                         "BBC News.com")

    def test_rename_folder_preserves_membership(self):
        catalog.insert_source(self.db, "Other news", ["https://example.org/news"], "News", format="RSS")
        self.data.change_read({"id": str(self.id), "read": True})
        article = self.db.articles.find_one({"_id": self.id})
        state = list(self.db.read_state.find())
        for invalid in ("technology", "", "x" * 101):
            with self.assertRaises(ValueError):
                self.data.change_source(self.news, "rename-folder", new_name=invalid)
        self.data.change_source(self.news, "rename-folder", new_name="Current affairs")
        groups = {g["name"]: g["sources"] for g in self.data.sources()["groups"]}
        self.assertNotIn("News", groups)
        self.assertEqual({s["name"] for s in groups["Current affairs"]}, {"BBC", "Other news"})
        self.assertEqual({s["name"] for s in groups["Technology"]}, {"Slashdot"})
        self.assertEqual(self.db.articles.find_one({"_id": self.id}), article)
        self.assertEqual(list(self.db.read_state.find()), state)
        self.assertTrue(self.data.detail(str(self.id))["read"])

    def test_source_import_job(self):
        from unittest.mock import patch
        with patch("deck.SourceRSS.update", return_value=3) as index:
            with patch("dashboard.server.pipeline.download", return_value=3) as download:
                with patch("dashboard.server.threading.Thread") as thread:
                    self.data.add_source("New Feed", "https://example.org/feed")
                    thread.call_args.kwargs["target"]()
                index.assert_called_once_with(db=self.db)
                download.assert_called_once_with(self.db, [self.db.subscriptions.find_one({"name": "New Feed"})["_id"]], limit=100)
        self.assertEqual(self.data.source_job(self.db.subscriptions.find_one({"name": "New Feed"})["_id"]),
                         {"status": "complete", "indexed": 3, "attempts": 3})

