#!/usr/bin/env python3
"""Run this next to DVD-UPC-Lookup.html, then open http://localhost:8000/DVD-UPC-Lookup.html"""
import http.server, urllib.request, urllib.parse, os, sys, json

PORT = 8000
os.chdir(os.path.dirname(os.path.abspath(__file__)))

class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/upc":
            code = urllib.parse.parse_qs(u.query).get("upc", [""])[0]
            url = "https://api.upcitemdb.com/prod/trial/lookup?upc=" + urllib.parse.quote(code)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    body, status = r.read(), r.status
            except urllib.error.HTTPError as e:
                body, status = e.read() or b"{}", e.code
            except Exception as e:
                body, status = json.dumps({"error": str(e)}).encode(), 502
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            super().do_GET()

print(f"Open http://localhost:{PORT}/DVD-UPC-Lookup.html  (Ctrl+C to stop)")
http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
