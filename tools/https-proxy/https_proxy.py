#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""HTTPS reverse-proxy for the Wardriving client/server.

Serves the Wardriving PWA over TLS (needed for Web Bluetooth, which only runs
in a secure context). Bound to the Tailscale interface so the A16 can reach it
via the mesh. Forwards every request to the plain-HTTP wardriving server.

Usage:
    python3 https_proxy.py --listen 100.x.y.z --port 8444 --target 127.0.0.1:8000
"""
import argparse
import http.server
import ssl
import urllib.error
import urllib.request


def build_handler(target_host: str, target_port: int):
    class Proxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        _target = (target_host, target_port)

        def _forward(self):
            # Rebuild the full path (query string included).
            path = self.path
            url = f"http://{self._target[0]}:{self._target[1]}{path}"
            # Forward all headers EXCEPT hop-by-hop + Host + Content-Length.
            # Content-Length must be dropped so urllib sets the exact value it
            # sends from `data` — forwarding a stale/duplicate one corrupts POSTs.
            headers = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in ("host", "content-length", "transfer-encoding", "connection", "expect", "upgrade"):
                    continue
                headers[k] = v
            data = None
            if self.headers.get("Content-Length") is not None:
                try:
                    n = int(self.headers["Content-Length"])
                    if n > 0:
                        data = self.rfile.read(n)
                except ValueError:
                    data = None
            req = urllib.request.Request(url, data=data, headers=headers, method=self.command)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = resp.read()
                    self.send_response(resp.status)
                    for k, v in resp.headers.items():
                        if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            except urllib.error.HTTPError as e:
                body = e.read()
                self.send_response(e.code)
                for k, v in e.headers.items():
                    if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                self.send_response(502)
                self.end_headers()
                self.wfile.write(f"proxy error: {e}".encode())

        def do_GET(self):
            self._forward()

        def do_POST(self):
            self._forward()

        def do_HEAD(self):
            self._forward()

        def do_PUT(self):
            self._forward()

        def do_DELETE(self):
            self._forward()

        def do_OPTIONS(self):
            self._forward()

        def log_message(self, format, *args):
            # Keep our own concise log, routing via the target.
            print(f"[proxy] {self.command} {self.path} -> {args[0]}", flush=True)

    return Proxy


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default="100.109.10.55")
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--target", default="127.0.0.1:8000")
    ap.add_argument("--cert", required=True)
    ap.add_argument("--key", required=True)
    args = ap.parse_args()

    thost, tport = args.target.split(":")
    httpd = http.server.ThreadingHTTPServer((args.listen, args.port), build_handler(thost, int(tport)))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(args.cert, args.key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print(f"HTTPS wardriving proxy on https://{args.listen}:{args.port} -> {args.target}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
