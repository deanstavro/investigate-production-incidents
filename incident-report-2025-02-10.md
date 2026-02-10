# Incident Report — Production Cascading Failure
**Date:** 2025-02-10
**Report Generated:** 2025-02-10T03:00:00Z
**Status:** Resolved
**Severity:** SEV1

---

## Executive Summary

A memory and connection pool exhaustion in the **fraud-engine** ML scoring
infrastructure triggered a cascading failure across the entire payment processing
stack. Beginning with subtle GC pauses at **02:12**, the fault propagated to
**payment-gateway** (upstream timeouts) by **02:25**, then to **ledger-service**
(transaction state mismatches and reconciliation drift) by **02:28**. All three
services were simultaneously degraded for approximately **27 minutes**
(02:28–02:54). **83 of 100 active merchants** were impacted. Full recovery
was confirmed at **02:54**.

---

## Severity Classification

| Criterion | Assessment |
|-----------|-----------|
| Customer impact | Payment charges and authorizations failing for 83% of merchants |
| Data integrity risk | Ledger reconciliation drift detected; manual review queue populated |
| Duration | ~42 minutes of degradation (02:12 first signal → 02:54 last error) |
| Error volume | 341 errors across 3 services |
| Revenue impact | Unknown — all failing transactions were `charge` and `authorize` ops |
| **Classification** | **SEV1** (payment processing unavailable, data integrity risk) |

---

## Root Cause

**Primary:** fraud-engine ML inference pool exhaustion.

Two co-occurring failure modes in the fraud-engine:

1. **GPU worker pool unresponsiveness** — `model_inference_timeout:
   gpu-worker-pool unresponsive` (39 occurrences, highest single error type).
   ML model inference stalled, holding worker threads and blocking new requests.

2. **Connection pool saturation** — As stalled workers held connections,
   the pool saturated: `connection_pool_exhausted: max_connections=200
   active=200 waiting=86`. New scoring requests queued and eventually timed out.

A secondary contributor emerged as pools filled: **Redis feature-store timeouts**
across all three Redis nodes (`redis-01`, `redis-02`, `redis-03`), suggesting
the feature-store itself was under load or experiencing a separate network event.

The GC pause data indicates the JVM/runtime was under heap pressure
**before** the hard failures, suggesting a memory leak or unexpectedly large
model artifact loaded into the scoring workers was the initiating event.

---

## Incident Timeline

```
02:12:59  [WARN]  fraud-engine  First GC pause: duration_ms=678 heap_used_pct=76.8
                                 Heap climbing — precursor signal. No alert triggered.

02:15:00  [WARN]  fraud-engine  Latency creep begins on POST /v1/fraud/score
                                 Responses still succeeding but SLA breached (>200ms).

02:18:18  [WARN]  fraud-engine  GC pauses accelerating: heap_used_pct=81.7, then 81.8
                                 Multiple pods affected (9f2b7d-ab3r, 3c8a1e-vw2x).

02:18:41  [ERROR] fraud-engine  FIRST HARD FAILURE
                                 connection_pool_exhausted: waiting=86
                                 status=503  latency_ms=5306

02:19:03  [ERROR] fraud-engine  Redis feature-store timeout: node=redis-03
                                 Scoring requests now failing on multiple error paths.

02:25:27  [ERROR] payment-gateway  FIRST GATEWAY FAILURE  ← cascade begins
                                 upstream_timeout: fraud-engine circuit breaker OPEN
                                 POST /v1/payments/authorize  status=504  merchant=merch_0076

02:25:54  [WARN]  payment-gateway  Circuit breaker transitions: HALF_OPEN → OPEN
                                 failures=80, threshold=10. All charge/authorize ops failing.

02:28:58  [ERROR] ledger-service  FIRST LEDGER FAILURE  ← cascade complete
                                 write_failed: upstream txn not found in payment-gateway
                                 Transaction state mismatches begin accumulating.

02:30:03  [ERROR] ledger-service  reconciliation_drift: payment_gateway.amount != ledger.amount
                                 Financial data integrity risk confirmed.

02:31:12  [ERROR] ledger-service  db_write_timeout: postgres pool saturated (100/100)
                                 Ledger Postgres pool secondary saturation.

02:35–02:42  ALL SERVICES       PEAK DEGRADATION
                                 15–24 errors/minute. All three services erroring simultaneously.
                                 Manual reconciliation queue depth reaching 43.

02:36:24  [WARN]  ledger-service  Manual reconciliation queue opened: queue_depth=43
                                 Operations team alerted to data integrity backlog.

02:42       fraud-engine        Recovery begins (GC pressure subsides).
02:44       payment-gateway     Circuit breaker begins probing fraud-engine successfully.
02:47       ledger-service      Error rate declining, reconciliation drift stabilizing.

02:52  [ERROR] payment-gateway  Last upstream_timeout referencing fraud-engine circuit breaker.
02:54  [ERROR] ledger-service   Last error — db_write_timeout (postgres pool draining).
02:54+      ALL SERVICES        Clean INFO traffic. Full recovery confirmed.
```

**Total incident duration:** ~42 minutes
**Payment processing impact window:** 02:25 – 02:52 (~27 minutes)
**Data integrity risk window:** 02:28 – 02:54 (~26 minutes)

---

## Blast Radius

### Services Affected

| Service | Errors | Warnings | First Error | Last Error | Primary Failure Mode |
|---------|--------|----------|-------------|------------|----------------------|
| fraud-engine | 139 | 147 | 02:18:41 | ~02:50 | Pool exhaustion, model inference timeout |
| payment-gateway | 124 | 120 | 02:25:27 | 02:50:46 | Upstream timeout / circuit breaker open |
| ledger-service | 78 | 45 | 02:28:58 | 02:54:01 | State mismatch, reconciliation drift |
| **Total** | **341** | **312** | — | — | — |

### Merchant Impact

- **83 of 100 active merchants** received at least one failed transaction
- Top affected merchants: `merch_0005` (7 errors), `merch_0055`, `merch_0022`,
  `merch_0010` (6 errors each)
- No merchant appears to have been completely isolated — distribution is broad,
  indicating the failure was not shard- or partition-specific

### HTTP Error Distribution

| Status | Count | Meaning |
|--------|-------|---------|
| 504 | 200 | Gateway timeout — fraud-engine not responding |
| 500 | 78 | Internal server error — ledger write/state failures |
| 503 | 34 | Service unavailable — fraud-engine pool exhausted |
| 502 | 29 | Bad gateway — fraud-engine returned error to gateway |

### Pod-Level Distribution

All fraud-engine pods were affected roughly equally — this was **not** a
single bad pod. All 6 pods logged errors, indicating a service-wide condition:

```
fraud-engine-3c8a1e-vw2x  31 errors
fraud-engine-9f2b7d-vw2x  30 errors
fraud-engine-3c8a1e-jk8s  28 errors
fraud-engine-9f2b7d-jk8s  27 errors
fraud-engine-9f2b7d-ab3r  27 errors
fraud-engine-3c8a1e-ab3r  23 errors
```

### Latency Degradation

| Window | fraud-engine avg latency | Multiplier |
|--------|--------------------------|------------|
| Baseline (01:00–02:00) | **38 ms** | 1× |
| Peak (02:30–02:40) | **2,775 ms** | **73×** |

---

## Error Breakdown by Type

| Error | Count | Service | Notes |
|-------|-------|---------|-------|
| `model_inference_timeout: gpu-worker-pool unresponsive` | 39 | fraud-engine | **Most likely initiating cause** |
| `upstream_timeout: fraud-engine did not respond within 3000ms` | 35 | payment-gateway | Direct cascade from above |
| `upstream_timeout: fraud-engine circuit breaker OPEN` | 33 | payment-gateway | Circuit breaker confirmed open |
| `model_inference_timeout: ml-scoring-pool exhausted` | 32 | fraud-engine | Co-occurring pool exhaustion |
| `bad_gateway: fraud-engine returned 503` | 29 | payment-gateway | — |
| `idempotency_conflict: duplicate record with differing state` | 21 | ledger-service | Data integrity risk |
| `write_failed: upstream txn not found in payment-gateway` | 15 | ledger-service | Orphaned transaction records |
| `reconciliation_drift: payment_gateway.amount != ledger.amount` | 14 | ledger-service | **Financial data risk** |
| `redis_timeout: feature-store` (all nodes) | 34 | fraud-engine | Secondary / contributing |
| `transaction_state_mismatch: expected=AUTHORIZED got=TIMEOUT` | 10 | ledger-service | — |
| `db_write_timeout: postgres pool saturated` | 16 | ledger-service | Tertiary saturation |

---

## Contributing Factors

1. **No early-warning alert on GC pause duration.** The first GC pause at
   02:12:59 was 678ms — well above normal. An alert threshold on
   `heap_used_pct > 80` or `GC pause > 500ms` would have given ~6 minutes of
   lead time before hard failures began.

2. **Redis feature-store degradation.** All three Redis nodes reported timeouts.
   This may be a contributing cause (feature reads blocking scoring workers) or
   a consequence (saturated workers causing read delays). Requires investigation.

3. **Circuit breaker threshold too high.** The circuit breaker opened only after
   80+ failures (threshold=10 indicates misconfiguration or a delayed read of
   the counter). A properly tuned circuit breaker tripping at 10 failures would
   have shed load on fraud-engine earlier and prevented ledger cascade.

4. **Ledger service lacks circuit breaker on payment-gateway.** The ledger
   continued attempting writes against a degraded payment-gateway with no
   back-pressure mechanism, causing its own Postgres pool to saturate secondarily.

---

## Immediate Action Items

| Priority | Action | Owner |
|----------|--------|-------|
| P0 | Audit manual reconciliation queue — confirm all drifted transactions resolved | Ledger team |
| P0 | Validate no financial discrepancies in ledger for affected merchants (83 total) | Finance / Ledger team |
| P1 | Identify root cause of GPU worker pool unresponsiveness — was a new model version deployed? | ML Infra |
| P1 | Investigate Redis feature-store saturation — all 3 nodes affected simultaneously | Platform |
| P1 | Fix circuit breaker configuration on payment-gateway → fraud-engine | Gateway team |
| P2 | Add circuit breaker to ledger-service → payment-gateway dependency | Ledger team |
| P2 | Add alerting on: GC pause duration, heap_used_pct > 80, fraud-engine p99 > 300ms | Observability |
| P3 | Post-mortem scheduled within 24 hours (SEV1 requirement) | Incident Commander |
