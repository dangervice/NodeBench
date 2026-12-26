"""Checks with a real Edge and a local stand-in for a slow node: python -B -m unittest test_browser"""
import http.server
import threading
import time
import unittest
from collections import Counter

import browser

PAGE = b"<html><head><title>t</title><script src='/small.js'></script><script src='/big.js'></script></head><body><p id=x></p>" \
       b"<script>document.getElementById('x').textContent = word</script></body></html>"


class SharedFiles(unittest.TestCase):
    def test_slow_shared_files_do_not_reject_a_node(self):
        asked = Counter()

        class Proxy(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.rsplit("/", 1)[1]
                asked[path] += 1
                if path == "big.js":
                    time.sleep(6 if asked[path] == 1 else 1)
                body = b"var word = 'hello'" if path == "big.js" else PAGE if not path else b""
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript" if path.endswith(".js") else "text/html")
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # The browser gave up.

            def log_message(self, *args): pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(browser.close)
        proxy, cfg = f"http://127.0.0.1:{server.server_port}", dict(url="http://site.test/", keyword="hello", browser_timeout=5)
        first = browser.render(proxy, cfg)
        self.assertEqual(first["state"], "可用", first)
        self.assertLess(first["ms"], 5000)
        self.assertNotIn("late", first)
        scripts, pages = asked["big.js"], asked[""]
        self.assertEqual(browser.render(proxy, cfg)["state"], "可用")
        self.assertEqual((asked["big.js"], asked[""]), (scripts, pages + 1))  # the page itself is never reused

    def test_only_files_the_site_lets_us_keep(self):
        allowed = browser.shared.allowed
        self.assertTrue(allowed({"cache-control": "public, max-age=31536000"}))
        for rule in ("", "no-store", "private, max-age=86400", "max-age=60"):
            self.assertFalse(allowed({"cache-control": rule}))


if __name__ == "__main__":
    unittest.main()
