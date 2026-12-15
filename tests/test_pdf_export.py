"""Article print/PDF layout, isolation and endpoint regression tests."""
import json
import socket
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import mongomock
import catalog
from dashboard import pdf_export
from dashboard.server import DashboardData, make_handler


class PDFTests(unittest.TestCase):
    def test_printable_html_uses_paper_white_styles_and_embedded_images(self):
        article = {"title": "A < B", "date": "2026-12-14", "url": "https://example.org/article",
                   "html": '<p>First paragraph</p><figure><img src="https://example.org/p.jpg"><figcaption>Caption</figcaption></figure><img src="https://example.org/missing.jpg" alt="Photo">'}
        with tempfile.TemporaryDirectory() as directory:
            with patch("dashboard.pdf_export.time.monotonic", return_value=0):
                def image(url, work, deadline):
                    return ("image/jpeg", b"test") if url.endswith("/p.jpg") else None
                result = pdf_export.printable_html(article, "Letter", Path(directory), image_fetch=image)
        self.assertIn("A &lt; B", result)
        self.assertIn("@page { size: letter; }", result)
        self.assertIn("background: white !important", result)
        self.assertIn("data:image/jpeg;base64,dGVzdA==", result)
        self.assertIn("Caption", result)
        self.assertIn("Image unavailable: Photo", result)
        self.assertIn("https://example.org/missing.jpg", result)
        self.assertIn("img-src data:", result)
        self.assertNotIn('src="https://example.org/', result)
        with self.assertRaises(ValueError):
            pdf_export.printable_html(article, "bad", Path("."))

    def test_reject_private_images_and_pin_public_dns(self):
        def addr(value):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (value, 443))]
        for value in ("127.0.0.1", "192.168.1.1", "169.254.169.254"):
            with patch.object(pdf_export.socket, "getaddrinfo", return_value=addr(value)):
                with self.assertRaises(ValueError):
                    pdf_export.public_image_address("https://example.org/photo.jpg")
        with patch.object(pdf_export.socket, "getaddrinfo", return_value=addr("8.8.8.8")):
            self.assertEqual(pdf_export.public_image_address("https://example.org/photo.jpg"),
                             "example.org:443:8.8.8.8")
        self.assertEqual(pdf_export.pdf_filename('Bad" \n filename/'), "Bad_ _ filename.pdf")

    def test_render_invokes_chromium_and_validates_pdf(self):
        with patch.object(pdf_export.shutil, "which", return_value="/usr/bin/chromium"), \
                patch.object(pdf_export.subprocess, "Popen") as popen:
            def fake(command, **kwargs):
                output = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--print-to-pdf="))
                Path(output).write_bytes(b"%PDF-1.4\nfake")
                process = popen.return_value
                process.__enter__.return_value = process
                process.wait.return_value = 0
                return process
            popen.side_effect = fake
            result = pdf_export.render_pdf({"title": "Title", "html": "<p>Article</p>"}, "A4")
            self.assertEqual(result, b"%PDF-1.4\nfake")
            command = popen.call_args.args[0]
            self.assertIn("--headless", command)
            self.assertNotIn("--no-sandbox", command)
        with patch.object(pdf_export.shutil, "which", return_value=None):
            with self.assertRaises(pdf_export.PDFError):
                pdf_export.render_pdf({}, "A4")

    def test_http_pdf_download_and_validation(self):
        db = mongomock.MongoClient().deck
        db.subscriptions.insert_one({"_id": "BBC", "format": "RSS", "urls": ["https://example.org/feed"], "section": "News"})
        catalog.migrate(db, apply=True)
        identifier = db.articles.insert_one({"title": "Example", "sources": [1],
            "url": "https://example.org/article", "download": {"status": "succeeded"},
            "cooked": "<p>Article</p><script>bad()</script>"}).inserted_id
        data = DashboardData(db)
        with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(data)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            def request(paper, origin=base):
                return Request(base + "/api/pdf", data=json.dumps({"id": str(identifier), "paper": paper}).encode(),
                               headers={"Origin": origin, "Content-Type": "application/json"})
            try:
                with patch("dashboard.server.render_pdf", return_value=b"%PDF-1.4\nmock") as render:
                    with urlopen(request("Letter")) as response:
                        self.assertEqual(response.headers["Content-Type"], "application/pdf")
                        self.assertEqual(response.headers["Content-Disposition"], 'attachment; filename="Example.pdf"')
                        self.assertEqual(response.read(), b"%PDF-1.4\nmock")
                    self.assertEqual(render.call_args.args[1], "Letter")
                    self.assertNotIn("script", render.call_args.args[0]["html"])
                    self.assertFalse(data.detail(str(identifier))["read"])
                    self.assertFalse(data.detail(str(identifier))["archived"])
                    with self.assertRaises(HTTPError) as exc:
                        urlopen(request("invalid"))
                    self.assertEqual(exc.exception.code, 400)
                    with self.assertRaises(HTTPError) as exc:
                        urlopen(request("A4", "http://other.example"))
                    self.assertEqual(exc.exception.code, 403)
            finally:
                server.shutdown()
                thread.join()
