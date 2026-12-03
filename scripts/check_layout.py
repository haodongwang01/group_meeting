"""Check project figures, the weekly roster and the latest meeting before publishing."""
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import json
import os
import subprocess


DIST = Path(__file__).resolve().parents[1] / "dist"
PROBE = b"""<!doctype html><meta charset="utf-8"><main></main>
<script>
const checks = [];
const results = [];
function record(result) {
  results.push(result);
  document.body.dataset.checkResults = JSON.stringify(results);
  return result;
}
function probe(width, url, check) {
  checks.push(new Promise(resolve => {
    const frame = document.createElement('iframe');
    frame.style.width = width + 'px';
    frame.onload = async () => {
      const doc = frame.contentDocument;
      try {
        const content = Boolean(await check(doc));
        const scrollWidth = doc.documentElement.scrollWidth;
        const overflow = [...doc.querySelectorAll('body *')].filter(element =>
          element.getClientRects().length && element.getBoundingClientRect().right > width
        ).map(element => element.tagName + (element.className ? '.' + String(element.className).replaceAll(' ', '.') : ''));
        resolve(record({url, width, passed: content && scrollWidth <= width,
          content, scrollWidth, overflow: overflow.slice(0, 10)}));
      } catch (error) {
        resolve(record({url, width, passed: false, error: String(error)}));
      }
    };
    frame.src = url;
    document.querySelector('main').append(frame);
  }));
}
for (const width of [320, 390]) {
  probe(width, '/weekly/index.html', doc => {
    const row = doc.querySelector('.w-rows li');
    const name = row.querySelector('.w-name');
    const content = row.children[1];
    const nav = doc.querySelector('.site-header a[href$="weekly/index.html"]');
    const button = doc.querySelector('.w-weeks summary');
    button.click();
    return nav.getClientRects().length &&
      name.getBoundingClientRect().bottom <= content.getBoundingClientRect().top &&
      doc.querySelector('.w-weeks[open] nav a').getClientRects().length;
  });
}
for (const width of [390, 1280]) {
  probe(width, '/index.html#sparse-wam', async doc => {
    const link = doc.querySelector('#sparse-wam figure a.zoom');
    const img = link.querySelector('img');
    img.loading = 'eager';
    await img.decode();
    if (doc.defaultView.getComputedStyle(img).objectFit !== 'contain' ||
        img.getBoundingClientRect().width <= 0 || img.currentSrc !== link.href) return false;
    link.click();
    const dialog = doc.querySelector('#lightbox');
    const enlarged = dialog.querySelector('img');
    await enlarged.decode();
    const opened = dialog.open && enlarged.currentSrc === link.href;
    dialog.close();
    return opened;
  });
  probe(width, LATEST_MEETING, async doc => {
    const links = [...doc.querySelectorAll('.toc a[href^="#"]')];
    if (!doc.querySelector('.article-header h1') || !links.length ||
        !links.every(link => doc.getElementById(link.hash.slice(1)))) throw new Error('Missing meeting heading or TOC target');
    for (const section of doc.querySelectorAll('.evidence')) section.open = true;
    for (const img of doc.querySelectorAll('.prose figure img')) {
      img.loading = 'eager';
      await img.decode();
      if (!img.naturalWidth || !img.alt || !img.closest('figure').querySelector('figcaption')) throw new Error('Invalid figure: ' + img.src);
      const zoom = img.closest('a.zoom');
      if (zoom) {
        zoom.click();
        const dialog = doc.querySelector('#lightbox');
        if (!dialog.open || dialog.querySelector('img').src !== zoom.href) throw new Error('Lightbox did not open the figure: ' + zoom.href);
        dialog.close();
      }
    }
    return true;
  });
}
document.body.dataset.checkCount = String(checks.length);
Promise.all(checks).then(results => {
  document.body.dataset.checked = results.every(result => result.passed) ? 'yes' : 'no';
  window.dispatchEvent(new Event('meeting-probe-complete'));
});
</script>"""


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/probe":
            return super().do_GET()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(self.server.probe)

    def log_message(self, *_):
        pass


class ProbeResult(HTMLParser):
    def __init__(self, dom):
        super().__init__()
        self.checked = False
        self.results = []
        self.expected = None
        self.feed(dom.decode())

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            attrs = dict(attrs)
            self.checked = attrs.get("data-checked") == "yes"
            self.results = json.loads(attrs.get("data-check-results", "[]"))
            if "data-check-count" in attrs:
                self.expected = int(attrs["data-check-count"])


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=DIST)) as server:
        meetings = json.loads((DIST.parent / "content" / "meetings.json").read_text(encoding="utf-8"))
        url = f"/meetings/{meetings[0]['date']}.html"
        server.probe = PROBE.replace(b"LATEST_MEETING", json.dumps(url).encode())
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            try:
                dom = subprocess.check_output([
                    "node", str(DIST.parent / "scripts" / "browser_probe.mjs"),
                    f"http://127.0.0.1:{server.server_port}/probe",
                ], stderr=subprocess.STDOUT, timeout=40)
            except subprocess.CalledProcessError as error:
                message = error.output.decode().strip().replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    print(f"::error title=Browser probe failed::{message}")
                raise SystemExit(error.output.decode()) from error
            result = ProbeResult(dom)
            for check in result.results:
                print(json.dumps(check, ensure_ascii=False))
                if not check["passed"] and os.environ.get("GITHUB_ACTIONS") == "true":
                    message = json.dumps(check, ensure_ascii=False).replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
                    print(f"::error title=Browser check failed::{message}")
            if not result.checked:
                if result.expected is None or len(result.results) != result.expected:
                    message = f"Completed {len(result.results)} browser probes; expected {result.expected}"
                    print(f"::error title=Incomplete browser checks::{message}" if os.environ.get("GITHUB_ACTIONS") == "true" else message)
                raise SystemExit("Project figure, weekly roster or latest meeting failed browser checks")
            print(f"Verified weekly layout at 320/390 px and the project figure and {url} at 390/1280 px.")
        finally:
            server.shutdown()
