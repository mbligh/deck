"""Optional headed Chromium transport, isolated in a bounded subprocess."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

MAX_BYTES = 4 * 1024 * 1024


class BrowserFailure(Exception):
    pass


class BrowserWorker:
    """One lazy Xvfb/Chromium process per download invocation."""
    def __init__(self):
        self.process = None
        self.buffer = bytearray()

    def close(self):
        process, self.process = self.process, None
        self.buffer.clear()
        if process is None:
            return
        # Kill the whole isolated group, including Xvfb and Chromium, even
        # when Playwright or the worker has hung.
        try:
            process.stdin.close()
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        process.stdout.close()

    def fetch(self, url, deadline):
        try:
            if self.process is None:
                self.process = subprocess.Popen(
                    ["xvfb-run", "-a", sys.executable, str(Path(__file__).resolve()), "--worker"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
            process = self.process
            process.stdin.write(json.dumps({"url": url, "seconds": max(0, deadline-time.monotonic())}).encode()+b"\n")
            process.stdin.flush()
            while b"\n" not in self.buffer:
                remaining = deadline-time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise BrowserFailure("Browser download deadline exceeded")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise BrowserFailure("Browser worker exited (check Playwright, Chromium, Xvfb and xauth)")
                self.buffer.extend(chunk)
                if len(self.buffer) > MAX_BYTES * 6 + 65536:
                    raise BrowserFailure("Browser response exceeds size limit")
            line, _, rest = self.buffer.partition(b"\n")
            self.buffer = bytearray(rest)
            return json.loads(line)
        except (OSError, ValueError, BrowserFailure) as exc:
            self.close()
            if isinstance(exc, BrowserFailure):
                raise
            raise BrowserFailure("Browser worker unavailable: " + type(exc).__name__) from None


def fetch_page(browser, url, seconds):
    """Fetch one main-document hop; leave redirect scheduling to Deck."""
    deadline = time.monotonic() + seconds
    def remaining():
        return max(1, int((deadline-time.monotonic())*1000))

    context = browser.new_context(accept_downloads=False)
    try:
        page = context.new_page()
        cdp = context.new_cdp_session(page)
        redirect = []
        frame_id = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        # Chromium normally follows redirects automatically. Intercept the
        # document response before it follows a Location, so Deck can acquire
        # the destination site's lease and preserve its redirect limit.
        def paused(event):
            request_id = event["requestId"]
            status = event.get("responseStatusCode", 0)
            headers = {h["name"].lower(): h["value"] for h in event.get("responseHeaders", [])}
            if event.get("frameId") == frame_id and 300 <= status < 400 and headers.get("location"):
                redirect.append(headers["location"])
                cdp.send("Fetch.fulfillRequest", {"requestId": request_id, "responseCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "text/html"}], "body": ""})
            else:
                cdp.send("Fetch.continueRequest", {"requestId": request_id})

        cdp.on("Fetch.requestPaused", paused)
        cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Response"}]})
        response = page.goto(url, wait_until="domcontentloaded", timeout=remaining())
        if redirect:
            return {"redirect": redirect[0]}
        if response is None:
            return {"error": "Browser navigation produced no response"}
        if response.request.redirected_from:
            return {"error": "Unexpected browser redirect"}
        headers = response.headers
        status = response.status
        media = headers.get("content-type", "").split(";")[0].strip().lower()
        result = {"status": status, "media": media, "retry_after": headers.get("retry-after")}
        if not 200 <= status < 300 or media not in ("text/html", "application/xhtml+xml"):
            return result
        # Allow publisher rendering to settle, as in the successful manual test.
        page.wait_for_timeout(min(10000, remaining()))
        if redirect or page.url != response.url:
            return {"error": "Unexpected browser navigation"}
        html = page.content()
        if len(html.encode("utf-8")) > MAX_BYTES:
            return {"oversize": True}
        result["html"] = html
        return result
    finally:
        context.close()


def worker():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/usr/bin/chromium", headless=False, chromium_sandbox=True)
        try:
            for line in sys.stdin:
                try:
                    request = json.loads(line)
                    result = fetch_page(browser, request["url"], request["seconds"])
                except Exception as exc:
                    result = {"error": "Browser navigation failed: " + type(exc).__name__}
                print(json.dumps(result), flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    if sys.argv[1:] != ["--worker"]:
        sys.exit("Internal Deck browser worker")
    worker()
