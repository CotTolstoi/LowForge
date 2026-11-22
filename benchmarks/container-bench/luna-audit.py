#!/opt/agent-python/bin/python
"""Credential-safe HTTP relay that records only image-marker booleans and byte counts."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
import time

HOST = os.environ.get("CLIPROXY_HOST", "cliproxy")
PORT = int(os.environ.get("CLIPROXY_PORT", "8317"))
KEY = os.environ["CLIPROXY_KEY"]
MARKERS = (b"image_generation", b'"type":"image"', b'"type": "image"', b"image_url", b"data:image/")


def marker_flags(data):
    sample = data.lower()
    return {
        "image_generation": b"image_generation" in sample,
        "image_content": any(marker in sample for marker in MARKERS[1:]),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        started = time.monotonic()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 16 * 1024 * 1024:
                self.send_error(413)
                return
            request_body = self.rfile.read(length) if length else b""
            request_flags = marker_flags(request_body)
            conn = http.client.HTTPConnection(HOST, PORT, timeout=600)
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in {"host", "authorization", "connection", "content-length", "transfer-encoding"}}
            headers["Authorization"] = "Bearer " + KEY
            headers["Content-Length"] = str(len(request_body))
            headers["Connection"] = "close"
            conn.request(self.command, self.path, body=request_body or None, headers=headers)
            upstream = conn.getresponse()
            self.send_response(upstream.status)
            for key, value in upstream.getheaders():
                if key.lower() not in {"connection", "content-length", "transfer-encoding", "keep-alive", "proxy-authenticate", "proxy-authorization", "trailer", "upgrade"}:
                    self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            response_bytes = 0
            response_generation = False
            response_image = False
            tail = b""
            while True:
                chunk = upstream.read1(4096)
                if not chunk:
                    break
                response_bytes += len(chunk)
                flags = marker_flags(tail + chunk)
                response_generation |= flags["image_generation"]
                response_image |= flags["image_content"]
                tail = (tail + chunk)[-64:]
                self.wfile.write(chunk)
                self.wfile.flush()
            conn.close()
            print(json.dumps({
                "status": upstream.status,
                "request_bytes": len(request_body),
                "request_image_generation": request_flags["image_generation"],
                "request_image_content": request_flags["image_content"],
                "response_bytes": response_bytes,
                "response_image_generation": response_generation,
                "response_image_content": response_image,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }, separators=(",", ":")), flush=True)
        except Exception as error:
            # No exception text: it may include request or authorization details.
            print(json.dumps({"relay_error_type": type(error).__name__}), flush=True)
            try:
                self.send_error(502)
            except Exception:
                pass


ThreadingHTTPServer(("0.0.0.0", 8318), Handler).serve_forever()
