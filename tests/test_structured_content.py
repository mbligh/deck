import json
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
import pipeline as p
import structured_content as sc


URL = "https://www.epicurious.com/recipes/food/views/example"
RECIPE = {
    "@context": "https://schema.org", "@type": ["Recipe", "CreativeWork"],
    "url": URL, "name": "Example Cake", "image": [
        {"@type": "ImageObject", "contentUrl": "/cake.jpg"}, "/alternate.jpg"],
    "articleBody": "First paragraph.\nSecond paragraph.",
    "recipeYield": "8 servings", "totalTime": "PT1H",
    "recipeIngredient": ["2 eggs", "1 cup flour", "1 cup sugar"],
    "recipeInstructions": [
        {"@type": "HowToSection", "name": "Batter", "itemListElement": [
            {"@type": "HowToStep", "text": "Mix the eggs and flour."}]},
        {"@type": "HowToSection", "name": "Topping", "itemListElement": [
            {"@type": "HowToStep", "text": "Add sugar."},
            {"@type": "HowToStep", "text": "Bake."}]},
    ],
}


def raw(data, html=""):
    encoded = json.dumps(data).replace("<", r"\u003c")
    return f'<main><article>{html}</article></main><script type="application/ld+json">{encoded}</script>'


class StructuredRecipeTests(unittest.TestCase):
    def test_render_complete_recipe_without_trafilatura(self):
        html = """<h1>Example Cake</h1><h2>Ingredients</h2><div>
          <h3>Batter</h3><div>2 eggs</div><div>1 cup flour</div>
          <h3>Topping</h3><div>1 cup sugar</div></div>
          <h2>Preparation</h2><p>Some preparation</p>
          <aside>Unrelated recommendations</aside>"""
        graph = {"@context": "https://schema.org", "@graph": [
            {"@type": "WebSite", "name": "Example"}, RECIPE]}
        with patch.object(p.trafilatura, "extract", side_effect=AssertionError("unexpected fallback")):
            result = p.downloader_for(URL).parse_html(raw(graph, html), base_url=URL)
        soup = BeautifulSoup(result["cooked"], "html.parser")
        self.assertEqual([x.get_text() for x in soup.select("ul li")], RECIPE["recipeIngredient"])
        self.assertEqual([x.get_text() for x in soup.select("h3")], ["Batter", "Topping", "Batter", "Topping"])
        self.assertEqual([x.get_text() for x in soup.select("h4")], ["Step 1", "Step 2", "Step 3"])
        self.assertEqual(soup.img["src"], "https://www.epicurious.com/cake.jpg")
        self.assertNotIn("alternate.jpg", result["markdown"])
        self.assertIn("First paragraph.\n\nSecond paragraph.", result["markdown"])
        self.assertIn("8 servings", result["markdown"])
        self.assertNotIn("Unrelated recommendations", result["markdown"])

    def test_missing_or_ambiguous_or_restricted_recipe_falls_back(self):
        for data in (
            {"@type": "Recipe", "name": "not Schema.org"},
            {**RECIPE, "recipeIngredient": []},
            {**RECIPE, "recipeInstructions": [{"@type": "HowToStep"}]},
            {**RECIPE, "isAccessibleForFree": False},
            {**RECIPE, "url": "https://example.com/unrelated"},
            [RECIPE, {**RECIPE, "name": "Another recipe"}],
            {"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [RECIPE]},
        ):
            with self.subTest(data=data), patch.object(p, "parse_html", return_value={"fallback": True}) as fallback:
                result = p.downloader_for(URL).parse_html(raw(data), base_url=URL)
                self.assertEqual(result, {"fallback": True})
                fallback.assert_called_once()
        with patch.object(p, "parse_html", return_value={"fallback": True}):
            self.assertEqual(p.downloader_for(URL).parse_html('<script type="application/ld+json">{oops</script>', base_url=URL), {"fallback": True})

    def test_plain_text_and_unsafe_image_not_executable(self):
        data = {**RECIPE, "image": "javascript:bad", "recipeIngredient": ["<img src=x onerror=evil()>"],
                "recipeInstructions": "<script>bad()</script>"}
        soup = BeautifulSoup(sc.render_recipe(raw(data), URL), "html.parser")
        self.assertIsNone(soup.find(["script", "img"]))
        self.assertEqual(soup.li.get_text(), data["recipeIngredient"][0])
        self.assertIn("<script>bad()</script>", soup.get_text())

    def test_wrong_group_does_not_reorder_or_drop_ingredients(self):
        rendered = sc.render_recipe(raw(RECIPE, "<h2>Ingredients</h2><h3>Incorrect</h3><div>1 cup flour</div>"), URL)
        soup = BeautifulSoup(rendered, "html.parser")
        self.assertEqual([x.get_text() for x in soup.select("ul li")], RECIPE["recipeIngredient"])
        self.assertNotIn("Incorrect", soup.get_text())

    def test_generic_parser_only_opted_in_for_epicurious(self):
        self.assertIsInstance(p.downloader_for("https://epicurious.com/example"), p.StructuredContentDownloader)
        for url in ("https://example.com/recipe", "https://epicurious.com.example.org/recipe"):
            with patch.object(p, "parse_html", return_value={"fallback": True}):
                self.assertEqual(p.downloader_for(url).parse_html(raw(RECIPE), base_url=url), {"fallback": True})

    def test_main_entity_reference_and_string_instructions(self):
        recipe = {**RECIPE, "@type": "https://schema.org/Recipe", "recipeInstructions": ["Mix.", "Bake."]}
        data = {"@context": "https://schema.org", "@type": "WebPage",
                "mainEntity": recipe}
        soup = BeautifulSoup(sc.render_recipe(raw(data), URL), "html.parser")
        self.assertEqual(len(soup.select("h4")), 2)

    def test_syndicated_recipe_matches_unique_canonical(self):
        canonical = "https://other.example/recipe/example"
        html = '<link rel="canonical" href="' + canonical + '">'
        data = {**RECIPE, "url": canonical}
        self.assertIsNotNone(sc.render_recipe(html + raw(data), URL))
        self.assertIsNone(sc.render_recipe(html + '<link rel="canonical" href="https://other.example/unrelated">' + raw(data), URL))
