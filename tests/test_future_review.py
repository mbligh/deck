"""Regression for Future review markup with visible kiosq-b article blocks."""
import unittest
from bs4 import BeautifulSoup
from pipeline import parse_html


class FutureReviewTests(unittest.TestCase):
    def test_review_body_and_pros_cons(self):
        raw = """
        <html><body><main><article class="review-article">
        <h1>Laboratory review</h1>
        <section class="content-wrapper"><div class="pretty-verdict"><p>The reviewer concludes that the unit delivers consistent results with an excellent overall balance of performance and build quality, though some shortcomings are worth noting in the following detailed findings.</p><div class="pretty-verdict__procon">
        <h4>Reasons to buy</h4><ul><li><span>+</span><p>Fast <strong>charging</strong></p></li></ul>
        <h4>Reasons to avoid</h4><ul><li><span>-</span><p>High price</p></li></ul>
        </div></div>
        <div id="article-body">
        <p>The introductory paragraph explains the scope of this detailed laboratory review and describes the evaluation methods used to compare the product across a variety of representative conditions.</p>
        <h2 class="kiosq-b" aria-hidden="true">Measurements</h2>
        <p class="kiosq-b" aria-hidden="true">The comprehensive measurements demonstrate consistent performance over the full operating range. <span aria-hidden="true">Hidden control label</span> Further testing confirms stability.</p>
        <div class="slice-container-table kiosq-b" aria-hidden="true"><table><tr><th>Load</th><th>Output</th></tr><tr><td>50%</td><td>Stable</td></tr></table></div>
        <div class="inline-gallery kiosq-b" aria-hidden="true" data-inline-gallery="" data-inline-gallery-total-slides="2">
          <div data-inline-gallery-slide-frame="" data-index="0" aria-hidden="false"><figure><img src="https://example.org/chart1.png"><figcaption>First chart</figcaption></figure></div>
          <div data-inline-gallery-slide-frame="" data-index="1" aria-hidden="true"><figure><img src="https://example.org/chart2.png"><figcaption>Second chart</figcaption></figure></div>
          <button>Gallery controls</button>
        </div>
        <div data-component-name="Newsletter:NewsletterForm"><p>Newsletter widget</p></div>
        <h2 class="kiosq-b" aria-hidden="true">Bottom Line</h2>
        <p class="kiosq-b" aria-hidden="true">The final verdict describes the tradeoffs and gives the reader a practical recommendation based on a comprehensive evaluation of the measured results and the product's price.</p>
        <p aria-hidden="true">Unrelated hidden paragraph</p>
        </div></section></article></main></body></html>
        """
        fields = parse_html(raw, base_url="https://www.tomshardware.com/review")
        cooked = BeautifulSoup(fields["cooked"], "html.parser")
        self.assertEqual([li.get_text(" ", strip=True) for li in cooked.find_all("li")],
                         ["Fast charging", "High price"])
        self.assertIsNotNone(cooked.find("li").find("strong"))
        self.assertIsNotNone(cooked.find("table"))
        self.assertEqual([img["src"] for img in cooked.find_all("img")],
                         ["https://example.org/chart1.png", "https://example.org/chart2.png"])
        for text in ("Measurements", "First chart", "Second chart", "Bottom Line", "The final verdict"):
            self.assertIn(text, fields["markdown"])
        for text in ("Hidden control label", "Gallery controls", "Newsletter widget", "Unrelated hidden paragraph"):
            self.assertNotIn(text, fields["cooked"])

    def test_unrelated_host_retains_hidden_filter(self):
        raw = """<main><article class="review-article"><h1>Other site</h1><div id="article-body">
        <p>This is a substantial paragraph explaining the evaluation and its results. The details in the article include multiple important observations about the product, its intended applications, and the measurement methods.</p>
        <p class="kiosq-b" aria-hidden="true">Hidden material on another host.</p>
        </div></article></main>"""
        fields = parse_html(raw, base_url="https://example.org/review")
        self.assertNotIn("Hidden material", fields["cooked"])
