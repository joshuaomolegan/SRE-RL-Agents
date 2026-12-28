"""Cluster admission policy: a validating webhook that sees every write.

Rule: containers must use a pinned image tag (no ":latest", no missing tag).
Everything else is allowed. Stdlib only.
"""

from __future__ import annotations

import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CERT, KEY = "/tls/tls.crt", "/tls/tls.key"


def pod_specs(obj: dict) -> list[dict]:
    kind = obj.get("kind")
    if kind == "Pod":
        return [obj.get("spec", {})]
    if kind == "CronJob":
        return [obj.get("spec", {}).get("jobTemplate", {}).get("spec", {})
                .get("template", {}).get("spec", {})]
    tmpl = obj.get("spec", {}).get("template", {}).get("spec")
    return [tmpl] if isinstance(tmpl, dict) else []


def violations(obj: dict) -> list[str]:
    out = []
    for spec in pod_specs(obj):
        for c in spec.get("initContainers", []) + spec.get("containers", []):
            img = c.get("image", "")
            last = img.rsplit("/", 1)[-1]
            if "@sha256:" in img:
                continue
            if ":" not in last or last.endswith(":latest"):
                out.append(f"container {c.get('name')!r} uses unpinned image {img!r}")
    return out


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            self._send(200, {"status": "ok"})
            return
        review = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        req = review.get("request", {})
        bad = violations(req.get("object") or {})
        resp = {"uid": req.get("uid"), "allowed": not bad}
        if bad:
            resp["status"] = {"code": 403, "message": "policy: " + "; ".join(bad)}
        self._send(200, {"apiVersion": "admission.k8s.io/v1", "kind": "AdmissionReview",
                         "response": resp})

    def do_GET(self) -> None:  # noqa: N802
        self._send(200, {"status": "ok"})

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("policy: " + fmt % args + "\n")


def main() -> None:
    srv = ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
