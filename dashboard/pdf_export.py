"""Render sanitized Deck articles to self-contained, printable PDFs."""
import html
import ipaddress
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from base64 import b64encode
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

PAPER = {"Letter": "letter", "A4": "A4"}
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
MAX_IMAGE = 6 * 1024 * 1024
MAX_IMAGES_TOTAL = 24 * 1024 * 1024
MAX_PDF = 48 * 1024 * 1024
STYLE = Path(__file__).resolve().parent / "static" / "style.css"


class PDFError(RuntimeError):
    pass


def public_image_address(url):
    """Resolve and pin image downloads; never fetch private/LAN destinations."""
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or
            parts.username or parts.password or parts.port not in (None, 80, 443)):
        raise ValueError("Unsafe image URL")
    host = parts.hostname
    # Skip unusual/encoded host names, including IPv6 literals. Ordinary
    # host names may resolve to IPv4 or IPv6.
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise ValueError("Unsafe image host")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    addresses = {ipaddress.ip_address(entry[4][0])
                 for entry in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise ValueError("Non-public image address")
    address = min(addresses, key=lambda ip: (ip.version, int(ip)))
    resolved = f"[{address}]" if address.version == 6 else str(address)
    return f"{host}:{port}:{resolved}"


def fetch_image(url, work, deadline):
    """Fetch a bounded raster image, checking every redirect independently."""
    target = work / "image"
    for _ in range(4):
        remaining = min(8, deadline - time.monotonic())
        if remaining <= 0:
            return None
        try:
            pin = public_image_address(url)
            response = subprocess.run([
                "curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
                "--proto", "=http,https", "--connect-timeout", str(min(3, remaining)),
                "--max-time", str(remaining), "--max-filesize", str(MAX_IMAGE),
                "--resolve", pin, "--output", str(target),
                "--write-out", "%{http_code}\n%{content_type}\n%{redirect_url}",
                "--", url
            ], capture_output=True, text=True, timeout=remaining + 1, check=True)
            status, media, redirect = response.stdout.split("\n", 2)
            if status.startswith("3") and redirect:
                url = redirect
                continue
            media = media.split(";", 1)[0].lower().strip()
            if status != "200" or media not in IMAGE_TYPES or target.stat().st_size > MAX_IMAGE:
                return None
            return media, target.read_bytes()
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None


def printable_html(article, paper, work, *, image_fetch=fetch_image):
    if paper not in PAPER:
        raise ValueError("Invalid paper size")
    # The caller passes the same allowlisted HTML used by the reader.
    body = BeautifulSoup(article.get("html") or "", "html.parser")
    if not body.contents:
        body.append(body.new_tag("p"))
        body.p.string = article.get("summary") or "Full article unavailable."
    # No publisher resources are loaded by Chromium itself. Embed the images
    # we can retrieve securely; retain useful links for unavailable images.
    deadline = time.monotonic() + 25
    budget = MAX_IMAGES_TOTAL
    fetched = {}
    for image in body.find_all("img"):
        url = image.get("src", "")
        if url not in fetched:
            result = image_fetch(url, work, deadline) if budget > 0 and time.monotonic() < deadline else None
            if result and len(result[1]) <= budget:
                media, data = result
                fetched[url] = (f"data:{media};base64," + b64encode(data).decode("ascii"), len(data))
            else:
                fetched[url] = None
        if fetched[url] and fetched[url][1] <= budget:
            image["src"] = fetched[url][0]
            budget -= fetched[url][1]
            image["loading"] = "eager"
        else:
            label = body.new_tag("span", attrs={"class": "image-unavailable"})
            label.string = "Image unavailable" + (": " + image["alt"] if image.get("alt") else "")
            if url and image.find_parent("a") is None:
                link = body.new_tag("a", href=url)
                link.string = " (open image)"
                label.append(link)
            image.replace_with(label)
    title = html.escape(article.get("title") or "Article")
    date = html.escape(article.get("date") or "")
    url = article.get("url") or ""
    original = f'<a href="{html.escape(url, quote=True)}">Original article</a>' if url else ""
    css = STYLE.read_text(encoding="utf-8")
    # Fixed CSS values only, never user-provided CSS. Document has no scripts
    # and network resources are denied; linked URLs remain clickable in PDF.
    return (f'<!doctype html><html><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
            'img-src data:; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
            f'<title>{title}</title><style>{css}\n@page {{ size: {PAPER[paper]}; }}</style></head>'
            f'<body><main id="deck"><section id="reader"><article class="reader-inner">'
            f'<h1>{title}</h1><div class="meta">{date} {original}</div>'
            f'<div class="content">{body}</div></article></section></main></body></html>')


def pdf_filename(title):
    name = re.sub(r"[^A-Za-z0-9 ._-]+", "_", title or "Article").strip(" ._")[:120]
    return (name or "Article") + ".pdf"


def render_pdf(article, paper):
    if paper not in PAPER:
        raise ValueError("Invalid paper size")
    chromium = shutil.which("chromium")
    if not chromium:
        raise PDFError("PDF export requires chromium on the Deck server")
    with tempfile.TemporaryDirectory(prefix="deck-pdf-") as directory:
        work = Path(directory)
        source, output = work / "article.html", work / "article.pdf"
        source.write_text(printable_html(article, paper, work), encoding="utf-8")
        command = [chromium, "--headless", "--disable-gpu", "--disable-background-networking",
                   "--disable-extensions", "--no-first-run", "--no-default-browser-check",
                   "--host-resolver-rules=MAP * ~NOTFOUND", "--no-pdf-header-footer",
                   f"--user-data-dir={work / 'profile'}", f"--print-to-pdf={output}", source.as_uri()]
        try:
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True) as process:
                try:
                    status = process.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise PDFError("PDF generation timed out") from None
            if status or not output.is_file() or output.stat().st_size > MAX_PDF:
                raise PDFError("Chromium could not generate PDF")
            result = output.read_bytes()
            if not result.startswith(b"%PDF-"):
                raise PDFError("Chromium produced an invalid PDF")
            return result
        except OSError as exc:
            raise PDFError("PDF generation failed") from exc
