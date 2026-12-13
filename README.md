# Break It On Purpose

**Predictive Failure Detection for Self-Healing AWS Architectures**

> Learn what *normal* looks like, then catch a failure while it's still forming —
> seconds before a threshold alarm would ever fire — and let the system heal itself.

---

## The idea

Traditional cloud monitoring is **reactive**: an alarm trips *after* CPU crosses 90%,
*after* latency spikes, *after* users are already seeing errors. By then you're
recovering from an outage instead of preventing one.

**Break It On Purpose** flips this. We train an **Isolation Forest** on
high-resolution metrics collected during *normal* operation only. The model learns
the shape of "healthy," so any drift toward failure registers as an anomaly — often
**seconds before** a static threshold would react. That early warning drives a
**self-healing loop**: the detector publishes to SNS, a Lambda pre-emptively scales
out or restarts the service, and the system recovers *before* the failure becomes
user-facing.

The name is literal: we **inject faults on purpose** (chaos engineering) to generate
a labeled dataset of real failure transitions, then measure how much earlier the model
warns compared to conventional alarms.

## Why it's different

- **Predictive, not reactive.** Features are engineered for *trend* — rolling
  mean/std, rate-of-change (slope), short-horizon deltas — so the model reacts to
  *where a metric is heading*, not just where it is. Causal by construction: a feature
  row only uses samples up to "now".
- **One model for every fault.** A single detector trained on normal data only covers
  CPU stress, database faults, instance loss, and gradual faults (CPU ramp, connection-pool
  fill, memory leak) — no per-fault threshold to tune.
- **App-level signals, not just CPU.** Latency percentiles (p50/p95/p99), error rate,
  in-flight requests, and DB connection-pool utilisation are captured every 2 s.
- **Honest measurement.** A **three-arm comparison** separates what sampling faster
  gives you from what the model adds (see below), with run-level units and bootstrap CIs.
- **Reproducible.** The labelled fault dataset, the result tables and all code are in the
  repo, so the numbers can be re-run — not just claimed.

## How we measure it (three-arm comparison)

Every fault run is scored three ways with the same causal rule (fire at the k-th
consecutive positive sample), measured from the fault onset logged by the chaos driver:

| Arm | Detector | Answers |
|-----|----------|---------|
| 1 | CloudWatch-style alarm (60 s buckets) | The conventional baseline |
| 2 | Threshold on the 2 s signal | How much comes from *sampling faster* |
| 3 | **Isolation Forest (ours)** | What one general model adds on top |

Unit of analysis is the **run** (a fault hits all instances together), reported as mean
and bootstrap confidence intervals. Sampling at 2 s detects abrupt faults about **38.7 s
earlier** than the 60 s alarm; the Isolation Forest matches the 2 s threshold while
covering all fault types with one model, and the false-positive check on held-out quiet
data is reported alongside. Tables are in `analysis/results/`.

## Architecture

```
                    ┌──────────────┐     metrics      ┌──────────────┐
     load  ───────► │  Flask app   │ ───────────────► │ metric agent │
   (hey / AB)       │  (EC2 / ASG) │  system + app    │  (psutil)    │
                    └──────┬───────┘  signals          └──────┬───────┘
                           │                                   │ engineered
                    ┌──────▼───────┐                    ┌──────▼───────┐
                    │  ALB + ASG   │                    │  Isolation   │
                    │ (self-heal)  │ ◄──── Lambda ◄─SNS─│    Forest    │
                    └──────────────┘   scale / restart  │  (detector)  │
                                                        └──────────────┘
                            ▲                                   │
                            └────── chaos: fault injector ──────┘
                                  (CPU stress, instance kill, DB fault)
```

Everything left of the detector is built and validated **locally first**. AWS is
provisioned by scripts (one-command up/down) and torn down after every session, so
credits are spent only on real chaos runs.

## Repo layout

```
app/        Flask service: /health, /metrics, /load, status dashboard
agent/      psutil metric agent + trend feature pipeline
model/      Isolation Forest training & offline validation
infra/      Scripted AWS up / down (boto3, idempotent ensure_/delete_)
chaos/      Fault injectors, labelled experiment drivers, shipping
heal/       Detector publisher, responder Lambda, recalibration
analysis/   Three-arm analysis, SLA breach, final result tables
sim/        Offline self-healing simulation (no AWS needed)
data/       Labelled fault runs (data/runs) and excluded runs
tests/      pytest suite (AWS mocked with moto)
```

## Tech stack

**App & metrics:** Python, Flask, waitress/gunicorn, SQLAlchemy, psycopg, psutil ·
**ML:** scikit-learn (Isolation Forest), pandas, NumPy · **Load:** `hey` / Apache Bench ·
**Cloud:** EC2, RDS PostgreSQL (Single-AZ), Auto Scaling + ALB, Lambda, SNS,
EventBridge, SSM Run Command, S3, IAM, CloudWatch · **Region:** `ap-south-1` (Mumbai) ·
**Local DB:** PostgreSQL 16 via Docker Compose · **Plots:** matplotlib

## Getting started (local)

> The whole pipeline runs on a laptop — no AWS account needed until chaos experiments.

```bash
git clone https://github.com/KaChxKC/Break-It-On-Purpose.git
cd Break-It-On-Purpose

python -m venv .venv
# Windows:  .venv\Scripts\activate
# Unix:     source .venv/bin/activate

pip install -r requirements.txt
pip install -r requirements-dev.txt     # tests
```

Start the database and the app, then open the dashboard at `http://127.0.0.1:8000/`:

```bash
docker compose up -d
python run.py
```

Run the tests:

```bash
python -m pytest
```

## Live dashboard

The status page shows the service banner (healthy / slowing down / degraded), request
rate, p95 latency, error rate, CPU and memory per instance, and scenario buttons
(normal traffic, CPU spike, slow database, error burst) to induce load and faults.

## Offline self-healing simulation

For a demo without internet, `sim/` runs the real application, feature pipeline,
Isolation Forest and publisher, and replaces only AWS with local stand-ins: a round-robin
proxy for the load balancer, a process group for the Auto Scaling Group, and a local
channel for SNS and the responder.

```bash
docker compose up -d
python -m sim.run            # then open http://127.0.0.1:8080/
```

Wait for "Armed" (the detector learns normal behaviour first), press **Reset fleet**, run
**Normal traffic**, then **CPU spike**: the detector alerts and the responder scales the
group from 2 to 3. **Kill an instance** shows the group replacing it. The self-healing
loop is verified in this simulation and in tests; it was not run against a live fault on AWS.

## Running on AWS

```bash
python -m infra.manage up        # create the stack
python -m infra.manage status
python -m infra.manage down      # tear everything down (the S3 data bucket is kept)
python -m chaos.run_session --alb <alb-dns>     # abrupt faults with logged onsets
python -m chaos.gradual --alb <alb-dns>         # gradual faults
```

A nightly EventBridge rule scales the group to zero and stops the database as a backstop
for a forgotten teardown.

## Reproducing the results

```bash
python -m analysis.final_tables     # writes analysis/results/*.csv
```

## Team

| **Team** |
|---|
| **Shreya Shirsh**  |
| **Kartikey Chauhan**  |


