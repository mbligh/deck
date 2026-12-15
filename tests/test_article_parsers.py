import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import article_parsers as parsers
import pipeline as p


class ArticleParserTests(unittest.TestCase):
    def test_site_selection(self):
        self.assertEqual(parsers.parser_for("https://www.bbc.com/news/a"), "readability")
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "sites.json"
            config.write_text(json.dumps({"default_parser": "readability", "parser_overrides": {"Example.COM": "trafilatura"}}))
            self.assertEqual(parsers.parser_for("https://example.com/story", config), "trafilatura")
            self.assertEqual(parsers.parser_for("https://example.com.evil.test/story", config), "readability")
            config.write_text(json.dumps({"default_parser": "invalid"}))
            with self.assertRaises(ValueError):
                parsers.parser_for("https://example.com", config)

    def test_default_readability_html_and_markdown(self):
        prose = "The author describes the history of a local building and its renovation. " * 8
        raw = f"""<html><body><nav>Menu</nav><main><article>
        <p>{prose}</p><h2><span><b>Section title</b></span></h2>
        <p>A photograph and a <a href="/details">related detail</a>. {prose}</p>
        <figure><img src="/photo.jpg" alt="The building"><figcaption>Photo caption</figcaption></figure>
        <p>Conclusion. {prose}</p></article></main><footer>Footer</footer></body></html>"""
        with patch.object(p.trafilatura, "extract", side_effect=AssertionError("unexpected legacy fallback")):
            result = p.parse_html(raw, base_url="https://example.com/story")
        self.assertIn("##", result["markdown"])
        self.assertIn("Section title", result["markdown"])
        self.assertIn("[related detail](https://example.com/details)", result["markdown"])
        self.assertIn("https://example.com/photo.jpg", result["markdown"])
        self.assertIn("Photo caption", result["markdown"])
        self.assertNotIn("Menu", result["markdown"])
        self.assertNotIn("Footer", result["markdown"])

    def test_explicit_trafilatura_never_runs_readability(self):
        with patch.object(p, "extract_readability", side_effect=AssertionError("wrong engine")),              patch.object(p.trafilatura, "extract", return_value="<p>Legacy result.</p>"):
            self.assertEqual(p.parse_html("<p>Example</p>", parser="trafilatura")["markdown"], "Legacy result.")

    def test_toms_hardware_keeps_marked_story_paragraphs_from_stored_html(self):
        intro = "The opening paragraph describes a modern recreation of a classic home computer. " * 6
        closing = "The closing paragraph describes the games that come with the machine. " * 4
        raw = f"""<article class="news-article"><div id="article-body">
        <p>{intro}</p>
        <p aria-hidden="true">Hidden interface prose.</p>
        <div class="inline-gallery kiosq-b" aria-hidden="true">Hidden gallery controls.</div>
        <p class="kiosq-b" aria-hidden="true">{closing}<em>Last game.</em>
        <span aria-hidden="true">Hidden nested label.</span></p>
        </div><p class="kiosq-b" aria-hidden="true">Hidden text outside the body.</p></article>"""
        stored = p.unpack_raw_html({"raw_html": p.pack_raw_html(raw), "raw_html_encoding": p.RAW_ENCODING})
        for host in ("www.tomshardware.com", "example.com"):
            with self.subTest(host=host):
                url = f"https://{host}/story"
                result = p.downloader_for(url).parse_html(stored, base_url=url)
                for field in ("cooked", "markdown"):
                    output = result[field]
                    self.assertIn(intro.strip(), output)
                    self.assertEqual("Last game." in output, host == "www.tomshardware.com")
                    self.assertNotIn("Hidden ", output)

    def test_readability_error_or_empty_result_falls_back(self):
        for value in (None, parsers.ReadabilityError("missing node")):
            kwargs = {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}
            with self.subTest(value=value), patch.object(p, "extract_readability", **kwargs),                  patch.object(p.trafilatura, "extract", return_value="<p>Fallback result.</p>"):
                self.assertEqual(p.parse_html("<p>Example</p>")["markdown"], "Fallback result.")

    def test_untrusted_script_never_runs(self):
        prose = "The visible article explains a substantial subject in detail. " * 15
        cooked = parsers.extract_readability(f'<article><p>{prose}</p><script>document.body.textContent="EXECUTED"</script></article>')
        self.assertIn("visible article", cooked)
        self.assertNotIn("EXECUTED", cooked)
