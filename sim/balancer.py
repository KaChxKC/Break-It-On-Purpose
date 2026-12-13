"""A tiny round-robin HTTP load balancer, standing in for the AWS Application Load Balancer."""
import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make_server(port, fleet, sim):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _local(self):
            if self.path == "/sim/state":
                return self._send(200, json.dumps(sim.state()).encode())
            if self.path == "/sim/kill" and self.command == "POST":
                iid = fleet.kill()
                if iid:
                    sim.log("kill", f"{iid} terminated by the operator (simulated instance failure)")
                return self._send(200, json.dumps({"killed": iid}).encode())
            if self.path == "/sim/reset" and self.command == "POST":
                fleet.reset()
                sim.log("info", "fleet reset to 2 instances")
                return self._send(200, b'{"ok": true}')
            return self._send(404, b'{"error": "unknown sim endpoint"}')

        def _proxy(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            backend = fleet.next_backend()
            if backend is None:
                return self._send(502, b'{"error": "no healthy instances"}')
            iid, port = backend
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                conn.request(self.command, self.path, body=body,
                             headers={"Content-Type": self.headers.get("Content-Type", "application/json")})
                resp = conn.getresponse()
                data = resp.read()
                self._send(resp.status, data, resp.getheader("Content-Type", "application/json"))
                conn.close()
            except Exception:
                fleet.mark_unhealthy(iid)
                self._send(502, b'{"error": "backend failed"}')

        def _dispatch(self):
            if self.path.startswith("/sim/"):
                return self._local()
            return self._proxy()

        do_GET = do_POST = _dispatch

    return ThreadingHTTPServer(("0.0.0.0", port), Handler)
