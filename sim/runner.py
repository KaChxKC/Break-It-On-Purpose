"""Offline self-healing simulation.

  python -m sim.run [--port 8080]

Real: the Flask app instances, the metric rows and feature pipeline, the Isolation Forest
detector, and the publisher (persistence + cooldown, the same class used for SNS).
Simulated: AWS only - a local load balancer, a local Auto Scaling Group (processes) and a
local alert channel standing in for SNS and the responder Lambda.
"""
import argparse
import json
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone

from agent.collector import Collector
from agent.features import build_features
from agent.schema import SCHEMA_VERSION
from heal.publisher import DetectorPublisher
from model.model import Detector

from .balancer import make_server
from .fleet import Fleet

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(REPO, "sim", "_data")


class Responder:
    """Local stand-in for the responder Lambda: scale out by one, bounded and cooled down."""

    def __init__(self, fleet, log, cooldown_s=30.0):
        self.fleet, self.log, self.cooldown_s, self._last = fleet, log, cooldown_s, 0.0

    def handle(self, source, message):
        now = time.time()
        if now - self._last < self.cooldown_s:
            self.log("responder", "responder: scale-out skipped (cooldown)")
            return
        if self.fleet.desired >= self.fleet.max_size:
            self.log("responder", f"responder: already at maximum size ({self.fleet.max_size})")
            return
        before = self.fleet.desired
        self.fleet.set_desired(before + 1)
        self._last = now
        self.log("scale", f"responder: scale out {before} -> {self.fleet.desired} (pre-emptive, from alert on {source})")


class LocalSNS:
    """Same publish() shape as the SNS client, delivering to the local responder."""

    def __init__(self, on_message):
        self.on_message = on_message

    def publish(self, TopicArn, Subject, Message):
        self.on_message(json.loads(Message))


class LocalAws:
    def __init__(self, on_message):
        self._sns = LocalSNS(on_message)

    def client(self, name):
        return self._sns


class Sim:
    def __init__(self, calibrate_s, k, alert_cooldown_s):
        self.phase, self.progress = "starting", 0.0
        self.calibrate_s, self.k, self.alert_cooldown_s = calibrate_s, k, alert_cooldown_s
        self.idle_rps = 1.0               # below this request rate an instance counts as idle
        self.confirm_rps = 5.0            # an alert only triggers scale-out if the instance really is busy
        self._last_rate = {}
        self.events = deque(maxlen=60)
        self._n = 0
        self.alerts = 0
        self.detector = None
        self.publishers = {}
        self.fleet = Fleet(REPO, self.log)
        self.responder = Responder(self.fleet, self.log)
        os.makedirs(DATA, exist_ok=True)
        for f in os.listdir(DATA):
            os.remove(os.path.join(DATA, f))

    def log(self, kind, msg):
        self._n += 1
        self.events.append({"id": self._n, "t": time.time(), "kind": kind, "msg": msg})
        try:
            print(time.strftime("%H:%M:%S"), f"[{kind}]", msg, flush=True)
        except UnicodeEncodeError:
            pass

    def state(self):
        return {"mode": "simulation", "phase": self.phase, "progress": round(self.progress, 2),
                "calibrate_s": self.calibrate_s, "desired": self.fleet.desired, "max": self.fleet.max_size,
                "instances": self.fleet.snapshot(), "alerts": self.alerts, "events": list(self.events)}

    # --- sampling
    def _row(self, system, app, iid, ts):
        return {"schema_version": SCHEMA_VERSION, "instance": iid, "ts_epoch": ts,
                "ts_iso": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(), **system, **app}

    def _tick(self, collector):
        """One 2 s sample per healthy instance, appended to that instance's file."""
        ts, system = time.time(), collector._sample_system()
        paths = {}
        for iid, port in self.fleet.healthy():
            app = Collector(f"http://127.0.0.1:{port}/metrics")._scrape_app()
            path = os.path.join(DATA, f"{iid}.jsonl")
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(self._row(system, app, iid, ts)) + "\n")
            paths[iid] = path
        return paths

    # --- phases
    def _steady_load(self, seconds, qps=6):
        end = time.time() + seconds

        def worker():
            while time.time() < end:
                t0 = time.time()
                try:
                    urllib.request.urlopen(self.url + "/load?cpu_ms=15", timeout=5).read()
                except Exception:
                    pass
                time.sleep(max(0.0, 4.0 / qps - (time.time() - t0)))
        threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
        for t in threads:
            t.start()

    def calibrate(self, collector):
        self.phase = "calibrating"
        self.log("info", f"calibrating: learning normal behaviour for {self.calibrate_s:.0f} s of steady traffic")
        self._steady_load(self.calibrate_s)
        start = time.time()
        while time.time() - start < self.calibrate_s:
            self._tick(collector)
            self.progress = (time.time() - start) / self.calibrate_s
            time.sleep(2.0)
        frames = [build_features(os.path.join(DATA, f)) for f in sorted(os.listdir(DATA))]
        import pandas as pd
        feats = pd.concat([f for f in frames if len(f)], ignore_index=True)
        self.detector = Detector(contamination=0.02).fit(feats)
        self.log("info", f"detector trained on {len(feats)} normal feature rows; self-healing is now armed")
        self.phase, self.progress = "armed", 1.0

    def _publisher(self, iid):
        if iid not in self.publishers:
            aws = LocalAws(lambda msg, i=iid: self._on_alert(i, msg))
            self.publishers[iid] = DetectorPublisher(aws, "local-topic", self.detector, k=self.k,
                                                    cooldown_s=self.alert_cooldown_s)
        return self.publishers[iid]

    def _on_alert(self, iid, msg):
        self.alerts += 1
        self.log("alert", f"anomaly alert on {iid} (score {msg['anomaly_score']:.2f}) published to the alert topic")
        if self._last_rate.get(iid, 0.0) < self.confirm_rps:
            self.log("responder", f"responder: no action on {iid}, load is normal ({self._last_rate.get(iid, 0.0):.1f} req/s)")
            return
        self.responder.handle(iid, msg)

    def watch(self, collector):
        while True:
            paths = self._tick(collector)
            for iid, path in paths.items():
                feats = build_features(path)
                if not len(feats):
                    continue
                pub = self._publisher(iid)
                # Idle is not an overload: with (almost) no traffic the metrics differ from the
                # steady-traffic baseline, which would raise false alerts and needless scale-outs.
                if feats["app_requests_total_rate"].tail(4).mean() < self.idle_rps:
                    pub._run = 0
                    self._last_rate[iid] = 0.0
                    continue
                self._last_rate[iid] = float(feats["app_requests_total_rate"].tail(3).mean())
                pub.process(feats)
            time.sleep(2.0)

    def run(self, port, wait_s=60):
        self.fleet.start()
        deadline = time.time() + wait_s
        while len(self.fleet.healthy()) < self.fleet.desired and time.time() < deadline:
            time.sleep(1)
        self.url = f"http://127.0.0.1:{port}"
        server = make_server(port, self.fleet, self)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.log("info", f"load balancer up at {self.url}  (open it in a browser)")
        collector = Collector("http://127.0.0.1:1/metrics")
        self.calibrate(collector)
        self.watch(collector)


def main():
    ap = argparse.ArgumentParser(description="Offline self-healing simulation")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--calibrate", type=float, default=60.0, help="seconds of normal traffic to learn from")
    ap.add_argument("--k", type=int, default=3, help="consecutive anomalous samples that raise an alert")
    ap.add_argument("--alert-cooldown", type=float, default=45.0)
    args = ap.parse_args()
    sim = Sim(args.calibrate, args.k, args.alert_cooldown)
    try:
        sim.run(args.port)
    except KeyboardInterrupt:
        pass
    finally:
        sim.fleet.stop_all()


if __name__ == "__main__":
    main()
