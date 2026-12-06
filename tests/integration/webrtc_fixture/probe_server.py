"""Controlled HTTP origin: serves the WebRTC probe page and logs the source
IP of every request. The source IP is the HTTP-route control evidence:
direct arms show the host bridge address, proxied arms must show the proxy
container's address - proving the proxy is actually in the traffic path.
"""
import http.server
import time
import sys


def log(msg):
    ms = int(time.time() * 1000) % 1000
    print(f"{time.strftime('%H:%M:%S')}.{ms:03d} {msg}", flush=True)


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log(f"HTTP-REQ src={self.client_address[0]}:{self.client_address[1]} {fmt % args}")

    def do_GET(self):
        if self.path.startswith("/probe"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            with open("/app/probe.html", "rb") as f:
                self.wfile.write(f.read())
            return
        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    log(f"probe-server listening on 0.0.0.0:{port}")
    srv.serve_forever()
