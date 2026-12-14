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
