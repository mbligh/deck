import unittest
import io
from contextlib import redirect_stdout
from unittest.mock import patch, Mock
from datetime import timedelta
import mongomock
import requests
import deck
import pipeline as p


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient(tz_aware=True).deck
        self.source = deck.Source("Example", "https://example.com")
        self.source.entries = [deck.Entry(self.source, "1", "Title", link="https://example.com/a")]
        p.index_entries(self.source, self.db)
        self.article = self.db.articles.find_one()

    def test_retry_failed_any_error_is_source_scoped_and_non_destructive(self):
        rows = [
            {"url": "https://www.economist.com/a", "sources": [1], "download": {"status": "failed", "attempts": 1, "error": "HTTP 403"}},
            {"url": "https://example.org/b", "sources": [1, 2], "download": {"status": "failed", "attempts": 5, "error": "Timeout"}},
            {"url": "https://example.org/c", "sources": [2], "download": {"status": "failed", "attempts": 1, "error": "HTTP 404"}},
            {"url": "https://example.org/d", "sources": [1], "download": {"status": "succeeded", "attempts": 1}, "cooked": "keep"},
            {"url": "https://example.org/e", "sources": [1], "download": {"status": "downloading", "attempts": 1, "token": "active", "lease_until": p.now()+p.LEASE}},
            {"url": "https://example.org/f", "sources": [1], "download": {"status": "retry", "attempts": 2, "next_attempt": p.now()+p.LEASE}},
        ]
        self.db.articles.insert_many(rows)
        before = list(self.db.articles.find())
        self.assertEqual(p.retry_failed(self.db, [1], dry_run=True), 2)
        self.assertEqual(list(self.db.articles.find()), before)
        with self.assertRaises(ValueError):
            p.retry_failed(self.db, [])
        self.assertEqual(p.retry_failed(self.db, [1]), 2)
        for row in rows[:2]:
            saved = self.db.articles.find_one({"url": row["url"]})
            self.assertEqual(saved["download"]["status"], "pending")
            self.assertEqual(saved["download"]["attempts"], 0)
            self.assertIsNone(saved["download"]["error"])
            self.assertLessEqual(saved["download"]["next_attempt"], p.now())
            self.assertEqual(saved["sources"], row["sources"])
        for row in before:
            if row["url"] not in {r["url"] for r in rows[:2]}:
                self.assertEqual(self.db.articles.find_one({"_id": row["_id"]}), row)
        self.assertEqual(p.retry_failed(self.db, [1]), 0)

    def test_download_reports_terminal_http_failure(self):
        output = io.StringIO()
        with patch.object(p, "fetch", side_effect=p.FetchFailure("HTTP 403", permanent=True)), redirect_stdout(output):
            self.assertEqual(p.download(self.db), 1)
        self.assertIn("DOWNLOAD START https://example.com/a (attempt 1)", output.getvalue())
        self.assertIn("DOWNLOAD FAILED https://example.com/a: HTTP 403", output.getvalue())
        self.assertIn("succeeded=0, failed=1, retry=0", output.getvalue())

    def test_download_reports_retry(self):
        output = io.StringIO()
        with patch.object(p, "fetch", side_effect=p.FetchFailure("HTTP 503")), redirect_stdout(output):
            self.assertEqual(p.download(self.db), 1)
        self.assertIn("DOWNLOAD RETRY https://example.com/a: HTTP 503; next attempt", output.getvalue())
        self.assertIn("succeeded=0, failed=0, retry=1", output.getvalue())

    def test_download_reports_success(self):
        output = io.StringIO()
        raw = b"<html><article><p>Hello world</p></article></html>"
        with patch.object(p, "fetch", return_value=(raw, None, "text/html")), redirect_stdout(output):
            self.assertEqual(p.download(self.db), 1)
        self.assertIn("DOWNLOAD SUCCEEDED https://example.com/a:", output.getvalue())
        self.assertIn("parse succeeded", output.getvalue())
        self.assertIn("succeeded=1, failed=0, retry=0", output.getvalue())
        self.assertTrue(self.db.articles.find_one()["read_seq"])

    def test_download_completion_allocates_before_batch_ends(self):
        article = p.claim(self.db, self.article, p.now(), "test")
        p.finish(self.db, article, "test", {"download.status": "succeeded"})
        saved = self.db.articles.find_one({"_id": article["_id"]})
        self.assertEqual(saved["read_seq"][str(self.source.id)], 1)

    def test_normalization(self):
        self.assertEqual(p.normalize_url("HTTPS://EXAMPLE.com:443/a?id=1&utm_source=test#x"),
                         "https://example.com/a?id=1")
        self.assertEqual(p.normalize_url("../x", "https://example.com/a/b"), "https://example.com/x")
        self.assertEqual(p.normalize_url("https://example.com/a?k=2&k=1"), "https://example.com/a?k=2&k=1")
        for bad in ("javascript:x", "https://user:pass@example.com", None):
            with self.assertRaises(ValueError):
                p.normalize_url(bad)

    def test_claim_recovery_and_fencing(self):
        stamp = p.now()
        first = p.claim(self.db, self.article, stamp, "a")
        self.assertIsNotNone(first)
        self.assertIsNone(p.claim(self.db, self.article, stamp, "b"))
        second = p.claim(self.db, self.article, stamp + p.LEASE, "b")
        self.assertEqual(second["download"]["attempts"], 2)
        self.assertEqual(p.finish(self.db, first, "a", {"download.status": "succeeded"}).modified_count, 0)
        self.assertEqual(p.finish(self.db, second, "b", {"download.status": "failed"}).modified_count, 1)

    def test_site_groups_and_cooldown(self):
        policy = p.SitePolicy()
        key, delay = policy.resolve("https://www.bbc.com/a")
        self.assertEqual(key, policy.resolve("https://www.bbc.co.uk/b")[0])
        stamp = p.now()
        self.assertIsNotNone(p.acquire_site(self.db, key, stamp, "a"))
        self.assertIsNone(p.acquire_site(self.db, key, stamp, "b"))
        p.release_site(self.db, key, "a", delay)
        self.assertIsNone(p.acquire_site(self.db, key, p.now(), "b"))
        self.assertIsNotNone(p.acquire_site(self.db, key, p.now()+timedelta(seconds=delay+1), "b"))
        p.release_site(self.db, key, "a", 999)
        self.assertEqual(self.db.sites.find_one()["token"], "b")

    def test_success_reindex_and_dry_run(self):
        raw = b"<html><article><p>Hello world</p></article></html>"
        with patch.object(p, "fetch", return_value=(raw, None, "text/html")):
            self.assertTrue(p.download_one(self.db, self.article, p.SitePolicy(), Mock()))
        row = self.db.articles.find_one()
        self.assertEqual(p.unpack_raw_html(row), raw)
        self.assertEqual(row["download"]["status"], "succeeded")
        self.assertIn("Hello world", row["cooked"])
        p.index_entries(self.source, self.db)
        other = deck.Source("Other", "https://example.com")
        other.entries = [deck.Entry(other, "2", "Title", link="https://example.com/a#b")]
        p.index_entries(other, self.db)
        row = self.db.articles.find_one()
        self.assertEqual(set(row["sources"]), {"Example", "Other"})
        self.assertEqual(set(row["read_seq"]), {"Example", "Other"})
        self.assertEqual(p.unpack_raw_html(row), raw)
        before = list(self.db.articles.find()), list(self.db.sites.find()), self.db.articles.index_information()
        p.index_entries(self.source, self.db, dry_run=True)
        p.download(self.db, dry_run=True)
        self.assertEqual(before, (list(self.db.articles.find()), list(self.db.sites.find()), self.db.articles.index_information()))

    def test_parse_failure_preserves_raw(self):
        raw = b"<html></html>"
        with patch.object(p, "fetch", return_value=(raw, None, "text/html")):
            p.download_one(self.db, self.article, p.SitePolicy(), Mock())
        row = self.db.articles.find_one()
        self.assertEqual(row["download"]["status"], "succeeded")
        self.assertEqual(row["parse"]["status"], "failed")
        self.assertNotIn("cooked", row)
        self.assertNotIn("markdown", row)
        self.assertEqual(p.unpack_raw_html(row), raw)

    def test_retry_after(self):
        with patch.object(p, "fetch", side_effect=p.FetchFailure("HTTP 429", delay=600)):
            p.download_one(self.db, self.article, p.SitePolicy(), Mock())
        row = self.db.articles.find_one()
        self.assertEqual(row["download"]["status"], "retry")
        self.assertGreater(row["download"]["next_attempt"], p.now()+timedelta(seconds=590))
        self.assertGreater(self.db.sites.find_one()["next_allowed"], p.now()+timedelta(seconds=590))

    def test_exhausted_lease(self):
        self.db.articles.update_one({}, {"$set": {"download.attempts": p.MAX_ATTEMPTS,
            "download.status": "downloading", "download.lease_until": p.EPOCH}})
        self.assertEqual(p.download(self.db), 0)
        self.assertEqual(self.db.articles.find_one()["download"]["status"], "failed")

    def test_download_limit_per_source(self):
        db = self.db
        db.articles.delete_many({})
        for i, names in enumerate((["A"], ["A"], ["B"], ["B"], ["C"])):
            db.articles.insert_one({"url": f"https://example.com/{i}", "sources": names,
                "inserted": p.now() + timedelta(seconds=i),
                "download": {"status": "pending", "attempts": 0, "next_attempt": p.EPOCH}})
        def attempt(db, candidate, policy, session, outcomes=None):
            db.articles.update_one({"_id": candidate["_id"]}, {"$set": {"download.status": "succeeded"}})
            return True
        with patch.object(p, "download_one", side_effect=attempt), patch.object(p.time, "sleep"):
            self.assertEqual(p.download(db, ["A", "B"], limit=1), 2)
            self.assertEqual(db.articles.count_documents({"download.status": "succeeded", "sources": "C"}), 0)
            self.assertEqual(p.download(db, limit=1), 3)

    def test_download_shared_article_counts_once_per_source(self):
        self.db.articles.update_one({}, {"$set": {"sources": ["A", "B"]}})
        self.db.articles.insert_one({"url": "https://example.com/second", "sources": ["B"],
            "inserted": p.now() + timedelta(seconds=1),
            "download": {"status": "pending", "attempts": 0, "next_attempt": p.EPOCH}})
        def attempt(db, candidate, policy, session, outcomes=None):
            db.articles.update_one({"_id": candidate["_id"]}, {"$set": {"download.status": "succeeded"}})
            return True
        with patch.object(p, "download_one", side_effect=attempt) as fetch, patch.object(p.time, "sleep"):
            self.assertEqual(p.download(self.db, ["A", "B"], limit=1), 1)
            self.assertEqual(fetch.call_count, 1)

    def test_dry_run_empty_database(self):
        db = mongomock.MongoClient().deck
        p.index_entries(self.source, db, dry_run=True)
        p.download(db, dry_run=True)
        self.assertEqual(db.list_collection_names(), [])

    def test_redirect_throttled(self):
        with patch.object(p, "fetch", side_effect=[(None, "https://other.test/a", None),
                (b"<html><body>OK</body></html>", None, "text/html")]):
            p.download_one(self.db, self.article, p.SitePolicy(), Mock())
        self.assertEqual(self.db.sites.count_documents({}), 2)
        self.assertEqual(self.db.articles.find_one()["download"]["final_url"], "https://other.test/a")

    def test_bbc_tracking_and_audio(self):
        self.assertEqual(p.normalize_url("https://www.bbc.co.uk/news/a?at_medium=RSS&at_campaign=rss&ocid=x&id=2"), "https://www.bbc.co.uk/news/a?id=2")
        self.assertEqual(p.normalize_url("https://example.com/a?ocid=x"), "https://example.com/a?ocid=x")
        self.source.entries = [deck.Entry(self.source, "2", "Audio", link="https://www.bbc.co.uk/sounds/play/123")]
        self.assertEqual(p.index_entries(self.source, self.db), 0)

    def test_visually_hidden_metadata_removed(self):
        raw = b'<article><div data-testid="metadata"><ul><li><div class="visually-hidden">Published</div><time data-testid="timestamp">10 December 2026</time></li></ul></div><p>Real article.</p><ul><li>Actual fact</li></ul></article>'
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Real article.</p>") as extract:
            p.Downloader().parse_html(raw)
        cleaned = extract.call_args.args[0]
        self.assertNotIn("Published", cleaned)
        self.assertIn("10 December", cleaned)
        self.assertIn("Real article.", cleaned)
        self.assertIn("Actual fact", cleaned)

    def test_primary_article_selection(self):
        from bs4 import BeautifulSoup
        prose = "Actual article prose. " * 20
        raw = f'<main><article><h1>Story</h1><p>{prose}</p></article><article><h2>Other</h2><p>{prose}</p></article></main>'
        self.assertEqual(p.primary_article(BeautifulSoup(raw, "html.parser")).h1.text, "Story")
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Actual article prose.</p>") as extract:
            p.parse_html(raw)
            self.assertNotIn("Other", extract.call_args.args[0])
        ambiguous = raw.replace("<h2>Other</h2>", "<h1>Other</h1>")
        self.assertIsNone(p.primary_article(BeautifulSoup(ambiguous, "html.parser")))
        short = "<main><article><p>Teaser</p></article></main>"
        self.assertIsNone(p.primary_article(BeautifulSoup(short, "html.parser")))

    def test_register_paid_content_excluded_at_indexing(self):
        db = mongomock.MongoClient().deck
        source = deck.Source("Mixed", "https://example.com")
        excluded = [
            "https://www.theregister.com/ai-and-ml/2026/12/22/partner-content-the-missing-middle-of-ai-infrastructure/5317749",
            "https://www.theregister.com/news/partner-content-example/",
            "https://theregister.com/news/PARTNER-CONTENT-example/123?ref=feed",
            "https://www.theregister.co.uk/news/sponsored-example/123",
            "https://theregister.co.uk/news/sponsored-example",
        ]
        retained = [
            "https://www.theregister.com/news/new-partner-content-rules",
            "https://www.theregister.com/news/how-sponsored-content-works/123",
            "https://example.com/news/partner-content-example/123",
            "https://www.theregister.com.evil.test/news/sponsored-example/123",
        ]
        for url in excluded:
            with self.subTest(url=url):
                self.assertFalse(p.downloader_for(url).accept_url(url))
        for url in retained:
            with self.subTest(url=url):
                self.assertTrue(p.downloader_for(url).accept_url(url))
        source.entries = [deck.Entry(source, str(i), "Title", link=url)
                          for i, url in enumerate(excluded + retained)]
        self.assertEqual(p.index_entries(source, db, dry_run=True), len(retained))
        self.assertEqual(db.articles.count_documents({}), 0)
        self.assertEqual(p.index_entries(source, db), len(retained))
        self.assertEqual({row["url"] for row in db.articles.find()}, set(retained))

    def test_register_body_fallback(self):
        prose = "Actual article prose. " * 20
        raw = f'<main><article><h1>Story</h1><div class="bodytext"><p>{prose}</p></div></article><section>TOP STORIES</section></main>'
        adapter = p.downloader_for("https://www.theregister.com/news/a")
        self.assertIsInstance(adapter, p.RegisterDownloader)
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", side_effect=[None, "<p>Actual article prose.</p>"]) as extract:
            result = adapter.parse_html(raw)
            self.assertIn("Actual article prose", result["markdown"])
            self.assertNotIn("TOP STORIES", extract.call_args.args[0])
            self.assertNotIn("<h1>", extract.call_args.args[0])
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=None):
            with self.assertRaises(ValueError):
                adapter.parse_html(raw)

    def test_absolute_references_before_extraction(self):
        from bs4 import BeautifulSoup
        raw = """<html><head><base href="/assets/"></head><body><article>
          <a href="../page?x=1#part">Link</a><a href="#anchor">Anchor</a>
          <img src="pic.jpg?signature=abc&amp;x=2" srcset="small.jpg 1x, //cdn.test/large.jpg 2x">
          <img src="/root.jpg"><img src="https://cdn.test/existing.jpg">
          <a href="mailto:test@example.com">Email</a><video poster="poster.jpg"></video>
          <img srcset="data:image/png;base64,abc 1x, next.jpg 2x">
          <blockquote cite="../quote">Quote</blockquote>
        </article></body></html>"""
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Article</p>") as extract:
            p.parse_html(raw, base_url="https://example.com/news/item")
        soup = BeautifulSoup(extract.call_args.args[0], "html.parser")
        self.assertEqual([a["href"] for a in soup.find_all("a")], [
            "https://example.com/page?x=1#part", "https://example.com/assets/#anchor", "mailto:test@example.com"])
        self.assertEqual(soup.img["src"], "https://example.com/assets/pic.jpg?signature=abc&x=2")
        self.assertEqual(soup.img["srcset"], "https://example.com/assets/small.jpg 1x, https://cdn.test/large.jpg 2x")
        self.assertEqual(soup.find_all("img")[1]["src"], "https://example.com/root.jpg")
        self.assertEqual(soup.find_all("img")[2]["src"], "https://cdn.test/existing.jpg")
        self.assertEqual(soup.find_all("img")[3]["srcset"], "data:image/png;base64,abc 1x, https://example.com/assets/next.jpg 2x")
        self.assertEqual(soup.video["poster"], "https://example.com/assets/poster.jpg")
        self.assertEqual(soup.blockquote["cite"], "https://example.com/quote")

    def test_lazy_image_normalization(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup('<img src="data:image/gif;base64,AAAA" data-src="/photo.jpg" data-srcset="/photo.jpg 1x, /large.jpg 2x"><img src="/real.jpg" data-src="/other.jpg"><img data-lazy-src="/lazy.jpg"><img src="data:image/png;base64,AAAA" data-src="javascript:bad">', "html.parser")
        p.normalize_lazy_images(soup)
        p.absolutize_references(soup, "https://example.com/news/item")
        images = soup.find_all("img")
        self.assertEqual(images[0]["src"], "https://example.com/photo.jpg")
        self.assertEqual(images[0]["srcset"], "https://example.com/photo.jpg 1x, https://example.com/large.jpg 2x")
        self.assertEqual(images[1]["src"], "https://example.com/real.jpg")
        self.assertEqual(images[2]["src"], "https://example.com/lazy.jpg")
        self.assertTrue(images[3]["src"].startswith("data:"))

    def test_featured_image_extraction(self):
        raw = """<html><body><main><article><header><h1>News</h1></header>
            <figure><img src="data:image/gif;base64,AAAA" data-src="/cover.jpg"></figure>
            <div class="entry-content"><p>The article describes a new television show and its cast.
            The story includes several well-known actors and writers. The first season was successful
            and has attracted a large international audience.</p>
            <p>The producers discuss the <em>‘<a href="/show">previous show</a>’</em>
            and explain their plans for the next season in considerable detail.</p></div>
            </article></main></body></html>"""
        result = p.parse_html(raw, base_url="https://example.com/news/item")
        self.assertIn("https://example.com/cover.jpg", result["cooked"])
        self.assertIn("https://example.com/cover.jpg", result["markdown"])
        self.assertIn("previous show", result["markdown"])

    def test_featured_image_ambiguous_or_duplicate(self):
        from bs4 import BeautifulSoup
        for markup in (
            '<figure><img src="a.jpg"></figure><figure><img src="b.jpg"></figure><div class="entry-content"><p>Text</p></div>',
            '<figure><img src="a.jpg"></figure><div class="entry-content"><img src="a.jpg"><p>Text</p></div>',
            '<figure><img src="a.jpg"></figure><div><p>Unmarked body</p></div>',
        ):
            soup = BeautifulSoup("<article>" + markup + "</article>", "html.parser")
            before = str(soup)
            p.normalize_featured_image(soup.article)
            self.assertEqual(str(soup), before)

    def test_image_caption_layout_table(self):
        from bs4 import BeautifulSoup
        raw = """<html><body><article><p>Introductory article text explaining the topic in some detail.</p>
          <table><tbody><tr><td><a href="photo.jpg"><img src="photo.jpg" alt="Photo"></a></td></tr>
          <tr><td><i>A useful caption</i></td></tr></tbody></table>
          <p>More article prose explaining the details of the photograph and its context.</p></article></body></html>"""
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Article</p>") as extract:
            p.parse_html(raw, base_url="https://example.com/news/item")
        soup = BeautifulSoup(extract.call_args.args[0], "html.parser")
        self.assertIsNone(soup.table)
        self.assertEqual(soup.figure.img["src"], "https://example.com/news/photo.jpg")
        self.assertEqual(soup.figcaption.i.text, "A useful caption")
        result = p.parse_html(raw, base_url="https://example.com/news/item")
        self.assertIn("https://example.com/news/photo.jpg", result["cooked"])
        self.assertIn("https://example.com/news/photo.jpg", result["markdown"])

    def test_data_tables_untouched(self):
        from bs4 import BeautifulSoup
        raw = """<table><tr><th>Image</th><th>Description</th></tr><tr><td><img src="a.jpg"></td><td>Data</td></tr></table>
          <table><tr><td><img src="b.jpg"></td><td>Data</td></tr><tr><td>Caption</td></tr></table>
          <table><tr><td><img src="c.jpg">Label</td></tr><tr><td>Data</td></tr></table>"""
        soup = BeautifulSoup(raw, "html.parser")
        before = str(soup)
        p.normalize_image_tables(soup)
        self.assertEqual(str(soup), before)

    def test_double_break_paragraphs(self):
        from bs4 import BeautifulSoup
        raw = """<table><tr><td><font size="2">Before <a href="detail.html">linked words</a>
        and the rest of the sentence.<br>Still the same paragraph.<br> 
<br><br>
        Second <em>formatted</em> paragraph.<br><br><img src="photo.jpg"><br><br>
        Last paragraph.</font></td></tr></table>"""
        soup = BeautifulSoup(raw, "html.parser")
        p.normalize_break_paragraphs(soup)
        paragraphs = soup.td.find_all("p", recursive=False)
        if not paragraphs:
            paragraphs = soup.td.div.find_all("p", recursive=False)
        self.assertEqual(len(paragraphs), 4)
        self.assertEqual(paragraphs[0].a.text, "linked words")
        self.assertIn("and the rest of the sentence.", paragraphs[0].get_text())
        self.assertEqual(len(paragraphs[0].find_all("br")), 1)
        self.assertEqual(paragraphs[1].em.text, "formatted")
        self.assertEqual(paragraphs[2].img["src"], "photo.jpg")
        before = str(soup)
        p.normalize_break_paragraphs(soup)
        self.assertEqual(str(soup), before)

    def test_double_breaks_preserve_structured_markup(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup("""<article><p>First<br><br>Second</p>
            <div><p>Existing</p><br><br>Text</div>
            <pre>One<br><br>Two</pre><p><font>One<br><br>Two</font></p>
            <div>One<br>Two</div><div><br><br>Only one paragraph<br><br></div></article>""", "html.parser")
        before = str(soup)
        p.normalize_break_paragraphs(soup)
        self.assertEqual(str(soup), before)

    def test_legacy_inline_link_extraction(self):
        from bs4 import BeautifulSoup
        raw = """<html><body><table><tr><td><font size="2">
            This article introduces a topic and explains why it is important to readers.<br><br>
            The author discusses the <a href="detail.html">original research</a>
            and explains the remaining details of the argument. The results deserve further discussion.<br><br>
            The final paragraph describes further implications and summarizes the preceding ideas.
            </font></td></tr></table></body></html>"""
        result = p.parse_html(raw, base_url="https://example.com/news/item")
        soup = BeautifulSoup(result["cooked"], "html.parser")
        link = soup.find("a", href="https://example.com/news/detail.html")
        self.assertIsNotNone(link)
        self.assertIn("remaining details", link.find_parent("p").get_text())
        self.assertIn("remaining details", result["markdown"])
        self.assertIn("[original research](https://example.com/news/detail.html)", result["markdown"])

    def test_generic_paragraph_normalization(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup('<div class="p other" id="keep">One <a href="/a">link</a> here.</div><div class="p"><span><ul><li>Block</li></ul></span></div><div class="p"><p>Existing</p></div><div class="paragraph">Ordinary</div>', "html.parser")
        p.normalize_paragraphs(soup)
        self.assertEqual(str(soup.find(id="keep").p), '<p>One <a href="/a">link</a> here.</p>')
        self.assertEqual(soup.find(id="keep")["class"], ["p", "other"])
        self.assertIsNone(soup.select("div.p")[1].p)
        self.assertEqual(len(soup.select("div.p")[2].find_all("p")), 1)
        self.assertIsNone(soup.select_one(".paragraph").p)
        before = str(soup)
        p.normalize_paragraphs(soup)
        self.assertEqual(str(soup), before)
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Extracted</p>") as extract:
            p.Downloader().parse_html('<div class="p">One <a href="/a">link</a> here.</div>')
        self.assertIn('<p>One <a href="/a">link</a> here.</p>', extract.call_args.args[0])

    def test_slashdot_inline_whitespace(self):
        raw = b'<html><body><article><div class="p" id="text-123">The company has <a href="https://example.com">announced</a> a new product, <a href="https://example.org">today</a>. <i>The announcement includes several details about the product and when it will become available to customers.<br/><br/>The final quoted paragraph describes the next steps in the launch and the expected availability of the product.</i></div></article></body></html>'
        adapter = p.downloader_for("https://news.slashdot.org/story/a")
        self.assertIsInstance(adapter, p.SlashdotDownloader)
        result = adapter.parse_html(raw)
        self.assertIn("has <a", result["cooked"])
        self.assertIn("</a> a new product", result["cooked"])
        self.assertIn("</a>.", result["cooked"])
        self.assertEqual(result["cooked"].count("The final quoted paragraph"), 1)

    def test_mixed_block_and_inline_prose(self):
        from bs4 import BeautifulSoup
        raw = b"""<html><body><main><h1>A feature article</h1>
          <div class="FeatureByline">By <b>A Writer</b><br>Today</br></div>
          The first paragraph introduces an important topic and describes the
          <a href="/old">old scheduler</a>
          attempt, the <a href="/new">new scheduler</a>, and <i>how</i>
          a task runs. The next example is <em>pre</em>emption, not two words.
          <p>The second paragraph contains further details about the topic.
          <p>The third paragraph contains the final conclusions.</main></body></html>"""
        # Exercise both a fresh response and the legacy storage parser,
        # which serializes omitted closing p tags as nested p elements.
        stored = p.unpack_raw_html({"raw_html": p.pack_raw_html(raw),
                                    "raw_html_encoding": p.RAW_ENCODING})
        for page in (raw, stored):
            for url in ("https://lwn.net/Articles/example/", "https://example.com/article"):
                with self.subTest(stored=page is stored, url=url):
                    result = p.downloader_for(url).parse_html(page, base_url=url)
                    soup = BeautifulSoup(result["cooked"], "html.parser")
                    paragraph = soup.find("a", href=p.absolute_reference("/old", url)).find_parent("p")
                    self.assertEqual(" ".join(paragraph.get_text().split()),
                        "The first paragraph introduces an important topic and describes the "
                        "old scheduler attempt, the new scheduler, and how a task runs. "
                        "The next example is preemption, not two words.")
                    self.assertEqual(len(paragraph.find_all("a")), 2)
                    self.assertEqual(paragraph.i.text, "how")
                    self.assertEqual(" ".join(paragraph.find_next_sibling("p").get_text().split()),
                                     "The second paragraph contains further details about the topic.")
                    self.assertEqual(" ".join(paragraph.find_next_sibling("p").find_next_sibling("p").get_text().split()),
                                     "The third paragraph contains the final conclusions.")
                    markdown = " ".join(result["markdown"].split())
                    self.assertIn("old scheduler](", markdown)
                    self.assertIn(") attempt,", markdown)
                    self.assertIn("*how* a task", markdown)
                    self.assertIn("*pre*emption,", markdown)

    def test_mixed_paragraph_normalization_preserves_structure(self):
        from bs4 import BeautifulSoup
        raw = """<main><div>Byline</div>First <a href="/x">link</a>,
          <em>formatted</em> text.<p>Existing paragraph.</p>
          Between <span>blocks</span>.<ul><li>List item</li></ul>
          <pre>  exact spacing
  stays</pre><figure><img src="/photo.jpg"></figure>
          <div><a href="/a">One</a> <a href="/b">Two</a></div>
          <table><tr><td><div>Cell <b>text</b><p>Cell paragraph</p></div></td></tr></table>
          <div class="caption">A <em>caption</em></div></main>"""
        soup = BeautifulSoup(raw, "lxml")
        untouched = [str(soup.select_one(selector)) for selector in
                     ("ul", "pre", "figure", "table", ".caption", 'div:has(> a[href="/a"])')]
        p.normalize_mixed_paragraphs(soup)
        paragraphs = soup.main.find_all("p", recursive=False)
        self.assertEqual(len(paragraphs), 3)
        self.assertEqual(" ".join(paragraphs[0].get_text().split()), "First link, formatted text.")
        self.assertEqual(paragraphs[1].text, "Existing paragraph.")
        self.assertEqual(paragraphs[2].get_text().strip(), "Between blocks.")
        self.assertEqual(untouched, [str(soup.select_one(selector)) for selector in
                         ("ul", "pre", "figure", "table", ".caption", 'div:has(> a[href="/a"])')])
        before = str(soup)
        p.normalize_mixed_paragraphs(soup)
        self.assertEqual(str(soup), before)

    def test_clean_paragraphs(self):
        result = p.parse_html(b"<article><button>Share</button><p>Save</p><p>Real <a>article</a> text.</p></article>")
        self.assertIn("Real", result["cooked"])
        self.assertNotIn("<button", result["cooked"])

    def test_request_count_and_terminal_state(self):
        with patch.object(p, "fetch", return_value=(b"<article><p>OK</p></article>", None, "text/html")):
            p.download_one(self.db, self.article, p.SitePolicy(), Mock())
        self.assertNotIn("next_attempt", self.db.articles.find_one()["download"])
        site = self.db.sites.find_one()
        self.assertEqual(site["request_count"], 1)
        self.assertIn("last_request", site)

    def test_downloader_selection_and_media(self):
        self.assertIsInstance(p.downloader_for("https://www.bloomberg.com/news/a"), p.BloombergDownloader)
        self.assertIsInstance(p.downloader_for("https://www.bbc.co.uk/news/a"), p.BBCDownloader)
        self.assertIs(type(p.downloader_for("https://example.com/a")), p.Downloader)
        for kind in ("audio", "videos"):
            url = f"https://www.bloomberg.com/news/{kind}/example"
            self.source.entries = [deck.Entry(self.source, "2", "Media", link=url)]
            self.assertEqual(p.index_entries(self.source, self.db), 0)
            self.db.articles.update_one({"_id": self.article["_id"]}, {"$set": {"url": url, "download.status": "pending", "download.next_attempt": p.now()}})
            candidate = self.db.articles.find_one()
            with patch.object(p, "fetch") as fetch:
                self.assertFalse(p.download_one(self.db, candidate, p.SitePolicy(), Mock()))
                fetch.assert_not_called()
            row = self.db.articles.find_one()
            self.assertEqual(row["parse"]["status"], "skipped")
            self.assertEqual(row["download"]["attempts"], 0)

    def test_ft_curl_dispatch(self):
        for host in ("www.ft.com", "amp.ft.com", "a.b.ft.com", "www.economist.com", "a.b.economist.com"):
            url = f"https://{host}/content/a"
            adapter = p.downloader_for(url)
            self.assertIsInstance(adapter, p.DefaultCurlDownloader)
            with patch.object(p, "fetch_curl", return_value=(b"html", None, "text/html")) as fetch:
                self.assertEqual(adapter.fetch(url, Mock(), 123), (b"html", None, "text/html"))
                fetch.assert_called_once_with(url, 123, user_agent=None)
        for url in ("http://www.ft.com/a", "https://ft.com/a",
                    "https://notft.com/a", "https://www.ft.com.example.org/a",
                    "http://www.economist.com/a", "https://economist.com/a",
                    "https://www.economist.com.example.org/a"):
            self.assertIs(type(p.downloader_for(url)), p.Downloader)

    def test_f1technical_curl_dispatch(self):
        for host in ("f1technical.net", "www.f1technical.net"):
            for scheme in ("https", "http"):
                url = f"{scheme}://{host}/news/29662"
                adapter = p.downloader_for(url)
                self.assertIsInstance(adapter, p.DefaultCurlDownloader)
                with patch.object(p, "fetch_curl", return_value=(b"html", None, "text/html")) as fetch:
                    self.assertEqual(adapter.fetch(url, Mock(), 123), (b"html", None, "text/html"))
                    fetch.assert_called_once_with(url, 123, user_agent=None)
        self.assertIs(type(p.downloader_for("https://www.f1technical.net.example.org/a")), p.Downloader)

    def test_ft_curl_uses_default_user_agent(self):
        url = "https://www.ft.com/content/a"
        with patch.object(p.subprocess, "run", return_value=Mock(returncode=7)) as run:
            with self.assertRaisesRegex(p.FetchFailure, "curl exit 7"):
                p.downloader_for(url).fetch(url, Mock(), p.time.monotonic() + 10)
            argv = run.call_args.args[0]
            self.assertEqual(argv[0], "curl")
            self.assertNotIn("--user-agent", argv)
            self.assertIn("--max-filesize", argv)
            self.assertNotIn("--location", argv)
            self.assertEqual(argv[-1], url)

    def test_bloomberg_curl_dispatch(self):
        with patch.object(p, "fetch_curl", return_value=(b"html", None, "text/html")) as fetch:
            result = p.BloombergDownloader().fetch("https://www.bloomberg.com/news/a", Mock(), 123)
            self.assertEqual(result, (b"html", None, "text/html"))
            fetch.assert_called_once_with("https://www.bloomberg.com/news/a", 123)

    def test_extraction_failure_omits_cooked(self):
        self.db.articles.update_one({}, {"$set": {"download.status": "succeeded", "raw_html": b"<html></html>", "cooked": "stale", "markdown": "stale"}})
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=None):
            p.parse_pending(self.db)
        row = self.db.articles.find_one()
        self.assertEqual(row["parse"]["status"], "failed")
        self.assertNotIn("cooked", row)

    def test_trafilatura_output(self):
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Extracted article</p>") as extract:
            result = p.parse_html(b"<html><nav>Menu</nav><article>Article</article></html>")
        self.assertEqual(result["cooked"], "<p>Extracted article</p>")
        self.assertEqual(result["markdown"], "Extracted article")
        self.assertNotIn("Menu", extract.call_args.args[0])
        self.assertEqual(extract.call_args.kwargs["output_format"], "html")
        self.assertTrue(extract.call_args.kwargs["favor_precision"])

    def test_markdown_formatting(self):
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value='<h2>Heading</h2><p><strong>Bold</strong> <a href="https://example.com">Link</a></p>') as extract:
            result = p.parse_html(b"<article>Example</article>")
        self.assertIn("## Heading", result["markdown"])
        self.assertIn("**Bold**", result["markdown"])
        self.assertIn("[Link](https://example.com)", result["markdown"])
        extract.assert_called_once()

    def test_related_tail_cleanup(self):
        body = '<p>Article body</p><h2>Related topics</h2><ul><li><graphic src="/photo.jpg"/></li></ul>'
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=body):
            result = p.parse_html(b"<article>Example</article>")
        self.assertEqual(result["cooked"], "<p>Article body</p>")
        self.assertEqual(result["markdown"], "Article body")

    def test_related_heading_with_prose_preserved(self):
        body = '<p>Article body</p><h2>Related topics</h2><p>Substantive discussion.</p><h2>Conclusion</h2><p>More prose.</p>'
        self.assertEqual(p.remove_related_sections(body), body)
        body = '<p>Article body</p><h2>Related topics</h2><ul><li>Link</li></ul><h2>Conclusion</h2><p>More prose.</p>'
        self.assertEqual(p.remove_related_sections(body), body)

    def test_bbc_video_excluded(self):
        for host in ("www.bbc.com", "www.bbc.co.uk"):
            url = f"https://{host}/news/videos/example"
            self.assertFalse(p.downloader_for(url).accept_url(url))
            self.source.entries = [deck.Entry(self.source, "v", "Video", link=url)]
            self.assertEqual(p.index_entries(self.source, self.db), 0)

    def test_related_prefixes_and_promotional_banner(self):
        for label in ("More from Nigeria", "Read more about science", "More on this story"):
            body = f'<p>Main prose</p><h2>{label}</h2><ul><li><a href="/a">Other article</a></li></ul>'
            self.assertEqual(p.remove_related_sections(body), "<p>Main prose</p>")
        body = '<p>Main prose</p><graphic src="/photo.jpg" alt="A real photo"/><graphic src="/banner.png" alt="A promotional banner"/>'
        self.assertEqual(p.remove_related_sections(body), '<p>Main prose</p><graphic alt="A real photo" src="/photo.jpg"></graphic>')
        body = '<p>Main prose</p><h2>More from our newsletter</h2><graphic src="/banner.png" alt="Newsletter banner"/><p>Our news in your inbox. <a href="/signup">Sign up for the newsletter here</a></p>'
        self.assertEqual(p.remove_related_sections(body), "<p>Main prose</p>")

    def test_related_prefix_preserves_plain_lists_and_middle_sections(self):
        for body in (
            '<p>Main prose</p><h2>More on the findings</h2><ul><li>Actual fact</li></ul>',
            '<p>Main prose</p><h2>More from the author</h2><p>Actual prose</p>',
            '<p>Main prose</p><graphic src="/banner.png" alt="Promotional banner"/><p>Later prose</p>',
            '<p>Main prose</p><graphic src="/photo.png" alt="A banner at a protest"/>',
        ):
            self.assertEqual(p.remove_related_sections(body), body)

    def test_also_interested_heading(self):
        body = '<p>Main prose</p><h2>You may also be interested in:</h2><ul><li><a href="/a">Other article</a></li></ul>'
        self.assertEqual(p.remove_related_sections(body), "<p>Main prose</p>")
        body += '<h2>Conclusion</h2><p>Substantive prose.</p>'
        self.assertEqual(p.remove_related_sections(body), body)

    def test_bbc_iplayer_excluded(self):
        for host in ("www.bbc.co.uk", "www.bbc.com"):
            for path in ("/iplayer", "/iplayer/episode/m0035ckw/example"):
                url = f"https://{host}{path}"
                self.assertFalse(p.downloader_for(url).accept_url(url))
                self.source.entries = [deck.Entry(self.source, "v", "Video", link=url)]
                self.assertEqual(p.index_entries(self.source, self.db), 0)


class YouTubeTests(unittest.TestCase):
    def test_video_urls(self):
        for url in ("https://www.youtube.com/watch?v=abcdefghijk",
                    "https://youtu.be/abcdefghijk",
                    "https://www.youtube.com/shorts/abcdefghijk",
                    "https://www.youtube.com/live/abcdefghijk"):
            self.assertEqual(p.youtube_video_id(url), "abcdefghijk")
        for url in ("https://youtube.com.evil.test/watch?v=abcdefghijk",
                    "https://youtube.com/channel/abcdefghijk",
                    "https://youtube.com/watch?v=bad"):
            self.assertIsNone(p.youtube_video_id(url))

    def test_index_and_migrate_without_fetch(self):
        db = mongomock.MongoClient(tz_aware=True).deck
        source = deck.Source("Video", "https://example.com/feed")
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        source.entries = [deck.Entry(source, "1", "Video", summary="Hello<br>World<script>bad()</script>", link=url)]
        with patch.object(p, "fetch", side_effect=AssertionError("No fetch")):
            p.index_entries(source, db)
            row = db.articles.find_one()
            self.assertEqual(row["download"]["status"], "succeeded")
            self.assertIn("https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg", row["cooked"])
            self.assertIn("Hello", row["markdown"])
            self.assertNotIn("bad()", row["cooked"])
            self.assertNotIn("raw_html", row)
            first = row["download"]["completed"]
            self.assertEqual(row["first_downloaded"], first)
            db.articles.update_one({}, {"$set": {"download.completed": p.EPOCH}})
            p.index_entries(source, db)
            self.assertEqual(db.articles.find_one()["download"]["completed"], p.EPOCH)
            db.articles.update_one({}, {"$set": {"raw_html": b"old", "parse.status": "failed"}})

            self.assertEqual(p.reparse(db)["succeeded"], 1)
            row = db.articles.find_one()
            self.assertNotIn("raw_html", row)
            self.assertEqual(row["parse"]["status"], "succeeded")
            self.assertEqual(row["sources"], ["Video"])
            self.assertEqual(row["download"]["completed"], p.EPOCH)
            self.assertEqual(row["first_downloaded"], first)
            db.articles.update_one({}, {"$set": {"download.status": "pending", "download.next_attempt": p.EPOCH}})
            self.assertTrue(p.download_one(db, row, p.SitePolicy(), Mock()))
            self.assertEqual(db.sites.count_documents({}), 0)

    def test_url_only_description_no_locator_warning(self):
        import warnings
        from bs4 import MarkupResemblesLocatorWarning
        with warnings.catch_warnings():
            warnings.simplefilter("error", MarkupResemblesLocatorWarning)
            fields = p.YouTubeDownloader().fields({
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "summary": "https://example.com/video-description"})
            self.assertIn("https://example.com/video-description", fields["cooked"])
            with self.assertRaises(MarkupResemblesLocatorWarning):
                p.BeautifulSoup("https://example.com", "html.parser")


class WrappedImageTests(unittest.TestCase):
    def test_recipe_intro_and_step_photos(self):
        raw = f"""<main><article>
          <div class="mm-recipes-intro"><div class="mm-recipes-intro__content">
            <p>{"A long introduction explaining the frying technique. " * 6}</p>
            <figure class="mntl-sc-block-image"><div class="figure-media">
              <div class="img-placeholder"><img data-src="/dish.jpg"></div></div>
              <figcaption>Photo credit</figcaption></figure>
          </div></div>
          <div class="mm-recipes-steps"><ol><li>Fry chicken.
            <figure class="mntl-sc-block-image"><div><img data-src="/step.jpg"></div>
              <figcaption>Step credit</figcaption></figure></li></ol></div>
          <div class="recipe-ugc-threaded-wrapper">Loading shell</div>
        </article></main>"""
        with patch.object(p, "extract_readability", side_effect=lambda html, url: html):
            result = p.parse_html(raw, base_url="https://example.org/recipe", parser="readability")
        cooked = p.BeautifulSoup(result["cooked"], "html.parser")
        self.assertFalse(cooked.select(".mm-recipes-intro, .img-placeholder, figure"))
        self.assertEqual([img["src"] for img in cooked.select("p > img")],
                         ["https://example.org/dish.jpg", "https://example.org/step.jpg"])
        self.assertIn("Photo credit", result["markdown"])
        self.assertNotIn("Loading shell", result["markdown"])

    def test_wrapped_article_photos_survive_extraction(self):
        text = ("This is an article about preparing a dessert with a few simple "
                "ingredients. The instructions describe each step of the process. "
                "The pictures illustrate the finished dish and the steps involved.")
        raw = f"""<html><body><main><article>
          <div class="entry-content"><p>{text}</p>
          <div class="image-block"><figure class="intrinsic"><div><div>
            <img data-src="/first.jpg" alt="First photo">
          </div></div><figcaption><div></div></figcaption></figure></div>
          <p>{text} Further instructions are provided here.</p>
          <div class="image-block"><figure><div><img src="/second.jpg"></div></figure></div>
          <p>{text} The recipe is now complete.</p></div></article>
          <aside><img src="/unrelated.jpg"></aside></main></body></html>"""
        result = p.parse_html(raw, base_url="https://example.com/recipe")
        for name in ("first", "second"):
            self.assertIn(f"https://example.com/{name}.jpg", result["cooked"])
            self.assertIn(f"https://example.com/{name}.jpg", result["markdown"])
        self.assertNotIn("unrelated.jpg", result["cooked"])
        self.assertLess(result["cooked"].index("first.jpg"), result["cooked"].index("second.jpg"))

    def test_direct_and_linked_ghost_image_cards(self):
        prose = ("The article contains useful illustrations and explains how they relate "
                 "to the subject in enough detail to identify the main article. ") * 3
        raw = f"""<main><article class="gh-article post"><h1>Illustrated story</h1>
          <div class="gh-content gh-canvas is-body"><p>{prose}</p>
          <figure class="kg-card kg-image-card"><a href="/details">
            <img class="kg-image" src="/linked.png" alt="Linked illustration"></a></figure>
          <p>{prose} A second illustration follows.</p>
          <figure class="kg-card kg-image-card">
            <img class="kg-image" src="/direct.png" alt="Direct illustration"></figure>
          <p>{prose} The conclusion follows.</p></div></article>
          <article class="gh-card post"><figure><img src="/unrelated.png"></figure>
          <p>Related story.</p></article></main>"""
        result = p.parse_html(raw, base_url="https://example.com/story")
        for field in ("cooked", "markdown"):
            self.assertIn("https://example.com/linked.png", result[field])
            self.assertIn("https://example.com/direct.png", result[field])
            self.assertNotIn("unrelated.png", result[field])
            self.assertLess(result[field].index("linked.png"), result[field].index("direct.png"))
        self.assertIn("Direct illustration", result["cooked"])

    def test_caption_and_multiple_images_untouched(self):
        soup = p.BeautifulSoup('<article><figure><div><img src="/a.jpg"></div>'
            '<figcaption>Caption</figcaption></figure><figure><div><img src="/b.jpg">'
            '<img src="/c.jpg"></div></figure><figure><img src="/d.jpg"><video></video></figure></article>', "html.parser")
        original = str(soup)
        p.normalize_wrapped_images(soup.article)
        self.assertEqual(str(soup), original)

class GenericLeadFigureTests(unittest.TestCase):
    def test_standalone_lead_image_with_short_body(self):
        raw = '<main><article><img src="https://cdn.example.com/cartoon.png" alt="Cartoon"><header><h1>Weekly cartoon</h1><img src="https://cdn.example.com/avatar.png"></header><p>Short note.</p></article></main>'
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<p>Short note.</p>"):
            result = p.parse_html(raw)
        self.assertIn("cartoon.png", result["cooked"])
        self.assertIn("cartoon.png", result["markdown"])
        self.assertNotIn("avatar.png", result["cooked"])
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=None):
            result = p.parse_html(raw)
        self.assertIn("cartoon.png", result["cooked"])

    def test_standalone_lead_rejects_ambiguous_or_decorative_images(self):
        prose = "Substantial article prose. " * 20
        image = '<img src="https://cdn.example.com/cartoon.png" alt="Cartoon">'
        for contents in (image + image + f"<p>{prose}</p>",
                         image.replace('alt="Cartoon"', 'alt=""') + f"<p>{prose}</p>",
                         f"<p>{prose}</p>" + image):
            with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=f"<p>{prose}</p>"):
                result = p.parse_html(f"<main><article>{contents}</article></main>")
            self.assertNotIn("cartoon.png", result["cooked"])

    def test_captioned_lead_restored_without_duplicates(self):
        prose = "This is a substantial paragraph of article prose about an important event. " * 5
        lead = '<figure><img alt="Cover" src="https://cdn.example.com/cover.jpg?width=700"><figcaption>Photo caption</figcaption></figure>'
        raw = f'<main><article>{lead}<header><img src="https://cdn.example.com/avatar.jpg"><h1>Headline</h1></header><div><p>{prose}</p></div></article></main>'
        extracted = f"<p>{prose}</p>"
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=extracted):
            result = p.parse_html(raw)
        self.assertIn('cover.jpg?width=700', result["cooked"])
        self.assertIn('<figcaption>Photo caption</figcaption>', result["cooked"])
        self.assertIn('cover.jpg?width=700', result["markdown"])
        self.assertNotIn('avatar.jpg', result["cooked"])
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=extracted + '<img src="https://cdn.example.com/cover.jpg?width=400">'):
            result = p.parse_html(raw)
        self.assertEqual(result["cooked"].count("cover.jpg"), 1)

    def test_ambiguous_or_late_figures_not_promoted(self):
        prose = "This is a substantial paragraph of article prose about an important event. " * 5
        lead = '<figure><img src="https://cdn.example.com/cover.jpg"><figcaption>Caption</figcaption></figure>'
        for content in (lead + lead + f'<p>{prose}</p>', f'<p>{prose}</p>' + lead,
                        lead.replace('</figure>', '<img src="https://cdn.example.com/other.jpg"></figure>') + f'<p>{prose}</p>'):
            with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value=f"<p>{prose}</p>"):
                result = p.parse_html(f"<main><article>{content}</article></main>")
            self.assertNotIn("cover.jpg", result["cooked"])


class MetadataLeadImageTests(unittest.TestCase):
    url = "https://example.org/news/story"
    image = "https://images.example.org/photo.jpg?id=123&w=1920&h=1080"
    prose = "Substantive article text with a captioned photograph and relevant reporting. " * 6

    def page(self, *, headline="Article headline", image=None, ref=None, og=None, extra=""):
        import json
        data = {"@context": "https://schema.org", "@type": "NewsArticle",
                "url": ref or self.url, "headline": headline,
                "image": image if image is not None else [
                    {"@type": "ImageObject", "url": self.image.replace("1920", "1200")},
                    {"@type": "ImageObject", "url": self.image.replace("1080", "1200")}]}
        return (f'<html><head><script type="application/ld+json">{json.dumps(data)}</script>'
                f'<meta property="og:image" content="{og or self.image}">'
                f'<meta property="og:image" content="{og or self.image}">{extra}</head>'
                '<body><header><h1>Article headline</h1></header><div class="story">'
                '<div class="lazyload-placeholder"></div><div>Photo caption</div>'
                f'<p>{self.prose}</p></div></body></html>')

    def extract(self, raw, cooked=None):
        with patch.object(p, "extract_readability", return_value=cooked or f"<p>Photo caption</p><p>{self.prose}</p>"):
            return p.parse_html(raw,
                                parser="readability", base_url=self.url)

    def test_metadata_recovers_lazy_photo_from_stored_html(self):
        raw = p.unpack_raw_html({"raw_html": p.pack_raw_html(self.page().encode()),
                                 "raw_html_encoding": p.RAW_ENCODING})
        result = self.extract(raw)
        self.assertIn("photo.jpg?id=123", result["cooked"])
        self.assertIn("photo.jpg?id=123", result["markdown"])
        self.assertIn("Photo caption", result["markdown"])
        self.assertIn(self.prose.strip(), result["markdown"])

    def test_rejects_ambiguous_or_unrelated_metadata(self):
        for raw in (self.page(headline="Other headline"), self.page(ref="https://example.org/elsewhere"),
                    self.page(image=self.image.replace("id=123", "id=999")),
                    self.page(image=[self.image, "https://images.example.org/other.jpg"]),
                    self.page(og="https://images.example.org/other.jpg"),
                    self.page(extra='<meta property="og:image" content="https://images.example.org/other.jpg">'),
                    self.page().replace("application/ld+json", "application/json")):
            with self.subTest(raw=raw[:300]):
                self.assertNotIn("<img", self.extract(raw)["cooked"])

    def test_existing_photo_and_empty_extraction_are_not_replaced(self):
        cooked = f'<p>{self.prose}</p><img src="https://images.example.org/other.jpg">'
        result = self.extract(self.page(), cooked)
        self.assertNotIn("photo.jpg", result["cooked"])
        self.assertEqual(result["cooked"].count("<img"), 1)
        self.assertNotIn("<img", self.extract(self.page(), "<p>Short teaser.</p>")["cooked"])


class CopyEmbedTests(unittest.TestCase):
    def test_audio_widget_normalized_before_readability_scores_links(self):
        prose = "This podcast episode discusses a fascinating topic and its background. " * 6
        raw = f"""<main><article><h1>Episode notes</h1>
        <article aria-label="audio-module"><h4>Episode title</h4>
        <a class="audio-module-listen" href="/episode.mp3">Listen</a>
        <a href="/transcript">Transcript</a>
        <ul class="audio-module-more-tools">
          <li><a href="/episode.mp3">Download</a></li>
          <li><button data-embed-url="/player">Embed</button>
          <div><input readonly value='&lt;iframe src="/player"&gt;'>
          <code>&lt;iframe src="/player"&gt;</code></div></li>
          <li><a href="/transcript">Transcript</a></li>
        </ul></article><div id="storytext"><p>{prose}</p></div></article></main>"""
        result = p.parse_html(raw, parser="readability", base_url="https://example.org/news")
        for field in ("cooked", "markdown"):
            self.assertIn("Episode title", result[field])
            self.assertIn("https://example.org/episode.mp3", result[field])
            self.assertIn("https://example.org/transcript", result[field])
            self.assertNotIn("/player", result[field])
        self.assertIn(prose.strip(), result["cooked"])
        self.assertEqual(result["cooked"].count("https://example.org/episode.mp3"), 1)

    def test_copy_embed_control_removed_but_download_and_article_code_remain(self):
        prose = "This podcast episode discusses the details of an interesting topic. " * 6
        ending = "The episode continues with more information and commentary. " * 6
        raw = f"""<main><article><h1>Episode notes</h1><p>{prose}</p>
        <ul class="audio-module-more-tools">
          <li class="audio-tool-download"><a href="/episodes/example.mp3">Download</a></li>
          <li class="audio-tool-embed"><button data-embed-url="/player/example">Embed</button>
          <div class="audio-embed-overlay"><label>Embed<input readonly value='&lt;iframe src="/player/example"&gt;&lt;/iframe&gt;'></label>
          <b><code><b>&lt;</b>iframe src="/player/example"&gt;</code></b></div></li>
        </ul><p>A legitimate HTML example: <code>&lt;iframe src="/tutorial"&gt;</code>.</p>
        <p>{ending}</p></article></main>"""
        for parser in ("readability", "trafilatura"):
            with self.subTest(parser=parser):
                result = p.parse_html(raw, parser=parser, base_url="https://example.org/news")
                self.assertNotIn("/player/example", result["cooked"])
                self.assertNotIn("/player/example", result["markdown"])
                if parser == "readability":
                    self.assertIn("https://example.org/episodes/example.mp3", result["cooked"])
                self.assertIn("/tutorial", result["cooked"])
                self.assertIn(ending.strip(), result["cooked"])
        # The fallback extractor can independently discard link-only lists;
        # verify our preprocessing has not removed the adjacent link.
        with patch.object(p.trafilatura, "extract", return_value="<p>Valid article.</p>") as extractor:
            p.parse_html(raw, parser="trafilatura", base_url="https://example.org/news")
            prepared = extractor.call_args.args[0]
            self.assertIn("https://example.org/episodes/example.mp3", prepared)
            self.assertNotIn("/player/example", prepared)

class AdSlotTests(unittest.TestCase):
    def test_explicit_ad_slots_removed_without_filtering_article_text(self):
        from bs4 import BeautifulSoup
        prose = "Substantial reporting about a migration toolkit and its technical details. " * 5
        ending = "The article continues with a discussion of compatibility and operational choices. " * 5
        slot = '<div class="column google-ad widthFull"><span class="ad-label">REG AD</span><div class="adunit" id="slot"></div></div>'
        raw = f"""<main><article><h1>Article headline</h1>
            <div class="bodytext"><p>{prose}</p>{slot}
            <p>The term REG AD appears in this legitimate reporting. <a href="/reference">Reference</a>.</p>
            <p>Advertising analysis remains article content.</p>
            {slot}<p>{ending}</p></div></article></main>"""
        for parser in ("readability", "trafilatura"):
            with self.subTest(parser=parser):
                result = p.parse_html(raw, parser=parser, base_url="https://example.org/story")
                self.assertEqual(result["cooked"].count("REG AD"), 1)
                self.assertEqual(result["markdown"].count("REG AD"), 1)
                self.assertNotIn("ad-label", result["cooked"])
                self.assertIn("Advertising analysis remains article content.", result["cooked"])
                self.assertIn("https://example.org/reference", result["cooked"])
                self.assertIn(prose.strip(), result["cooked"])
                self.assertIn(ending.strip(), result["cooked"])
        # Class tokens by themselves or quoted literal labels do not authorize
        # the preprocessing pass to remove content.
        with patch.object(p, "extract_readability", return_value="<p>Valid article.</p>") as extract:
            p.parse_html(raw.replace('<p>Advertising analysis', '<div class="google-ad"><p>Advertising analysis').replace('remains article content.</p>', 'remains article content.</p></div>'),
                         parser="readability", base_url="https://example.org/story")
            prepared = BeautifulSoup(extract.call_args.args[0], "html.parser")
            self.assertIsNotNone(prepared.select_one("div.google-ad"))
            self.assertIsNone(prepared.select_one(".adunit"))

class ChartEmbedTests(unittest.TestCase):
    url = "https://example.org/news"
    chart_url = "https://datawrapper.dwcdn.net/Ab123/7/"
    chart_image = "https://datawrapper.dwcdn.net/Ab123/plain-s.png?v=7"
    before = "The first substantial paragraph of reporting is about the economic trend. " * 5
    after = "The second substantial paragraph discusses the implications of the data. " * 5

    def test_chart_survives_real_readability_and_raw_compaction_in_order(self):
        from bs4 import BeautifulSoup
        from dashboard.server import sanitize
        raw = f"""<main><article><h1>Economic data</h1>
            <p>{self.before}</p><div class="chart-container">
            <iframe src="{self.chart_url}" title="Economic indicators" onload="bad()"></iframe>
            <script>bad()</script></div><p>{self.after}</p></article></main>"""
        stored = p.unpack_raw_html({"raw_html": p.pack_raw_html(raw.encode()),
                                   "raw_html_encoding": p.RAW_ENCODING})
        result = p.parse_html(stored, base_url=self.url, parser="readability")
        for value in (result["cooked"], result["markdown"], sanitize(result["cooked"], self.url)):
            self.assertLess(value.index("The first substantial"), value.index(self.chart_image))
            self.assertLess(value.index(self.chart_image), value.index("The second substantial"))
            self.assertIn(self.chart_url, value)
            self.assertNotIn("<iframe", value)
            self.assertNotIn("bad()", value)
        self.assertEqual(BeautifulSoup(result["cooked"], "html.parser").img["alt"], "Economic indicators")

    def test_other_or_hidden_iframes_are_not_promoted(self):
        from bs4 import BeautifulSoup
        for frame in (
            '<iframe src="https://datawrapper.dwcdn.net.evil.test/Ab123/7/"></iframe>',
            '<iframe src="https://datawrapper.dwcdn.net/Ab123/7/?other=x"></iframe>',
            '<iframe src="https://datawrapper.dwcdn.net/Ab123/"></iframe>',
            '<iframe src="javascript:bad()"></iframe>',
            f'<aside><iframe src="{self.chart_url}"></iframe></aside>',
            f'<div hidden><iframe src="{self.chart_url}"></iframe></div>',
        ):
            with self.subTest(frame=frame):
                soup = BeautifulSoup(frame, "html.parser")
                p.normalize_chart_embeds(soup, self.url)
                self.assertIsNone(soup.img)

    def test_static_chart_does_not_prevent_lead_photo_recovery(self):
        cooked = f'<p>{self.before}</p><img src="{self.chart_image}"><p>{self.after}</p>'
        result = p.restore_metadata_lead(cooked, "https://example.org/hero.jpg")
        self.assertIn("hero.jpg", result)
        self.assertIn(self.chart_image, result)
        self.assertLess(result.index("hero.jpg"), result.index(self.chart_image))


class LeadFigureTests(unittest.TestCase):
    def test_guardian_lead_photo_and_caption(self):
        prose = ("This is a substantial article with instructions and a description. "
                 "The text is long enough to identify the primary article. ") * 4
        raw = f"""<main><article>
          <div data-gu-name="media"><figure><div><picture>
            <source srcset="/large.jpg"><img src="/photo.jpg" alt="Dessert">
          </picture><figcaption>Photograph: Example</figcaption></div>
          <figcaption>Photograph: Example</figcaption></figure></div>
          <div data-gu-name="body"><p>{prose}</p></div>
          </article><aside><img src="/sidebar.jpg"></aside></main>"""
        adapter = p.downloader_for("https://www.theguardian.com/food/example")
        self.assertIsInstance(adapter, p.GuardianDownloader)
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", return_value="<html><body><p>Recipe text</p></body></html>"):
            result = adapter.parse_html(raw, base_url="https://www.theguardian.com/food/example")
        self.assertIn("https://www.theguardian.com/photo.jpg", result["cooked"])
        self.assertIn("https://www.theguardian.com/photo.jpg", result["markdown"])
        self.assertEqual(result["cooked"].count("Photograph: Example"), 1)
        self.assertNotIn("sidebar.jpg", result["cooked"])
        self.assertIn("Recipe text", result["cooked"])

    def test_lead_figure_no_duplicate_or_ambiguous_selection(self):
        soup = p.BeautifulSoup('<article><figure><img src="https://example.com/a.jpg?w=400">'
                              '</figure></article>', "html.parser")
        cooked = '<p>Text</p><img src="https://example.com/a.jpg?w=800">'
        self.assertEqual(p.restore_lead_figure(cooked, soup.article, "figure"), cooked)
        soup.article.append(p.BeautifulSoup('<figure><img src="https://example.com/b.jpg"></figure>', "html.parser"))
        self.assertEqual(p.restore_lead_figure("<p>Text</p>", soup.article, "figure"), "<p>Text</p>")


class XKCDTests(unittest.TestCase):
    def test_static_comic_and_hover_caption(self):
        url = "https://xkcd.com/3336/"
        raw = """<div id="middleContainer">
            <div id="ctitle">Comic title</div>
            <img src="/store.png">
            <div id="comic"><img src="//imgs.xkcd.com/comics/example.png"
                alt="Comic title" title="Hover &amp; &lt;joke&gt;" onload="bad()"></div>
            <div id="footnote">Netscape Navigator boilerplate</div></div>"""
        adapter = p.downloader_for(url)
        self.assertIsInstance(adapter, p.XKCDDownloader)
        with patch.object(p, "parser_for", return_value="trafilatura"), patch.object(p.trafilatura, "extract", side_effect=AssertionError("Not prose")):
            result = adapter.parse_html(raw, base_url=url)
        self.assertEqual(result["parse.status"], "succeeded")
        self.assertIn("https://imgs.xkcd.com/comics/example.png", result["markdown"])
        soup = p.BeautifulSoup(result["cooked"], "html.parser")
        self.assertEqual(len(soup.find_all("img")), 1)
        self.assertEqual(soup.img["src"], "https://imgs.xkcd.com/comics/example.png")
        self.assertEqual(soup.img["alt"], "Comic title")
        self.assertEqual(soup.figcaption.get_text(), "Hover & <joke>")
        self.assertNotIn("onload", soup.img.attrs)
        self.assertIn("Hover", result["markdown"])
        for field in ("cooked", "markdown"):
            self.assertNotIn("Netscape", result[field])
            self.assertNotIn("store.png", result[field])

    def test_image_only_and_dispatch(self):
        url = "https://www.xkcd.com/123"
        result = p.downloader_for(url).parse_html(
            '<div id="comic"><img src="/comic.png" alt="Example"></div>', base_url=url)
        self.assertIn("https://www.xkcd.com/comic.png", result["markdown"])
        self.assertNotIn("figcaption", result["cooked"])
        for url in ("https://xkcd.com/about/", "https://xkcd.com.evil.test/123/"):
            self.assertIs(type(p.downloader_for(url)), p.Downloader)

    def test_missing_ambiguous_or_invalid_comic(self):
        adapter = p.downloader_for("https://xkcd.com/1/")
        for html in (
            '<div id="footnote">Footer</div>',
            '<div id="comic"><canvas></canvas></div>',
            '<div id="comic"><img src="/a"><img src="/b"></div>',
            '<div id="comic"><img src="/a"></div><div id="comic"></div>',
            '<div id="comic"><img src="javascript:bad()"></div>',
        ):
            with self.subTest(html=html), self.assertRaises(ValueError):
                adapter.parse_html(html, base_url="https://xkcd.com/1/")


class SharedHeaderLeadTests(unittest.TestCase):
    def test_recover_nested_recipe_lead_without_publisher_specific_adapter(self):
        prose = "This paragraph describes the recipe and its preparation. " * 8
        url = "https://www.epicurious.com/recipes/food/views/example"
        raw = f"""<main><article data-testid="RecipePageArticle">
          <header><h1>Example recipe</h1><div><div data-testid="ContentHeaderLeadAsset">
            <span><picture><source srcset="/wide.jpg 1280w">
            <img data-src="/recipe.jpg" alt="Finished dish"></picture></span>
          </div></div></header><div><p>{prose}</p></div></article>
          <div data-testid="ContentHeaderLeadAsset"><img src="/recommendation.jpg"></div>
          </main>"""
        for host in (url, "https://example.com/story/test"):
            with self.subTest(host=host):
                result = p.downloader_for(host).parse_html(raw, base_url=host)
                for field in ("cooked", "markdown"):
                    output = result[field]
                    if field == "cooked":
                        images = p.BeautifulSoup(output, "html.parser").select("img[src$='/recipe.jpg']")
                        self.assertEqual(len(images), 1)
                    else:
                        self.assertEqual(output.count("/recipe.jpg"), 1)
                    self.assertIn("Finished dish", output)
                    self.assertNotIn("recommendation.jpg", output)
                    self.assertLess(output.index("/recipe.jpg"), output.index("This paragraph"))

    def test_ambiguous_or_mixed_header_assets_not_recovered(self):
        for header in (
            '<div data-testid="ContentHeaderLeadAsset"><img src="https://example.com/a.jpg"></div>'
            '<div data-testid="ContentHeaderLeadAsset"><img src="https://example.com/b.jpg"></div>',
            '<div data-testid="ContentHeaderLeadAsset"><img src="https://example.com/a.jpg">'
            '<img src="https://example.com/b.jpg"></div>',
            '<div data-testid="ContentHeaderLeadAsset"><img src="https://example.com/a.jpg">'
            '<video></video></div>',
        ):
            with self.subTest(header=header):
                soup = p.BeautifulSoup(f"<article><header>{header}</header>"
                                       "<p>Article prose.</p></article>", "html.parser")
                self.assertIsNone(p.generic_lead_figure(soup.article))


class WiredTests(unittest.TestCase):
    def test_rss_commercial_metadata_filtered_before_queueing(self):
        from xml.sax.saxutils import escape
        db = mongomock.MongoClient().deck
        source = deck.SourceRSS("Mixed", "https://example.org/feed")
        cases = [
            ("https://www.wired.com/story/guide/", "<category>Gear / Buying Guides</category>", False),
            ("https://wired.com/story/deal/", "<category> gear / DEALS </category>", False),
            ("https://www.wired.com/review/widget/", "<category>Gear / Reviews</category>", False),
            ("https://www.wired.com/story/pick/", "<dc:subject>Product Review</dc:subject>", False),
            ("https://wired.com/story/widgets/", "<media:keywords>gadgets, SHOPPING , home</media:keywords>", False),
            ("https://wired.com/story/gifts/", "<media:keywords>Gift Guides, gadgets</media:keywords>", False),
            ("https://wired.com/story/ai/", "<category>Gear</category><category>Gear / Gear News and Events</category><media:keywords>AI, apps</media:keywords>", True),
            ("https://www.wired.com/story/scam-alert/", "<category>Gear / How To and Advice</category>", True),
            ("https://www.wired.com/story/market/", "<category>Business</category><media:keywords>online shopping policy, business</media:keywords>", True),
            ("https://www.wired.com/story/uncategorized/", "", True),
            ("https://example.org/story/review/", "<category>Gear / Reviews</category><media:keywords>Shopping</media:keywords>", True),
            ("https://www.wired.com.evil.test/story/review/", "<dc:subject>Product Review</dc:subject>", True),
        ]
        xml = '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>Mixed</title>'
        for url, metadata, _ in cases:
            xml += f'<item><title>Article</title><link>{escape(url)}</link>{metadata}</item>'
        rss = deck.feedparser.parse(xml + '</channel></rss>')
        expected = {url for url, _, keep in cases if keep}
        # A formerly accepted article must not be deleted or reset.
        existing = {"url": cases[0][0], "download": {"status": "succeeded"},
                    "cooked": "Original article", "sources": [123], "read_seq": {"123": 4}}
        identifier = db.articles.insert_one(existing).inserted_id
        output = io.StringIO()
        with patch.object(deck, "fetch_rss", return_value=rss), redirect_stdout(output):
            self.assertEqual(source.update(db=db, dry_run=True), len(expected))
            self.assertEqual(db.articles.count_documents({}), 1)
            self.assertEqual(source.update(db=db), len(expected))
        self.assertIn("FILTER Mixed https://wired.com/story/widgets/", output.getvalue())
        self.assertEqual({r["url"] for r in db.articles.find({"_id": {"$ne": identifier}})}, expected)
        self.assertEqual(db.articles.find_one({"_id": identifier}), existing)
        saved = db.articles.find_one({"url": "https://wired.com/story/ai/"})
        self.assertIn("Gear / Gear News and Events", saved["source_metadata"]["rss_tags"])
        self.assertEqual(saved["source_metadata"]["rss_keywords"], ["AI", "apps"])

    def test_policy_is_configurable_for_another_exact_hostname(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "sites.json"
            config.write_text('{"rss_filters":{"example":{"hostnames":["example.org"],"exclude_tags":["Sponsored"]}}}')
            policy = p.RSSPolicy(config)
            self.assertIsNotNone(policy.exclusion("https://example.org/story", {"rss_tags": [" sponsored "]}))
            self.assertIsNone(policy.exclusion("https://example.org.evil.test/story", {"rss_tags": ["Sponsored"]}))
            self.assertIsNone(policy.exclusion("https://example.org/story", {"rss_tags": ["Unsponsored"]}))

    def test_coupon_and_discount_stories_excluded_at_indexing(self):
        db = mongomock.MongoClient().deck
        source = deck.Source("Mixed", "https://example.com")
        excluded = [f"https://www.wired.com/story/example-{suffix}/?ref=feed"
                    for suffix in ("coupon", "coupons", "promo-code", "promo-codes",
                                   "coupon-code", "coupon-codes", "discount-code", "discount-codes")]
        excluded.append("https://wired.com/story/example-COUPON")
        retained = ["https://www.wired.com/story/promo-code-fraud/",
                    "https://www.wired.com/story/finding-coupons-online/",
                    "https://www.wired.com/story/example-coupon-review/",
                    "https://example.com/story/example-coupon/",
                    "https://wired.com.evil.test/story/example-promo-code/"]
        source.entries = [deck.Entry(source, str(i), "Title", link=url)
                          for i, url in enumerate(excluded + retained)]
        self.assertEqual(p.index_entries(source, db), len(retained))
        self.assertEqual({row["url"] for row in db.articles.find()}, set(retained))

    def test_responsive_header_and_inline_photos(self):
        prose = ("This is a substantial article about electric vehicles and their designs, "
                 "with information on manufacturers, engineering and industry developments. ") * 4
        raw = f"""<main><article>
          <header><div data-testid="ContentHeaderLeadAsset"><picture>
            <source srcset="/large.jpg"><img src="/hero.jpg" alt="Lead">
          </picture></div></header>
          <div class="article__body"><p>First paragraph. {prose}</p>
            <figure class="asset-embed"><div><span><picture>
              <img src="/first.jpg" alt="First photo">
            </picture></span></div><div data-testid="caption-wrapper">
              <span><p>First caption.</p></span><span>Courtesy of Example</span>
            </div></figure>
            <p>Second paragraph. {prose}</p>
            <figure class="asset-embed"><div><picture><img data-src="/second.jpg"></picture></div></figure>
            <p>Third paragraph. {prose}</p>
          </div></article><aside><img src="/unrelated.jpg"></aside></main>"""
        url = "https://www.wired.com/story/example/"
        adapter = p.downloader_for(url)
        self.assertIsInstance(adapter, p.WiredDownloader)
        result = adapter.parse_html(raw, base_url=url)
        for field in ("cooked", "markdown"):
            output = result[field]
            for photo in ("hero", "first", "second"):
                self.assertIn(f"https://www.wired.com/{photo}.jpg", output)
                self.assertEqual(output.count(f"/{photo}.jpg"), 1)
            self.assertNotIn("unrelated.jpg", output)
            self.assertIn("First caption. Courtesy of Example", output)
            self.assertLess(output.index("hero.jpg"), output.index("First paragraph"))
            self.assertLess(output.index("First paragraph"), output.index("first.jpg"))
            self.assertLess(output.index("first.jpg"), output.index("Second paragraph"))
            self.assertLess(output.index("Second paragraph"), output.index("second.jpg"))
        self.assertIs(type(p.downloader_for("https://wired.com.evil.test/story/x")), p.Downloader)

    def test_inline_figure_normalization_leaves_mixed_figures(self):
        soup = p.BeautifulSoup('<article><figure class="asset-embed"><img src="/a">'
            '<img src="/b"></figure><figure class="asset-embed"><img src="/a">'
            '<video></video></figure><figure class="asset-embed"><img src="/a">'
            '<p>Unidentified prose</p></figure></article>', "html.parser")
        original = str(soup)
        p.normalize_inline_figures(soup.article, "figure.asset-embed")
        self.assertEqual(str(soup), original)


class ArsTechnicaTests(unittest.TestCase):
    def test_split_article_sections_and_lightbox_photos(self):
        from dashboard.server import sanitize
        first = "The first part describes the observations and explains why the measurements are important. " * 4
        second = "The middle part presents the research results and outlines the evidence for the new hypothesis. " * 4
        last = "The final part discusses limitations, future experiments, and the researchers' conclusions. " * 4
        raw = f"""<main><article><header><h1>Research story</h1>
          <div class="ars-lightbox"><div class="ars-lightbox-item">
            <a href="/large.jpg"><img class="hidden" src="/small.jpg">
              <img class="intro-image" src="/hero.jpg" alt="Main illustration"></a>
            <div class="pswp-caption-content"><div class="caption-content">Lead credit</div></div>
          </div></div><div class="caption-content">Lead credit</div></header>
          <div class="layout"><div class="post-content"><p>{first}</p>
            <figure class="ars-wp-img-shortcode"><div class="ars-lightbox">
              <a href="/full.png"><img src="/diagram.png" alt="Diagram"></a>
              <div class="pswp-caption-content">Inline caption Credit: Example</div>
            </div><figcaption>Inline caption Credit: Example</figcaption></figure>
            <div class="ars-interlude-container"></div></div></div>
          <div class="layout"><div class="post-content"><p>{second}</p></div></div>
          <div class="layout"><div class="post-content"><p>{last}</p></div>
            <div class="author-mini-bio"><img src="/avatar.png">Author biography</div></div>
          </article><aside><img src="/recommended.png"></aside></main>"""
        url = "https://arstechnica.com/science/example/"
        self.assertIsInstance(p.downloader_for(url), p.ArsTechnicaDownloader)
        self.assertIsInstance(p.downloader_for("https://www.arstechnica.com/story"), p.ArsTechnicaDownloader)
        self.assertIs(type(p.downloader_for("https://arstechnica.com.example.org/story")), p.Downloader)
        for parser in ("readability", "trafilatura"):
            with self.subTest(parser=parser):
                result = p.parse_html(raw, base_url=url, ars_figures=True, parser=parser)
                for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
                    for name in ("hero.jpg", "diagram.png", "Lead credit", "Inline caption Credit: Example"):
                        self.assertEqual(output.count(name), 1)
                    for name in ("small.jpg", "avatar.png", "recommended.png", "Author biography"):
                        self.assertNotIn(name, output)
                    self.assertLess(output.index("hero.jpg"), output.index("The first part"))
                    self.assertLess(output.index("The first part"), output.index("diagram.png"))
                    self.assertLess(output.index("diagram.png"), output.index("The middle part"))
                    self.assertLess(output.index("The middle part"), output.index("The final part"))

    def test_multi_photo_lightbox_galleries(self):
        from dashboard.server import sanitize
        def card(name, caption):
            return (f'<div class="ars-lightbox-item"><a href="/{name}-full.jpg">'
                    f'<img class="ars-gallery-image" src="/{name}.jpg" alt="{name}" aria-labelledby="caption-{name}"></a>'
                    f'<div class="pswp-caption-content" id="caption-{name}">{caption}'
                    '<div class="ars-gallery-caption-credit">Photo credit</div></div></div>'
                    f'<div class="ars-gallery-caption-content"><span>{caption}</span><span>Photo credit</span></div>')
        first = "The opening paragraph explains the context and why this vehicle is significant. " * 5
        last = "The closing paragraph discusses the design, features and performance in detail. " * 5
        raw = ('<main><article><header><div><img class="intro-image" src="/hero.jpg"></div></header>'
               '<div><div class="post-content"><p>' + first + '</p><div class="ars-lightbox align-fullwidth">'
               + card("rear", "Rear view") + card("side", "Side view") + '</div></div></div>'
               '<div><div class="post-content"><p>' + last + '</p><div class="ars-lightbox align-fullwidth">'
               + card("interior", "Interior view") + '</div></div></div></article>'
               '<aside><img src="/other.jpg"></aside></main>')
        url = "https://arstechnica.com/cars/example/"
        result = p.downloader_for(url).parse_html(raw, base_url=url)
        for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
            for name in ("hero.jpg", "rear.jpg", "side.jpg", "interior.jpg", "Rear view", "Side view", "Interior view"):
                self.assertEqual(output.count(name), 1)
            self.assertEqual(output.count("Photo credit"), 3)
            self.assertNotIn("other.jpg", output)
            self.assertLess(output.index("The opening paragraph"), output.index("rear.jpg"))
            self.assertLess(output.index("rear.jpg"), output.index("side.jpg"))
            self.assertLess(output.index("side.jpg"), output.index("The closing paragraph"))
            self.assertLess(output.index("The closing paragraph"), output.index("interior.jpg"))

    def test_ars_gallery_with_unrecognized_content_is_not_flattened(self):
        soup = p.BeautifulSoup(
            '<article><div class="post-content"><div class="ars-lightbox">'
            '<div class="ars-lightbox-item"><a href="/full.jpg">'
            '<img class="ars-gallery-image" src="https://example.org/photo.jpg" aria-labelledby="caption-a"></a>'
            '<div class="pswp-caption-content" id="caption-a">Caption</div></div>'
            '<p>Unidentified prose</p></div></div></article>', "html.parser")
        original = str(soup)
        p.normalize_ars_galleries(soup.article)
        self.assertEqual(str(soup), original)

    def test_non_zoomable_header_photo(self):
        raw = ('<main><article><header><div><img class="intro-image" src="/hero.png"></div>'
               '<div class="caption-content">Credit: Example</div></header>'
               '<div class="post-content"><p>' + "A substantial article about technology. " * 8 +
               '</p></div></article></main>')
        url = "https://arstechnica.com/gadgets/example/"
        result = p.downloader_for(url).parse_html(raw, base_url=url)
        self.assertEqual(result["markdown"].count("/hero.png"), 1)
        self.assertEqual(result["markdown"].count("Credit: Example"), 1)

    def test_decline_ambiguous_header_and_keep_unmarked_sections(self):
        for extra in ('<img src="/other.jpg">', '<video></video>',
                      '<img class="intro-image" src="/other.jpg">'):
            soup = p.BeautifulSoup('<article><header><div class="ars-lightbox"><a href="/large.jpg">'
                '<img class="intro-image" src="https://example.com/hero.jpg">' + extra +
                '</a></div></header><p>Unmarked article body.</p></article>', "html.parser")
            original = str(soup.article)
            self.assertIsNone(p.normalize_ars_figures(soup.article))
            self.assertEqual(str(soup.article), original)
            self.assertIs(p.join_article_sections(soup.article, "div.post-content"), soup.article)

    def test_join_marked_sections_does_not_duplicate_nested_markers(self):
        soup = p.BeautifulSoup('<article><div class="post-content"><p>First</p>'
            '<div class="post-content"><p>Nested</p></div></div>'
            '<div class="post-content"><p>Last</p></div><p>Outside</p></article>', "html.parser")
        original = str(soup.article)
        joined = p.join_article_sections(soup.article, "div.post-content")
        self.assertEqual(joined.get_text(" ", strip=True), "First Nested Last")
        self.assertEqual(str(soup.article), original)


class StructuredTableDocumentTests(unittest.TestCase):
    def test_disclosure_tables_preserve_every_cell_and_link_in_order(self):
        from dashboard.server import sanitize
        from bs4 import BeautifulSoup
        groups = []
        expected_links = []
        for group, count in (("Alpha", 3), ("Beta", 80), ("Gamma", 2)):
            rows = []
            for i in range(count):
                address = f"/{group}/{i}/"
                rows.append(f'<tr><td><a href="{address}" onclick="bad()">{group}-{i}</a></td>'
                            f'<td>Package {i}</td><td>2026-12-14</td></tr>')
                expected_links.append("https://lwn.net" + address)
            groups.append(f'<details><summary><span>Alerts for {group} ({count})</span></summary>'
                          '<table><tr><th>ID</th><th>Package</th><th>Date</th></tr>'
                          + ''.join(rows) + '</table></details>')
        raw = ('<html><body><a href="/outside">Outside</a><main>' + ''.join(groups) +
               '<hr><form><a href="/comments">Comments</a></form></main></body></html>')
        url = "https://lwn.net/Articles/example/"
        packed = p.unpack_raw_html({"raw_html": p.pack_raw_html(raw), "raw_html_encoding": p.RAW_ENCODING})
        for engine in ("readability", "trafilatura"):
            with self.subTest(engine=engine):
                result = p.parse_html(packed, base_url=url, parser=engine)
                for html in (result["cooked"], sanitize(result["cooked"], url)):
                    soup = BeautifulSoup(html, "html.parser")
                    self.assertEqual([a["href"] for a in soup.select("a[href]")], expected_links)
                    self.assertEqual(len(soup.select("table")), 3)
                    self.assertEqual(len(soup.select("tr")), 88)
                    self.assertEqual([h.text for h in soup.select("h2")],
                                     ["Alerts for Alpha (3)", "Alerts for Beta (80)", "Alerts for Gamma (2)"])
                    self.assertNotIn("onclick", html)
                self.assertEqual(result["markdown"].count("]("), 85)
                self.assertNotIn("Outside", result["markdown"])
                self.assertNotIn("Comments", result["markdown"])

    def test_ambiguous_mixed_or_unsupported_documents_use_normal_extraction(self):
        from bs4 import BeautifulSoup
        group = '<details><summary>Group</summary><table><tr><th>ID</th></tr><tr><td>Data</td></tr></table></details>'
        cases = [f'<main><p>Article prose</p>{group}</main>',
                 f'<main>{group}</main><main>{group}</main>',
                 f'<main>{group}<p>More prose</p></main>',
                 '<main>' + group.replace('<td>', '<td colspan="2">') + '</main>',
                 '<main>' + group.replace('Group', '<a href="/name">Group</a>') + '</main>',
                 '<main>' + group.replace('Data', '<img src="/chart.png">') + '</main>']
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertIsNone(p.structured_table_document(BeautifulSoup(raw, "html.parser"), "https://example.org"))

    def test_table_path_never_emits_unsafe_urls_or_attributes(self):
        raw = ('<main><details><summary>Links</summary><table><tr><th>Link</th></tr>'
               '<tr><td><a href="javascript:alert(1)" onclick="bad()">Unsafe</a></td></tr>'
               '<tr><td><a href="/safe">Safe</a></td></tr></table></details></main>')
        r = p.parse_html(raw, base_url="https://example.org/")
        for field in ("cooked", "markdown"):
            self.assertNotIn("javascript:", r[field])
            self.assertNotIn("onclick", r[field])
            self.assertIn("Unsafe", r[field])
            self.assertIn("https://example.org/safe", r[field])


class HeadingRecoveryTests(unittest.TestCase):
    def test_nested_semantic_headings_survive_in_order(self):
        intro = "An architectural survey explains the history of converted buildings. " * 5
        first = "The old station now serves as a family home with a redesigned interior. " * 5
        second = "The former factory has tall windows and many spacious rooms. " * 5
        raw = f"""<main><article><p>{intro}</p>
          <div data-component="subheadline-block"><div><h2><span><b>Fire station, Sweden</b></span></h2></div></div>
          <p>{first}</p><div><h3><span><b>Factory, Italy</b></span></h3></div><p>{second}</p>
          </article><aside><h2>Unrelated material</h2></aside></main>"""
        result = p.parse_html(raw, base_url="https://example.com/article")
        cooked = p.BeautifulSoup(result["cooked"], "html.parser")
        self.assertEqual([(h.name, h.get_text()) for h in cooked.select("h2,h3")],
                         [("h2", "Fire station, Sweden"), ("h3", "Factory, Italy")])
        self.assertRegex(result["markdown"], r"## (?:\*\*)?Fire station, Sweden")
        self.assertRegex(result["markdown"], r"### (?:\*\*)?Factory, Italy")
        self.assertLess(result["markdown"].index("Fire station, Sweden"), result["markdown"].index("The old station"))
        self.assertLess(result["markdown"].index("Factory, Italy"), result["markdown"].index("The former factory"))
        self.assertNotIn("Unrelated material", result["markdown"])

    def test_only_unique_adjacent_prose_anchors_and_no_duplicates(self):
        prose = "A substantial paragraph that provides a unique anchor for the heading."
        duplicate = "A repeated paragraph that cannot uniquely identify the correct position."
        missing = "A paragraph the extractor has removed entirely, so it cannot be an anchor."
        source = p.BeautifulSoup(f"""<article><h2>Existing title</h2><p>{prose}</p>
          <h2>Ambiguous title</h2><p>{duplicate}</p><p>{duplicate}</p>
          <h2>Missing content</h2><p>{missing}</p>
          <h2>Related articles</h2><p>Distinct prose around a recommendation block that should not be recovered.</p>
          <h2>Media title</h2><figure><img src="/test.jpg"></figure><p>Unique prose following a media item, not immediately after the heading.</p>
          </article>""", "html.parser")
        cooked = f"<html><body><h2>Existing title</h2><p>{prose}</p><p>{duplicate}</p><p>Distinct prose around a recommendation block that should not be recovered.</p><p>Unique prose following a media item, not immediately after the heading.</p></body></html>"
        self.assertEqual(p.restore_missing_headings(cooked, source.article), cooked)


class BBCFigureTests(unittest.TestCase):
    def test_bbc_placeholder_cards_and_repeated_captions(self):
        from dashboard.server import sanitize
        def figure(name, card="image", placeholder=True):
            fallback = ('<img aria-label="image unavailable" class="hide-when-no-script" '
                        'src="/grey-placeholder.png">') if placeholder else ""
            return (f'<div data-component="image-block"><figure><div><div data-testid="{card}">'
                    f'{fallback}<img src="/{name}.jpg" alt="{name}" loading="lazy">'
                    '<span class="Image-styles__CreditStyled-sc-123">Example Agency</span>'
                    '</div></div><div><figcaption>(Credit: Example Agency)</figcaption></div>'
                    '</figure></div>')
        prose = "A long article explains the history and the context of this subject in detail. "
        sections = [f'<p>Section {i}. {prose * 4}</p>{figure("photo" + str(i), placeholder=i % 2 == 0)}'
                    for i in range(1, 6)]
        raw = ('<main><article>' + figure("hero", "hero-image") + ''.join(sections)
               + '<p>Final section. ' + prose * 4 + '</p></article>'
               + '<aside>' + figure("related") + '</aside></main>')
        url = "https://www.bbc.com/culture/article/example"
        result = p.downloader_for(url).parse_html(p.unpack_raw_html({
            "raw_html": p.pack_raw_html(raw), "raw_html_encoding": p.RAW_ENCODING}), base_url=url)
        for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
            self.assertNotIn("grey-placeholder", output)
            self.assertNotIn("related.jpg", output)
            self.assertEqual(output.count("(Credit: Example Agency)"), 6)
            self.assertEqual(output.count("https://www.bbc.com/hero.jpg"), 1)
            self.assertLess(output.index("hero.jpg"), output.index("Section 1"))
            for i in range(1, 6):
                self.assertEqual(output.count(f"https://www.bbc.com/photo{i}.jpg"), 1)
                self.assertLess(output.index(f"Section {i}"), output.index(f"photo{i}.jpg"))
        self.assertEqual(result["markdown"].count("!["), 6)

    def test_bbc_news_photo_blocks_with_trailing_gallery(self):
        from dashboard.server import sanitize

        def block(kind, content):
            return f'<div data-block="{kind}"><div class="spacer">{content}</div></div>'

        def photo(name, caption=True):
            label = ('<span class="ssrcss-example-StyledFigureCopyright">'
                     '<span class="visually-hidden">Image source,</span>Agency</span>'
                     f'<figcaption><span class="visually-hidden">Image caption,</span>{name} caption</figcaption>'
                     if caption else "")
            return block("image", '<div data-testid="image"><figure><div><span>'
                         f'<picture><source srcset="/{name}.webp"><img src="/{name}.jpg" alt="{name}">'
                         f'</picture></span></div>{label}</figure></div>')

        prose = ("The reporter describes the festival and the people who visited the event, "
                 "explaining its history and why it matters to the community.")
        paragraphs = ''.join(f'<p>Paragraph {i}. {prose}</p>' for i in range(4))
        related = (block("subheadline", "<h2>More about the festival from the BBC:</h2>") +
                   block("links", '<a href="/other">Other story</a>') +
                   photo("banner", False) +
                   block("text", '<div data-testid="rich-text"><p><i>Follow <a href="/social">us</a></i></p></div>'))
        raw = ('<main><article><div>' + block("headline", "<h1>Festival</h1>") + photo("hero") +
               block("text", '<div data-testid="rich-text"><div>' + paragraphs + '</div></div>') +
               photo("gallery-one") + photo("gallery-two") + related +
               '</div></article><aside>' + photo("outside") + '</aside></main>')
        url = "https://www.bbc.co.uk/news/articles/example"
        for parser in ("readability", "trafilatura"):
            with self.subTest(parser=parser):
                result = p.parse_html(raw, bbc_figures=True, base_url=url, parser=parser)
                for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
                    for name in ("hero", "gallery-one", "gallery-two"):
                        self.assertEqual(output.count(f"/{name}.jpg"), 1)
                        self.assertIn(name + " caption Agency", output)
                    self.assertLess(output.index("hero.jpg"), output.index("Paragraph 0"))
                    self.assertLess(output.index("Paragraph 3"), output.index("gallery-one.jpg"))
                    self.assertLess(output.index("gallery-one.jpg"), output.index("gallery-two.jpg"))
                    self.assertNotIn("banner.jpg", output)
                    self.assertNotIn("outside.jpg", output)
                    self.assertNotIn("Other story", output)
                self.assertEqual(result["markdown"].count("!["), 3)

    def test_bbc_news_related_section_does_not_remove_subsequent_prose(self):
        soup = p.BeautifulSoup(
            '<article><div><div data-block="subheadline"><h2>You may also be interested in:</h2></div>'
            '<div data-block="links"><a href="/other">Other story</a></div>'
            '<div data-block="text"><p>Subsequent substantive prose.</p></div></div></article>',
            "html.parser")
        p.normalize_bbc_news_blocks(soup.article, {})
        self.assertIn("Subsequent substantive prose.", soup.get_text())
        self.assertIn("Other story", soup.get_text())

    def test_bbc_normalization_rejects_ambiguous_or_mixed_figures(self):
        for extra in ('<img src="https://example.org/another.jpg">',
                      '<video></video>', '<p>Unidentified prose</p>',
                      '<a href="/related">Related link</a>'):
            soup = p.BeautifulSoup(
                '<article><figure><div data-testid="image"><img src="https://example.org/photo.jpg">'
                + extra + '</div><figcaption>Caption</figcaption></figure></article>', "html.parser")
            original = str(soup)
            self.assertEqual(p.normalize_bbc_figures(soup.article), {})
            self.assertEqual(str(soup), original)

class SubstackFigureTests(unittest.TestCase):
    def test_captioned_photos_and_gallery_without_main(self):
        from dashboard.server import sanitize
        prose = ("The author recounts a journey through country villages, describing "
                 "the landscape and the food along the way. ") * 4
        raw = f'''<html><body><article class="typography newsletter-post post">
          <header><img src="https://substackcdn.com/avatar.jpg"></header>
          <div class="body markup"><p>First section. {prose}</p>
          <div class="captioned-image-container"><figure>
          <a class="image-link image2" href="https://substackcdn.com/full.jpg">
            <div class="image2-inset"><picture>
              <source srcset="https://substackcdn.com/large.webp" type="image/webp">
              <img src="https://substackcdn.com/single.jpg" alt="Photo"></picture>
              <div><button>Expand</button></div></div></a>
            <figcaption class="image-caption">Country road</figcaption></figure></div>
          <p>Second section. {prose}</p>
          <figure data-component-name="ImageGallery"><div><div>
            <picture><img src="https://substackcdn.com/first.jpg"></picture>
            <picture><img src="https://substackcdn.com/second.jpg"></picture>
          </div></div><figcaption>Village views</figcaption></figure>
          <p>Final section. {prose}</p></div></article></body></html>'''
        url = "https://example.substack.com/p/example"
        result = p.parse_html(raw, base_url=url)
        for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
            self.assertNotIn("avatar.jpg", output)
            self.assertNotIn("Expand", output)
            for photo in ("single.jpg", "first.jpg", "second.jpg"):
                self.assertEqual(output.count(photo), 1)
            self.assertLess(output.index("First section"), output.index("single.jpg"))
            self.assertLess(output.index("single.jpg"), output.index("Country road"))
            self.assertLess(output.index("Country road"), output.index("Second section"))
            self.assertLess(output.index("first.jpg"), output.index("second.jpg"))
            self.assertLess(output.index("second.jpg"), output.index("Village views"))
            self.assertLess(output.index("Village views"), output.index("Final section"))

    def test_substack_does_not_flatten_mixed_content(self):
        soup = p.BeautifulSoup('<article class="newsletter-post"><div class="body markup">'
            '<figure data-component-name="ImageGallery"><img src="https://example.org/a.jpg">'
            '<p>Unidentified prose</p></figure></div></article>', "html.parser")
        original = str(soup)
        self.assertEqual(p.normalize_substack_figures(soup), {})
        self.assertEqual(str(soup), original)

class NationalGeographicPhotoTests(unittest.TestCase):
    def test_photo_of_day_uses_current_slide_not_neighbors(self):
        from dashboard.server import sanitize
        url = "https://www.nationalgeographic.com/photo-of-the-day/photo/example"
        raw = """<html><head><meta property="og:image" content="https://i.natgeofe.com/current.jpg"></head>
        <body><div class="MediaSpotlightGallery">
          <div class="Gallery">
            <img class="Gallery__Image" src="data:image/gif;base64,placeholder">
            <img class="Gallery__Image" src="https://i.natgeofe.com/neighbor.jpg">
            <img class="Gallery__Image" src="https://i.natgeofe.com/current.jpg" alt="Current photo">
          </div>
          <div class="Caption"><p class="Caption__Title">December 12 | Photo title</p>
          <div class="Caption__Text"><span><p>A brief caption with a <a href="/example">link</a>.</p></span>
          <button>Read more</button></div>
          <span class="Caption__Credit">Photograph by Example</span></div></div>
          <footer><img src="/logo.png"></footer></body></html>"""
        adapter = p.downloader_for(url)
        self.assertIsInstance(adapter, p.NationalGeographicPhotoDownloader)
        result = adapter.parse_html(p.unpack_raw_html({
            "raw_html": p.pack_raw_html(raw), "raw_html_encoding": p.RAW_ENCODING}), base_url=url)
        for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
            self.assertEqual(output.count("https://i.natgeofe.com/current.jpg"), 1)
            self.assertIn("Current photo", output)
            self.assertIn("Photo title", output)
            self.assertIn("Photograph by Example", output)
            self.assertIn("A brief caption", output)
            self.assertIn("https://www.nationalgeographic.com/example", output)
            for unrelated in ("neighbor.jpg", "logo.png", "placeholder", "Read more"):
                self.assertNotIn(unrelated, output)

    def test_scoped_dispatch_and_ambiguous_photo_fallback(self):
        for url in ("https://www.nationalgeographic.com/travel/article/example",
                    "https://nationalgeographic.com.evil.test/photo-of-the-day/photo/example"):
            self.assertIs(type(p.downloader_for(url)), p.Downloader)
        url = "https://www.nationalgeographic.com/photo-of-the-day/photo/example"
        raw = """<meta property="og:image" content="https://example.com/current.jpg">
        <div class="MediaSpotlightGallery"><img class="Gallery__Image" src="https://example.com/unrelated.jpg"></div>"""
        with patch.object(p, "parse_html", return_value={"cooked": "fallback"}) as generic:
            result = p.downloader_for(url).parse_html(raw, base_url=url)
        self.assertEqual(result, {"cooked": "fallback"})
        generic.assert_called_once_with(raw, base_url=url)

class SmithsonianFigureTests(unittest.TestCase):
    def test_longform_figures_outside_main_and_duplicate_hero(self):
        from dashboard.server import sanitize
        prose = ("This gallery introduces the wildlife and the photographers who "
                 "captured it. The photographs illustrate different habitats. ") * 4
        raw = f"""<html><body>
        <main class="main-hero"><img src="/hero-mobile.jpg"><img src="/hero-desktop.jpg"></main>
        <article class="main-content longform-article"><div class="articleWrap">
          <figure class="article-image lead-article-image"><img src="/hero.jpg" alt="Hero photo">
            <figcaption>Lead caption<br><span class="credit">Photographer A</span></figcaption></figure>
          <p>Intro. {prose}</p>
          <figure class="article-image center"><img data-src="/second.jpg" alt="Second photo">
            <figcaption>Second caption <span class="credit">Photographer B</span></figcaption></figure>
          <p>Further details. {prose}</p>
          <figure class="article-image center"><img src="/third.jpg" alt="Third photo">
            <figcaption>Third caption <span class="credit">Photographer B</span></figcaption></figure>
        </div><aside><img src="/unrelated.jpg"></aside></article></body></html>"""
        url = "https://www.smithsonianmag.com/science-nature/example/"
        adapter = p.downloader_for(url)
        self.assertIsInstance(adapter, p.SmithsonianDownloader)
        result = adapter.parse_html(raw, base_url=url)
        for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
            for photo in ("hero.jpg", "second.jpg", "third.jpg"):
                self.assertEqual(output.count("https://www.smithsonianmag.com/" + photo), 1)
            for unwanted in ("hero-mobile.jpg", "hero-desktop.jpg", "unrelated.jpg"):
                self.assertNotIn(unwanted, output)
            self.assertLess(output.index("hero.jpg"), output.index("Lead caption"))
            self.assertLess(output.index("Lead caption"), output.index("Intro."))
            self.assertLess(output.index("Intro."), output.index("second.jpg"))
            self.assertLess(output.index("second.jpg"), output.index("Second caption"))
            self.assertLess(output.index("Further details."), output.index("third.jpg"))
            self.assertIn("Third caption", output)
            self.assertEqual(output.count("Photographer B"), 2)
        self.assertIs(type(p.downloader_for("https://smithsonianmag.com.evil.test/story")), p.Downloader)


class NPRFigureTests(unittest.TestCase):
    def test_story_photo_wrappers_survive_extraction_and_compaction(self):
        from dashboard.server import sanitize
        prose = ("The story includes several illustrations alongside the text. "
                 "The author describes the subjects and explains their significance. ") * 4
        raw = f"""<html><body><main>
        <article class="story"><h1>Illustrated story</h1>
        <div id="storytext" class="storytext">
          <div class="bucketwrap image x-large">
            <div class="imagewrap"><picture><source srcset="/wide.webp">
              <img src="/lead.jpg?size=large&amp;format=webp" alt="Lead image"></picture></div>
            <div class="credit-caption"><div class="caption">Lead caption. <b class="credit">Example Publisher</b>
              <b class="hide-caption">hide caption</b></div>
              <button class="toggle-caption">toggle caption</button><span class="credit">Example Publisher</span></div></div>
          <p>Introduction. {prose}</p>
          <div class="bucketwrap image small">
            <div class="imagewrap"><a href="/book"><picture><img src="https://npr.brightspotcdn.com/dims3/default/format/webp/?url=cover.tiff" alt="Book cover"></picture></a></div>
            <div class="credit-caption"><span class="credit">Example Publisher</span></div></div>
          <p>Further details. {prose}</p>
          <div class="bucketwrap image small">
            <div class="imagewrap"><picture><img data-src="/third.jpg" alt="Third image"></picture></div>
            <div class="credit-caption"><span class="credit">Example Publisher</span></div></div>
          <p>Conclusion. {prose}</p>
        </div></article>
        <article class="recommended-story"><div class="bucketwrap image">
          <picture><img src="/unrelated.jpg"></picture></div></article>
        </main></body></html>"""
        url = "https://www.npr.org/2026/01/01/example"
        adapter = p.downloader_for(url)
        self.assertIsInstance(adapter, p.NPRDownloader)
        self.assertIsInstance(p.downloader_for("https://npr.org/story"), p.NPRDownloader)
        self.assertIs(type(p.downloader_for("https://npr.org.evil.test/story")), p.Downloader)
        for stored in (raw, p.unpack_raw_html({
                "raw_html": p.pack_raw_html(raw), "raw_html_encoding": p.RAW_ENCODING})):
            result = adapter.parse_html(stored, base_url=url)
            for output in (result["cooked"], result["markdown"], sanitize(result["cooked"], url)):
                for photo in ("https://www.npr.org/lead.jpg", "https://npr.brightspotcdn.com/dims3/default/format/webp/?url=cover.tiff", "https://www.npr.org/third.jpg"):
                    self.assertEqual(output.count(photo), 1)
                self.assertNotIn("unrelated.jpg", output)
                self.assertNotIn("hide caption", output)
                self.assertNotIn("toggle caption", output)
                self.assertNotIn("#deck.webp", output)
                self.assertIn("Lead image", output)
                self.assertIn("Lead caption.", output)
                self.assertEqual(output.count("Example Publisher"), 3)
                self.assertLess(output.index("lead.jpg"), output.index("Introduction."))
                self.assertLess(output.index("Introduction."), output.index("cover.tiff"))
                self.assertLess(output.index("cover.tiff"), output.index("Further details."))
                self.assertLess(output.index("Further details."), output.index("third.jpg"))
            self.assertIn("size=large&format=webp", result["markdown"])

    def test_mixed_content_and_multiple_images_not_flattened(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup("""<div id="storytext">
            <div class="bucketwrap image"><img src="https://example.org/one.jpg">
              <img src="https://example.org/two.jpg"></div>
            <div class="bucketwrap image"><img src="https://example.org/one.jpg">
              <div>Unidentified content</div><div class="credit-caption">Credit</div></div>
            </div>""", "html.parser")
        before = str(soup)
        self.assertEqual(p.normalize_inline_figures(soup, "div.bucketwrap.image",
            defer_captions=True, caption_selector=".credit-caption"), {})
        self.assertEqual(str(soup), before)


class GenericLayoutNormalizationTests(unittest.TestCase):
    def test_split_layout_retains_sections_photos_and_caption_links(self):
        first = "The opening part gives background and tells us about the people involved in this story. " * 5
        last = "The final part describes the results and explains the evidence behind the conclusions. " * 5
        raw = f"""<main><article><h1>Article title</h1>
          <div class="row"><div class="col-md-8"><p>{first}</p></div></div>
          <div class="grid"><div class="column">
            <figure><div><picture><source srcset="/large.jpg 2x">
              <img src="/pic.jpg" alt="First image"></picture></div>
              <figcaption>First caption <a href="/credit">credit</a></figcaption></figure>
            <figure><img data-srcset="/small.jpg 400w, /second.jpg 800w" alt="Second image">
              <figcaption>Second caption</figcaption></figure>
          </div></div>
          <div class="row"><div class="col-lg-8"><h2>Second heading</h2><p>{last}</p></div></div>
          <aside>Unrelated recommendation <img src="/unrelated.jpg"></aside>
          </article></main>"""
        for host in ("example.com", "another.example"):
            with self.subTest(host=host):
                result = p.parse_html(raw, base_url=f"https://{host}/post", parser="readability")
                for output in (result["cooked"], result["markdown"]):
                    expected = ("The opening part", "/pic.jpg", "First caption", "/credit",
                                "/second.jpg", "Second caption", "Second heading", "The final part")
                    positions = [output.index(item) for item in expected]
                    self.assertEqual(positions, sorted(positions))
                    self.assertNotIn("unrelated.jpg", output)
                    self.assertNotIn("Unrelated recommendation", output)
                self.assertEqual(result["markdown"].count("/pic.jpg"), 1)
                self.assertEqual(result["markdown"].count("/second.jpg"), 1)
                self.assertIn(f"[credit](https://{host}/credit)", result["markdown"])

    def test_legacy_layout_table_and_center_are_transparent(self):
        raw = """<main><article><h1>Title</h1>
          <table role="presentation" border="0"><tbody><tr><td>
           <h2>First section</h2><p>First paragraph <a href="/link">with a link</a>.</p>
          </td></tr></tbody></table>
          <center><h2>Second section</h2><p>Second paragraph.</p></center>
          <table><tr><td>Real data</td></tr></table>
          </article></main>"""
        soup = p.BeautifulSoup(raw, "lxml")
        p.normalize_article_layout(soup.article)
        self.assertEqual([x.name for x in soup.article.find_all(recursive=False)],
                         ["h1", "h2", "p", "h2", "p", "table"])
        self.assertEqual(soup.a["href"], "/link")
        self.assertEqual(soup.table.get_text(strip=True), "Real data")

    def test_preserve_meaningful_and_ambiguous_wrappers(self):
        raw = """<article><div class="related"><p>Recommendation</p></div>
          <div id="target"><p>Link target</p></div>
          <div style="display:none"><p>Hidden text</p></div>
          <div class="row"><p>Text</p>Loose text</div>
          <div role="note"><p>Note</p></div>
          <figure><div class="row"><p>Caption</p></div></figure>
          <table role="presentation"><tr><td><p>One</p></td><td><p>Two</p></td></tr></table>
          <table role="presentation" id="anchor"><tr><td><p>Anchored</p></td></tr></table>
          <article><div class="row"><p>Nested story</p></div></article></article>"""
        soup = p.BeautifulSoup(raw, "html.parser")
        original = str(soup)
        p.normalize_article_layout(soup.article)
        self.assertEqual(str(soup), original)

    def test_responsive_images_without_src_and_ambiguous_sources(self):
        soup = p.BeautifulSoup("""<article>
          <img srcset="/small.jpg 320w, /large.jpg 1280w">
          <img data-srcset="/small.jpg 1x, /retina.jpg 2x">
          <picture><source srcset="/photo.webp 1x, /photo2.webp 2x"><img></picture>
          <picture><source media="(min-width: 500px)" srcset="/wide.jpg"><img></picture>
          <picture><source srcset="/photo.webp"><source srcset="/photo.jpg"><img></picture>
          <img src="/real.jpg" srcset="/other.jpg 2x">
          <img srcset="javascript:bad 2x, /safe.jpg 1x">
          <img srcset="/mixed.jpg 2x, /wide.jpg 500w">
        </article>""", "html.parser")
        p.normalize_lazy_images(soup)
        self.assertEqual([img.get("src") for img in soup.find_all("img")],
                         ["/large.jpg", "/retina.jpg", "/photo2.webp", None, None,
                          "/real.jpg", "/safe.jpg", None])

    def test_layout_scope_requires_clear_landmark(self):
        prose = "An ordinary paragraph explaining some interesting news. " * 5
        for tag in ("article", "main"):
            soup = p.BeautifulSoup(f"<{tag}><h1>Headline</h1><p>{prose}</p></{tag}>",
                                   "html.parser")
            self.assertIs(p.layout_scope(soup), soup.find(tag))
        soup = p.BeautifulSoup(f"<main><article><h1>A</h1><p>{prose}</p></article>"
                               f"<article><h1>B</h1><p>{prose}</p></article></main>", "html.parser")
        self.assertIsNone(p.layout_scope(soup))
