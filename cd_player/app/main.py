#!/usr/bin/env python3
"""Minimal diagnostic UI for the Home Assistant CD Player add-on."""

import json
import os
import platform
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICE = os.environ.get("CD_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "8099"))
INGRESS_PROXY_IP = "172.30.32.2"


def device_status():
    result = {
        "device": DEVICE,
        "exists": os.path.exists(DEVICE),
        "architecture": platform.machine(),
        "readable": False,
        "open_error": None,
    }

    if result["exists"]:
        try:
            fd = os.open(DEVICE, os.O_RDONLY | os.O_NONBLOCK)
            os.close(fd)
            result["readable"] = True
        except OSError as exc:
            result["open_error"] = f"{exc.__class__.__name__}: {exc}"

    return result


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.client_address[0] != INGRESS_PROXY_IP:
            self.send_error(403, "Ingress access only")
            return

        if self.path in ("/api/status", "/api/status/"):
            payload = json.dumps(device_status(), indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        body = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CD Player</title>
<style>
body{font:16px system-ui;max-width:760px;margin:3rem auto;padding:0 1rem;background:#111827;color:#f9fafb}
main{background:#1f2937;padding:1.5rem;border-radius:12px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#111827;padding:1rem;border-radius:8px}
</style>
</head>
<body><main>
<h1>CD Audio Player</h1>
<p>Étape 1 — Vérification de l'accès au lecteur optique.</p>
<pre id="status">Chargement…</pre>
</main>
<script>
fetch('./api/status').then(r=>r.json()).then(v=>{
 document.getElementById('status').textContent=JSON.stringify(v,null,2);
}).catch(e=>{
 document.getElementById('status').textContent='Erreur : '+e;
});
</script></body></html>""".encode()

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[HTTP] " + fmt % args, flush=True)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[CD Player] Listening on 0.0.0.0:{PORT}", flush=True)
    server.serve_forever()
