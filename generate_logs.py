#!/usr/bin/env python3
"""
Generate realistic production logs with a cascading failure pattern.

Timeline:
  01:00 - 02:10  Normal healthy traffic
  02:11 - 02:14  fraud-engine: subtle GC pauses, latency creep
  02:15 - 02:22  fraud-engine: hard latency spikes, pool exhaustion errors
  02:19 - 02:28  payment-gateway: upstream timeouts, circuit breaker opens
  02:24 - 02:40  ledger-service: transaction state mismatches, reconciliation drift
  02:35 - 02:42  Peak degradation
  02:42 - 02:52  Gradual recovery
  02:52 - 03:00  Back to normal
"""

import random
import uuid
import os
from datetime import datetime, timedelta
from math import exp

random.seed(20250210)

OUT = "logs/production-2025-02-10.log"
START = datetime(2025, 2, 10, 1, 0, 0)
END   = datetime(2025, 2, 10, 3, 0, 0)
TPS   = 55 / 60  # ~55 requests/min baseline (~79k/day across services)

MERCHANTS = [f"merch_{i:04d}" for i in range(1, 101)]
CARD_NETS  = ["visa", "mastercard", "amex", "discover"]
PODS = {
    "payment-gateway": [
        f"payment-gateway-{d}-{s}"
        for d in ("7d4f8b", "a1e3c9", "5b2d6f")
        for s in ("xk2p", "mn9q", "zt4w")
    ],
    "fraud-engine": [
        f"fraud-engine-{d}-{s}"
        for d in ("3c8a1e", "9f2b7d")
        for s in ("ab3r", "jk8s", "vw2x")
    ],
    "ledger-service": [
        f"ledger-service-{d}-{s}"
        for d in ("6e1d4a", "b5f2c8")
        for s in ("pg5t", "hn7u", "ql9v")
    ],
}
REGIONS = ["us-east-1", "us-west-2"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def new_tid():
    return uuid.uuid4().hex[:24]


def poisson(lam):
    """Draw from Poisson(lam). Works correctly for lam < 1."""
    L, k, p = exp(-lam), 0, 1.0
    while True:
        k += 1
        p *= random.random()
        if p < L:
            return k - 1


def incident_phase(ts):
    """
    Returns (fraud_sev, gw_sev, ledger_sev) in [0.0, 1.0].
    Each service degrades and recovers on its own timeline.
    """
    def ramp(ts, t_start, t_peak, t_recover_start, t_recover_end):
        if ts < t_start:
            return 0.0
        if ts < t_peak:
            return (ts - t_start) / (t_peak - t_start)
        if ts < t_recover_start:
            return 1.0
        if ts < t_recover_end:
            return 1.0 - (ts - t_recover_start) / (t_recover_end - t_recover_start)
        return 0.0

    fraud_sev  = ramp(ts,
                      datetime(2025, 2, 10, 2, 11),
                      datetime(2025, 2, 10, 2, 35),
                      datetime(2025, 2, 10, 2, 42),
                      datetime(2025, 2, 10, 2, 52))

    gw_sev     = ramp(ts,
                      datetime(2025, 2, 10, 2, 19),
                      datetime(2025, 2, 10, 2, 37),
                      datetime(2025, 2, 10, 2, 44),
                      datetime(2025, 2, 10, 2, 54))

    ledger_sev = ramp(ts,
                      datetime(2025, 2, 10, 2, 24),
                      datetime(2025, 2, 10, 2, 40),
                      datetime(2025, 2, 10, 2, 47),
                      datetime(2025, 2, 10, 2, 57))

    return fraud_sev, gw_sev, ledger_sev


def fmt(ts, svc, level, pod, msg, **kv):
    region = random.choice(REGIONS)
    ms = ts.microsecond // 1000
    stamp = ts.strftime(f"%Y-%m-%dT%H:%M:%S.{ms:03d}Z")
    parts = [stamp, f"{level:<5}", f"[{svc}]", f"pod={pod}", f"region={region}", msg]
    line = "  ".join(parts)
    if kv:
        line += "  " + "  ".join(f"{k}={v}" for k, v in kv.items())
    return line


# ---------------------------------------------------------------------------
# Service log generators
# ---------------------------------------------------------------------------

def gen_fraud_engine(ts, sev):
    pod = random.choice(PODS["fraud-engine"])
    tid = new_tid()

    if random.random() < 0.78:
        # Core scoring path — this is where the incident manifests
        base_ms = random.uniform(18, 58)
        score   = round(random.uniform(0.01, 0.38), 4)

        # Precursor: GC pauses start before errors
        if 0.05 < sev < 0.35 and random.random() < sev * 0.25:
            gc_ms = random.randint(int(300 + sev * 600), int(600 + sev * 1800))
            heap  = round(75 + sev * 22, 1)
            yield fmt(ts - timedelta(milliseconds=random.randint(5, 40)),
                      "fraud-engine", "WARN", pod,
                      f"GC pause detected duration_ms={gc_ms} heap_used_pct={heap}")

        if sev > 0.30 and random.random() < sev * 0.62:
            # Hard failures: pool exhaustion / model timeout
            fail_ms = round(random.uniform(3100, 5400), 0)
            err = random.choice([
                f"connection_pool_exhausted: max_connections=200 active=200 waiting={random.randint(18, 94)}",
                "model_inference_timeout: ml-scoring-pool exhausted after 3000ms",
                f"redis_timeout: feature-store read exceeded 2000ms node=redis-{random.randint(1,3):02d}",
                "model_inference_timeout: gpu-worker-pool unresponsive",
            ])
            status = "504" if "timeout" in err else "503"
            yield fmt(ts, "fraud-engine", "ERROR", pod,
                      "POST /v1/fraud/score failed",
                      trace_id=tid, status=status,
                      latency_ms=f"{fail_ms:.0f}", error=f'"{err}"')

        elif sev > 0.05:
            # Slow but succeeds
            slow_ms = round(base_ms + sev * random.uniform(350, 2400), 1)
            level = "WARN" if slow_ms > 800 else "INFO"
            kv = dict(trace_id=tid, status="200", latency_ms=f"{slow_ms:.0f}",
                      fraud_score=str(score), threshold="0.85")
            if level == "WARN":
                kv["note"] = '"response_exceeds_200ms_sla"'
            yield fmt(ts, "fraud-engine", level, pod,
                      "POST /v1/fraud/score completed", **kv)

        else:
            yield fmt(ts, "fraud-engine", "INFO", pod,
                      "POST /v1/fraud/score completed",
                      trace_id=tid, status="200",
                      latency_ms=f"{base_ms:.0f}",
                      fraud_score=str(score), threshold="0.85")

        # Memory pressure — appears as sev climbs
        if sev > 0.50 and random.random() < sev * 0.08:
            mem = random.randint(int(2900 + sev * 700), int(3300 + sev * 700))
            yield fmt(ts + timedelta(milliseconds=random.randint(1, 10)),
                      "fraud-engine", "WARN", pod,
                      f"pod memory pressure memory_used_mb={mem} limit_mb=4096")
    else:
        ep = random.choice([
            "POST /v1/fraud/evaluate",
            "GET /v1/fraud/rules/reload",
            "POST /v1/fraud/feedback",
        ])
        yield fmt(ts, "fraud-engine", "INFO", pod,
                  f"{ep} completed",
                  trace_id=tid, status="200",
                  latency_ms=f"{random.uniform(5, 40):.1f}")


def gen_payment_gateway(ts, sev):
    pod      = random.choice(PODS["payment-gateway"])
    tid      = new_tid()
    merchant = random.choice(MERCHANTS)
    amt      = round(random.uniform(1.50, 4999.99), 2)
    card     = random.choice(CARD_NETS)

    if random.random() < 0.62:
        # charge / authorize — calls fraud-engine inline
        op       = random.choice(["POST /v1/payments/charge", "POST /v1/payments/authorize"])
        base_ms  = random.uniform(80, 190)

        if sev > 0.30 and random.random() < sev * 0.58:
            total_ms = round(base_ms + random.uniform(2800, 5300), 1)
            err = random.choice([
                "upstream_timeout: fraud-engine did not respond within 3000ms",
                "bad_gateway: fraud-engine returned 503",
                "upstream_timeout: fraud-engine circuit breaker OPEN",
                f"upstream_timeout: fraud-engine pod={random.choice(PODS['fraud-engine'])} unreachable",
            ])
            status = "504" if "timeout" in err else "502"
            yield fmt(ts, "payment-gateway", "ERROR", pod,
                      f"{op} failed",
                      trace_id=tid, merchant=merchant,
                      amount=str(amt), card_network=card,
                      status=status, latency_ms=f"{total_ms:.0f}",
                      error=f'"{err}"')

            # Circuit breaker state transitions
            if random.random() < sev * 0.45:
                failures = random.randint(10, 80)
                state    = "OPEN" if sev > 0.55 else "HALF_OPEN"
                yield fmt(ts + timedelta(milliseconds=random.randint(1, 12)),
                          "payment-gateway", "WARN", pod,
                          f"circuit_breaker state={state} service=fraud-engine "
                          f"failures={failures} threshold=10 "
                          f"next_probe={random.randint(5, 30)}s")

        elif sev > 0.05:
            total_ms = round(base_ms + sev * random.uniform(400, 2600), 1)
            level    = "WARN" if total_ms > 1200 else "INFO"
            kv = dict(trace_id=tid, merchant=merchant, amount=str(amt),
                      card_network=card, status="200", latency_ms=f"{total_ms:.0f}")
            if level == "WARN":
                kv["note"] = '"degraded_upstream_latency"'
            yield fmt(ts, "payment-gateway", level, pod,
                      f"{op} completed", **kv)
        else:
            yield fmt(ts, "payment-gateway", "INFO", pod,
                      f"{op} completed",
                      trace_id=tid, merchant=merchant,
                      amount=str(amt), card_network=card,
                      status="200", latency_ms=f"{base_ms:.0f}")
    else:
        ep = random.choice([
            "POST /v1/payments/refund",
            "POST /v1/payments/capture",
            "GET /v1/payments/{id}",
            "GET /v1/payments/status",
        ])
        yield fmt(ts, "payment-gateway", "INFO", pod,
                  f"{ep} completed",
                  trace_id=tid, merchant=merchant, amount=str(amt),
                  status="200", latency_ms=f"{random.uniform(30, 130):.1f}")


def gen_ledger(ts, sev):
    pod      = random.choice(PODS["ledger-service"])
    tid      = new_tid()
    merchant = random.choice(MERCHANTS)

    if random.random() < 0.58:
        base_ms = random.uniform(12, 55)

        if sev > 0.20 and random.random() < sev * 0.55:
            err = random.choice([
                "transaction_state_mismatch: expected=AUTHORIZED got=TIMEOUT",
                "idempotency_conflict: duplicate record with differing state",
                "write_failed: upstream txn not found in payment-gateway",
                "reconciliation_drift: payment_gateway.amount != ledger.amount",
                f"db_write_timeout: postgres pool saturated connections={random.randint(90, 100)}/100",
            ])
            yield fmt(ts, "ledger-service", "ERROR", pod,
                      "POST /v1/ledger/record failed",
                      trace_id=tid, merchant=merchant,
                      status="500",
                      latency_ms=f"{base_ms + sev * random.uniform(100, 500):.0f}",
                      error=f'"{err}"')
            if random.random() < 0.40:
                yield fmt(ts + timedelta(milliseconds=random.randint(2, 18)),
                          "ledger-service", "WARN", pod,
                          f"enqueuing for manual reconciliation "
                          f"trace_id={tid} merchant={merchant} "
                          f"queue_depth={random.randint(1, 45)}")
        elif sev > 0.05:
            lat = round(base_ms + sev * random.uniform(60, 350), 1)
            yield fmt(ts, "ledger-service", "WARN" if lat > 300 else "INFO", pod,
                      "POST /v1/ledger/record completed",
                      trace_id=tid, merchant=merchant,
                      status="200", latency_ms=f"{lat:.0f}",
                      **({"pending_reconciliations": str(random.randint(2, 30))} if lat > 300 else {}))
        else:
            yield fmt(ts, "ledger-service", "INFO", pod,
                      "POST /v1/ledger/record completed",
                      trace_id=tid, merchant=merchant,
                      status="200", latency_ms=f"{base_ms:.0f}")
    else:
        ep = random.choice([
            "POST /v1/ledger/reconcile",
            "GET /v1/ledger/balance/{merchant_id}",
            "GET /v1/ledger/entries",
        ])
        if ep == "POST /v1/ledger/reconcile" and sev > 0.45 and random.random() < 0.35:
            drift = random.randint(5, 40)
            yield fmt(ts, "ledger-service", "WARN", pod,
                      f"{ep} completed with drift",
                      trace_id=tid, merchant=merchant,
                      status="200",
                      latency_ms=f"{random.uniform(60, 200) + sev * 200:.0f}",
                      drift_count=str(drift),
                      note='"flagged_for_review"')
        else:
            yield fmt(ts, "ledger-service", "INFO", pod,
                      f"{ep} completed",
                      trace_id=tid, merchant=merchant,
                      status="200", latency_ms=f"{random.uniform(8, 50):.1f}")


def gen_infra(ts, fraud_sev):
    lines = []
    # k8s liveness probes — constant low-level noise
    for svc in PODS:
        if random.random() < 0.05:
            pod = random.choice(PODS[svc])
            lines.append(fmt(ts, svc, "DEBUG", pod,
                             "GET /healthz completed status=200 latency_ms=1"))
    # Connection pool stats
    for svc in PODS:
        if random.random() < 0.012:
            pod    = random.choice(PODS[svc])
            active = random.randint(5, 25) + int(fraud_sev * 55)
            idle   = max(0, random.randint(60, 120) - int(fraud_sev * 90))
            lines.append(fmt(ts, svc, "INFO", pod,
                             f"connection_pool stats active={active} idle={idle} max=200 "
                             f"wait_queue={random.randint(0, int(fraud_sev * 30))}"))
    # Datadog flush (every 10s)
    if ts.second % 10 == 0 and random.random() < 0.3:
        svc = random.choice(list(PODS.keys()))
        pod = random.choice(PODS[svc])
        lines.append(fmt(ts, svc, "INFO", pod,
                         f"datadog-agent metrics flushed series_count={random.randint(180, 310)}"))
    return lines


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    os.makedirs("logs", exist_ok=True)
    lines = []
    ts = START

    while ts < END:
        fraud_sev, gw_sev, ledger_sev = incident_phase(ts)

        # Request throughput dips slightly at peak (clients back off / errors returned fast)
        lam = TPS * max(0.55, 1.0 - max(fraud_sev, gw_sev) * 0.35)
        n   = poisson(lam)

        for _ in range(n):
            jitter = timedelta(milliseconds=random.randint(0, 999))
            evt    = ts + jitter

            # Service mix: payment-gateway dominant, fraud-engine secondary
            svc = random.choices(
                ["payment-gateway", "fraud-engine", "ledger-service"],
                weights=[48, 32 + fraud_sev * 12, 20 + ledger_sev * 8],
            )[0]

            if svc == "fraud-engine":
                lines.extend(gen_fraud_engine(evt, fraud_sev))
            elif svc == "payment-gateway":
                lines.extend(gen_payment_gateway(evt, gw_sev))
            else:
                lines.extend(gen_ledger(evt, ledger_sev))

        lines.extend(gen_infra(ts, fraud_sev))
        ts += timedelta(seconds=1)

    lines.sort(key=lambda l: l[:27])

    with open(OUT, "w") as f:
        f.write("\n".join(lines) + "\n")

    errors = sum(1 for l in lines if "  ERROR  " in l)
    warns  = sum(1 for l in lines if "  WARN   " in l or "  WARN  " in l)
    infos  = sum(1 for l in lines if "  INFO   " in l or "  INFO  " in l)
    debugs = sum(1 for l in lines if "  DEBUG  " in l)

    print(f"Wrote {len(lines):,} log lines → {OUT}")
    print(f"  DEBUG={debugs}  INFO={infos}  WARN={warns}  ERROR={errors}")


if __name__ == "__main__":
    main()
