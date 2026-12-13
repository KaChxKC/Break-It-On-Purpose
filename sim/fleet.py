"""A local stand-in for an Auto Scaling Group: runs app instances as processes on this machine.

Like the real group it keeps `desired` instances alive, replaces any that die, and lets a
responder change the desired size within a maximum. Used for the offline demo only.
"""
import itertools
import os
import subprocess
import sys
import threading
import time
import urllib.request


class Fleet:
    def __init__(self, repo, log, base_port=8100, desired=2, max_size=3, extra_env=None):
        self.repo, self.log = repo, log
        self.base_port, self.desired, self.max_size = base_port, desired, max_size
        self._next_port = base_port + 1
        self.extra_env = extra_env or {}
        self.instances = {}                 # id -> {"proc", "port", "state"}
        self.lock = threading.RLock()
        self._seq = itertools.count(1)
        self._rr = itertools.count()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    # --- lifecycle
    def start(self):
        self._thread.start()

    def stop_all(self):
        self._stop.set()
        with self.lock:
            for inst in self.instances.values():
                if inst["proc"].poll() is None:
                    inst["proc"].terminate()

    def _launch(self, reason):
        n = next(self._seq)
        iid = f"sim-i-{n:02d}"
        used = {v["port"] for v in self.instances.values()}
        port = self._next_port
        while port in used or self._port_busy(port):       # skip ports that are taken or unusable
            port += 1
        self._next_port = port + 1
        env = dict(os.environ, APP_PORT=str(port), APP_HOST="127.0.0.1", INSTANCE_ID=iid, **self.extra_env)
        proc = subprocess.Popen([sys.executable, "run.py"], cwd=self.repo, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.instances[iid] = {"proc": proc, "port": port, "state": "booting"}
        self.log("launch", f"{iid} launching ({reason})")

    @staticmethod
    def _port_busy(port):
        import socket
        # Bind test, not connect test: a port can be unusable without anything listening on it
        # (for example blocks that Docker/Hyper-V reserve on Windows).
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return False
            except OSError:
                return True

    @staticmethod
    def _probe(port):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=1.5) as r:
                return r.status == 200
        except Exception:
            return False

    def _loop(self):
        while not self._stop.is_set():
            self.reconcile()
            time.sleep(1.0)

    def reconcile(self):
        with self.lock:
            for iid, inst in list(self.instances.items()):
                if inst["proc"].poll() is not None:
                    del self.instances[iid]
                    self.log("kill", f"{iid} terminated (exit code {inst['proc'].returncode})")
                elif inst["state"] == "booting" and self._probe(inst["port"]):
                    inst["state"] = "healthy"
                    self.log("join", f"{iid} passed health checks and joined the load balancer")
            alive = len(self.instances)
            if not self._had_instances:
                reason = "initial capacity"
            elif self._scaling_out:
                reason = "scale-out requested by the responder"
            else:
                reason = "group below desired capacity: replacing a failed instance"
            for _ in range(self.desired - alive):
                self._launch(reason)
            self._scaling_out = False
            if self.instances:
                self._had_instances = True

    _had_instances = False
    _scaling_out = False

    # --- controls
    def set_desired(self, n):
        with self.lock:
            self._scaling_out = n > self.desired
            self.desired = max(1, min(n, self.max_size))

    def kill(self, iid=None):
        with self.lock:
            healthy = [i for i, v in self.instances.items() if v["state"] == "healthy"]
            iid = iid or (healthy[0] if healthy else None)
            if iid and iid in self.instances:
                self.instances[iid]["proc"].terminate()
                return iid
        return None

    def reset(self, size=2):
        with self.lock:
            self.desired = size
            extra = [i for i in sorted(self.instances) if self.instances[i]["state"] != "dead"][size:]
            for iid in extra:
                self.instances[iid]["proc"].terminate()

    # --- load balancer view
    def healthy(self):
        with self.lock:
            return [(i, v["port"]) for i, v in sorted(self.instances.items()) if v["state"] == "healthy"]

    def next_backend(self):
        h = self.healthy()
        return h[next(self._rr) % len(h)] if h else None

    def mark_unhealthy(self, iid):
        with self.lock:
            if iid in self.instances:
                self.instances[iid]["state"] = "booting"   # re-probed by reconcile

    def snapshot(self):
        with self.lock:
            return [{"id": i, "state": v["state"]} for i, v in sorted(self.instances.items())]
