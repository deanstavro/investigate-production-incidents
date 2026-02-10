# Runbook: fraud-engine Pool Exhaustion & Payment Cascade
**Runbook ID:** RB-FRAUD-001
**Last Updated:** 2025-02-10
**Derived From:** Incident 2025-02-10 (SEV1)
**Owners:** ML Infra, Gateway team, Ledger team
**PagerDuty Service:** fraud-engine, payment-gateway

---

## Overview

This runbook covers cascading failures initiated by fraud-engine ML inference
pool exhaustion. The pattern follows a predictable three-stage cascade:

```
fraud-engine degradation
    → payment-gateway upstream timeouts (charge/authorize ops fail)
        → ledger-service reconciliation drift (financial data integrity risk)
```

Left unmitigated, this pattern takes approximately 6–10 minutes per stage to
propagate. Total blast radius: all active merchants, all card payment operations.

**This is a potential SEV1.** Assume data integrity risk is present whenever
ledger-service errors appear downstream of this pattern.

---

## Severity Decision Tree

```
fraud-engine p99 latency > 500ms?
├── NO  → Monitor. Set 15-min check-in. Not this runbook.
└── YES → Are payment-gateway errors increasing?
          ├── NO  → SEV2. fraud-engine degraded but contained.
          │         Start at Step 3 (Diagnose fraud-engine).
          └── YES → Are ledger-service errors present?
                    ├── NO  → SEV1. Cascade in progress.
                    │         Page ledger team lead immediately.
                    │         Start at Step 1 (Immediate Actions).
                    └── YES → SEV1. Full cascade confirmed.
                              Page: IC, fraud-engine lead, ledger lead, finance on-call.
                              Start at Step 1.
```

---

## Roles & Escalation

| Role | Responsibility | Escalation Path |
|------|---------------|-----------------|
| Incident Commander (IC) | Coordinates response, owns comms | Page eng-director if >20min no progress |
| fraud-engine on-call | Diagnoses and remediates scoring service | — |
| Gateway on-call | Manages circuit breaker, payment-gateway health | — |
| Ledger on-call | Monitors and remediates reconciliation drift | — |
| Finance on-call | Authorizes ledger freezes, validates financials | Required if drift > 0 records |
| ML Infra on-call | Model rollback, GPU worker pool restart | Page if inference pool unresponsive |

---

## Step 1 — Immediate Actions (First 5 Minutes)

Work these in parallel across roles. Do not wait for diagnosis to complete.

### 1.1 — Acknowledge and establish comms

- [ ] Acknowledge PagerDuty alert
- [ ] Open incident channel: `#inc-YYYYMMDD-fraud-cascade`
- [ ] Assign IC if not auto-assigned
- [ ] Post initial status to `#incidents`: "Investigating fraud-engine degradation. Payment processing may be impacted. Updates every 10 min."

### 1.2 — Assess live blast radius (IC / Gateway on-call)

```bash
# Error rate across services — last 10 minutes
kubectl logs -l app=payment-gateway --since=10m | grep "ERROR" | wc -l
kubectl logs -l app=fraud-engine --since=10m | grep "ERROR" | wc -l
kubectl logs -l app=ledger-service --since=10m | grep "ERROR" | wc -l

# Circuit breaker state
kubectl logs -l app=payment-gateway --since=5m | grep "circuit_breaker"
```

- [ ] If ledger errors are present → page Finance on-call immediately
- [ ] Record error counts and timestamp in incident channel

### 1.3 — Enable fraud-engine degraded mode (Gateway on-call)

If fraud-engine is unresponsive and payment failures are accumulating, switch
payment-gateway to degraded-mode scoring (passes transactions without fraud
scores, logs for async review):

```bash
# Set degraded mode flag — bypasses fraud-engine dependency
kubectl set env deployment/payment-gateway FRAUD_ENGINE_REQUIRED=false

# Confirm rollout
kubectl rollout status deployment/payment-gateway
```

> **Warning:** This allows transactions without fraud scoring. Only use during
> active payment outage. Requires Finance on-call approval if incident duration
> exceeds 15 minutes.

- [ ] Confirm payment-gateway error rate drops after flag set
- [ ] Log time degraded mode was activated in incident channel

### 1.4 — Freeze ledger writes if drift is confirmed (Ledger on-call)

If `reconciliation_drift` or `idempotency_conflict` errors appear in
ledger-service logs:

```bash
# Check current reconciliation queue depth
kubectl logs -l app=ledger-service --since=5m | grep "manual reconciliation" | \
  grep -oP 'queue_depth=\K[0-9]+' | sort -n | tail -1

# If queue_depth > 10, enable write-hold mode
kubectl set env deployment/ledger-service WRITE_HOLD_MODE=true
```

> **Write-hold mode** queues new ledger writes without committing them to
> Postgres. Transactions will complete from the customer's perspective but
> ledger commits are deferred. Finance on-call must approve this step.

- [ ] Record queue depth at time of hold activation
- [ ] Page Finance on-call with queue depth and start time

---

## Step 2 — Detection & Confirmation

### 2.1 — Confirm this is fraud-engine pool exhaustion (not a different failure mode)

Check for the canonical error signatures in this order:

```bash
# 1. GC pressure — present if this is memory/heap-driven
kubectl logs -l app=fraud-engine --since=30m | grep "GC pause"
# Expected: duration_ms > 500, heap_used_pct > 75

# 2. Pool exhaustion
kubectl logs -l app=fraud-engine --since=30m | grep "connection_pool_exhausted"
# Expected: active=200 waiting=N (N > 0 confirms pool is full)

# 3. Model inference timeouts
kubectl logs -l app=fraud-engine --since=30m | grep "model_inference_timeout"
# Expected: either gpu-worker-pool or ml-scoring-pool

# 4. Redis feature-store timeouts (secondary signal)
kubectl logs -l app=fraud-engine --since=30m | grep "redis_timeout"
```

**Confirmed fraud-engine pool exhaustion if:** GC pauses + pool exhaustion +
model inference timeouts are all present. Proceed to Step 3.

**If only Redis timeouts, no GC/pool errors:** See runbook RB-REDIS-001.
This runbook does not apply.

**If only payment-gateway errors, fraud-engine looks healthy:** The circuit
breaker may be stuck open. See Step 5.3.

### 2.2 — Determine scope: single pod or service-wide?

```bash
# Error distribution by pod
kubectl logs -l app=fraud-engine --since=30m | grep "ERROR" | \
  grep -oP 'pod=\K\S+' | sort | uniq -c | sort -rn
```

- **Errors concentrated on 1–2 pods:** Cordon and restart those pods (Step 4.1).
  Likely a single bad worker or model shard.
- **Errors distributed across all pods:** Service-wide condition. Likely a shared
  resource (model artifact, Redis, GPU pool). Proceed to Step 3.

### 2.3 — Check for a recent model deployment

```bash
# Was a new model version deployed in the last 2 hours?
kubectl rollout history deployment/fraud-engine | head -5

# Check model version currently loaded
kubectl exec -it $(kubectl get pod -l app=fraud-engine -o name | head -1) -- \
  curl -s localhost:8080/v1/fraud/model/info | jq '.version, .loaded_at'
```

- [ ] If a new model was deployed in the past 2 hours → **model rollback is the
      primary remediation path**. Go to Step 4.3.
- [ ] If no recent deployment → proceed through Steps 3–4 in order.

---

## Step 3 — Diagnose fraud-engine

### 3.1 — Check heap and GC metrics

```bash
# Live JVM heap across all pods
for pod in $(kubectl get pods -l app=fraud-engine -o name); do
  echo "--- $pod ---"
  kubectl exec $pod -- curl -s localhost:9090/metrics | grep -E "heap_used|gc_pause"
done

# Or via Datadog — check dashboard: fraud-engine / JVM Memory
```

**Thresholds:**

| Metric | Healthy | Degraded | Critical |
|--------|---------|----------|----------|
| `heap_used_pct` | < 70% | 70–85% | > 85% |
| GC pause duration | < 200ms | 200–500ms | > 500ms |
| GC frequency | < 1/min | 1–5/min | > 5/min |

### 3.2 — Check GPU / ML worker pool health

```bash
# Worker pool utilization
kubectl exec -it $(kubectl get pod -l app=fraud-engine -o name | head -1) -- \
  curl -s localhost:8080/v1/internal/pool/stats | jq '.'
# Look for: active, idle, waiting, stalled counts

# GPU utilization (if applicable)
kubectl exec -it $(kubectl get pod -l app=fraud-engine -o name | head -1) -- \
  nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv
```

- [ ] If `stalled > 0`: workers are hung. Force pool drain → Step 4.2.
- [ ] If GPU memory > 95%: OOM condition, likely bad model artifact. → Step 4.3.

### 3.3 — Check Redis feature-store reachability

```bash
# Test Redis nodes directly
for node in redis-01 redis-02 redis-03; do
  echo -n "$node: "
  kubectl exec -it $(kubectl get pod -l app=fraud-engine -o name | head -1) -- \
    redis-cli -h $node ping
done

# Check Redis memory
for node in redis-01 redis-02 redis-03; do
  echo "--- $node ---"
  redis-cli -h $node info memory | grep used_memory_human
done
```

- [ ] If Redis nodes are unreachable → escalate to Platform team (RB-REDIS-001).
- [ ] If Redis responds but is slow → check `used_memory_human` against `maxmemory`.
      Eviction pressure can cause slowdowns that block scoring workers.

### 3.4 — Check connection pool saturation in real-time

```bash
# Live pool state
kubectl logs -l app=fraud-engine --since=2m | grep "connection_pool" | tail -20

# Postgres connections from ledger-service (secondary saturation check)
kubectl exec -it $(kubectl get pod -l app=ledger-service -o name | head -1) -- \
  psql $DATABASE_URL -c "SELECT count(*), state FROM pg_stat_activity GROUP BY state;"
```

---

## Step 4 — Remediation

Work through these options in order. Stop when error rate returns to baseline.

### 4.1 — Restart affected pods (try first; low risk)

Effective when errors are concentrated on 1–2 pods (Step 2.2 showed skewed distribution).

```bash
# Identify highest-error pods from logs, then delete to trigger restart
kubectl delete pod fraud-engine-<deployment-hash>-<pod-id>

# Watch replacement come up healthy
kubectl get pods -l app=fraud-engine -w

# Confirm new pod is serving requests
kubectl logs fraud-engine-<new-pod-id> --since=2m | grep "INFO" | head -10
```

- [ ] Wait 2 minutes after restart
- [ ] Re-check error rates
- [ ] If no improvement → proceed to 4.2

### 4.2 — Force worker pool drain and restart (medium risk)

Clears stalled workers. Causes a ~30–60 second scoring gap (transactions will
fall through to degraded mode if 1.3 was completed).

```bash
# Trigger graceful pool drain
kubectl exec -it $(kubectl get pod -l app=fraud-engine -o name | head -1) -- \
  curl -s -X POST localhost:8080/v1/internal/pool/drain

# Wait for drain acknowledgement, then rolling restart
kubectl rollout restart deployment/fraud-engine

# Monitor rollout
kubectl rollout status deployment/fraud-engine --timeout=3m
```

- [ ] Confirm rollout completes without errors
- [ ] Check pool stats post-restart (Step 3.2)
- [ ] If pool immediately re-saturates after restart → root cause is active load,
      not a stale state. Proceed to 4.3 or 4.4.

### 4.3 — Roll back model to last known-good version (medium risk, highest impact)

Use when a recent model deployment is confirmed (Step 2.3) or when pool
re-saturates immediately after restart.

```bash
# List available model versions
kubectl exec -it $(kubectl get pod -l app=fraud-engine -o name | head -1) -- \
  curl -s localhost:8080/v1/fraud/model/versions | jq '.[].version'

# Roll back deployment to previous revision
kubectl rollout undo deployment/fraud-engine

# Or pin to a specific image tag
kubectl set image deployment/fraud-engine \
  fraud-engine=gcr.io/fintech-prod/fraud-engine:<last-good-tag>

kubectl rollout status deployment/fraud-engine --timeout=5m
```

- [ ] After rollout, watch for GC pauses to subside (heap_used_pct should drop
      below 70% within 3–5 minutes)
- [ ] Confirm fraud_score responses returning on POST /v1/fraud/score
- [ ] Notify ML Infra team of rollback — they own the model artifact investigation

### 4.4 — Scale out fraud-engine (last resort, buys time)

Adds capacity while root cause is being investigated. Does not fix the
underlying issue but reduces per-pod load.

```bash
# Current replica count
kubectl get deployment fraud-engine -o jsonpath='{.spec.replicas}'

# Scale up (double replicas)
kubectl scale deployment fraud-engine --replicas=<current * 2>

# Watch new pods come up
kubectl get pods -l app=fraud-engine -w
```

> **Note:** If the issue is a bad model artifact, scaling out will load the
> same bad artifact onto new pods and may not help. Only use this if model
> rollback (4.3) is not possible or is delayed.

---

## Step 5 — Address Downstream Cascade

Run these in parallel with Step 4.

### 5.1 — Manage payment-gateway circuit breaker

The circuit breaker will remain OPEN until fraud-engine is confirmed healthy.
Do not manually reset it until Step 4 remediation is confirmed successful.

```bash
# Check current circuit breaker state
kubectl logs -l app=payment-gateway --since=5m | grep "circuit_breaker" | tail -5

# Once fraud-engine is healthy, force circuit breaker probe cycle
kubectl exec -it $(kubectl get pod -l app=payment-gateway -o name | head -1) -- \
  curl -s -X POST localhost:8080/v1/internal/circuit-breaker/fraud-engine/probe

# Confirm transition back to CLOSED
kubectl logs -l app=payment-gateway --since=2m | grep "circuit_breaker"
# Expected: state=CLOSED
```

- [ ] Once circuit breaker shows CLOSED, revert degraded-mode flag (if set in 1.3):

```bash
kubectl set env deployment/payment-gateway FRAUD_ENGINE_REQUIRED=true
kubectl rollout status deployment/payment-gateway
```

### 5.2 — Clear ledger write-hold and drain reconciliation queue

Only perform after fraud-engine and payment-gateway are confirmed healthy.

```bash
# Check queue depth before releasing hold
kubectl logs -l app=ledger-service --since=5m | grep "queue_depth" | tail -5

# Release write-hold
kubectl set env deployment/ledger-service WRITE_HOLD_MODE=false

# Trigger reconciliation queue drain (processes deferred writes)
kubectl exec -it $(kubectl get pod -l app=ledger-service -o name | head -1) -- \
  curl -s -X POST localhost:8080/v1/ledger/reconcile/drain

# Monitor drain progress
kubectl logs -l app=ledger-service -f | grep -E "reconcil|queue_depth"
```

- [ ] Wait for `queue_depth=0` in logs before declaring ledger healthy
- [ ] Notify Finance on-call: reconciliation drain in progress, provide ETA

### 5.3 — Verify Postgres pool recovery on ledger-service

```bash
# Check connection count normalizing
kubectl exec -it $(kubectl get pod -l app=ledger-service -o name | head -1) -- \
  psql $DATABASE_URL -c \
  "SELECT count(*), state FROM pg_stat_activity WHERE application_name='ledger-service' GROUP BY state;"

# Healthy state: active < 20, idle < 80, no waiting
```

---

## Step 6 — Verify Full Recovery

Do not close the incident until all of the following are confirmed:

### 6.1 — fraud-engine health checks

```bash
# p99 latency should be back to baseline (~38ms)
kubectl logs -l app=fraud-engine --since=5m | \
  grep "POST /v1/fraud/score completed" | \
  grep -oP 'latency_ms=\K[0-9.]+' | \
  awk '{sum+=$1; n++} END {printf "avg: %.0fms over %d samples\n", sum/n, n}'

# Zero errors in last 5 minutes
kubectl logs -l app=fraud-engine --since=5m | grep "ERROR" | wc -l
# Expected: 0

# Heap pressure resolved
kubectl logs -l app=fraud-engine --since=5m | grep "GC pause"
# Expected: no output
```

### 6.2 — payment-gateway health checks

```bash
# Zero errors in last 5 minutes
kubectl logs -l app=payment-gateway --since=5m | grep "ERROR" | wc -l
# Expected: 0

# Circuit breaker closed
kubectl logs -l app=payment-gateway --since=5m | grep "circuit_breaker"
# Expected: state=CLOSED or no output

# Charges and authorizes succeeding
kubectl logs -l app=payment-gateway --since=5m | \
  grep -E "charge|authorize" | grep "status=200" | wc -l
```

### 6.3 — ledger-service health checks

```bash
# Zero errors in last 5 minutes
kubectl logs -l app=ledger-service --since=5m | grep "ERROR" | wc -l
# Expected: 0

# Reconciliation queue empty
kubectl logs -l app=ledger-service --since=5m | grep "queue_depth"
# Expected: queue_depth=0 or no output

# No drift warnings
kubectl logs -l app=ledger-service --since=5m | grep "drift"
# Expected: no output
```

### 6.4 — Financial validation (required before incident close)

- [ ] Finance on-call confirms reconciliation queue fully drained
- [ ] Finance on-call confirms no unresolved `reconciliation_drift` records
- [ ] Finance on-call confirms `idempotency_conflict` records reviewed
- [ ] Sign-off logged in incident channel

---

## Step 7 — Post-Incident

### 7.1 — Immediate (before closing incident)

- [ ] Revert all temporary flags:
  - `FRAUD_ENGINE_REQUIRED=true` on payment-gateway
  - `WRITE_HOLD_MODE=false` on ledger-service
- [ ] Confirm Datadog monitors are no longer alerting
- [ ] Post all-clear to `#incidents` with full timeline summary
- [ ] Close PagerDuty incident

### 7.2 — Within 24 hours (SEV1 requirement)

- [ ] Schedule blameless post-mortem — required within 24h for SEV1/SEV2
- [ ] Preserve logs: copy relevant log window to incident archive
- [ ] File action items in Jira with owners:
  - ML Infra: investigate model artifact that caused heap pressure
  - Gateway team: audit circuit breaker threshold configuration
  - Ledger team: implement circuit breaker on payment-gateway dependency
  - Observability: add alerts for GC pause > 500ms and heap_used_pct > 80%

### 7.3 — Post-mortem template reference

Follow the blameless post-mortem format. Sections required:

1. **Summary** — What happened, customer impact, duration
2. **Timeline** — Chronological events with timestamps
3. **Root cause** — What actually failed (not who)
4. **Contributing factors** — System conditions that made the failure worse
5. **What went well** — Detection, response, or tools that helped
6. **What went poorly** — Gaps in detection, response, or process
7. **Action items** — Specific, assigned, time-bound follow-ups

---

## Appendix: Key Log Signatures

### Early warning (do not ignore)

```
WARN  [fraud-engine]  GC pause detected duration_ms=<N> heap_used_pct=<N>
WARN  [fraud-engine]  POST /v1/fraud/score completed ... note="response_exceeds_200ms_sla"
WARN  [fraud-engine]  pod memory pressure memory_used_mb=<N> limit_mb=4096
```

### Confirmed fraud-engine failure

```
ERROR [fraud-engine]  POST /v1/fraud/score failed ... error="connection_pool_exhausted: ..."
ERROR [fraud-engine]  POST /v1/fraud/score failed ... error="model_inference_timeout: ..."
ERROR [fraud-engine]  POST /v1/fraud/score failed ... error="redis_timeout: feature-store ..."
```

### Cascade to payment-gateway

```
ERROR [payment-gateway]  POST /v1/payments/charge failed  ... error="upstream_timeout: fraud-engine ..."
ERROR [payment-gateway]  POST /v1/payments/authorize failed ... status=502
WARN  [payment-gateway]  circuit_breaker state=OPEN service=fraud-engine
```

### Cascade to ledger-service

```
ERROR [ledger-service]  POST /v1/ledger/record failed ... error="write_failed: upstream txn not found ..."
ERROR [ledger-service]  POST /v1/ledger/record failed ... error="reconciliation_drift: ..."
ERROR [ledger-service]  POST /v1/ledger/record failed ... error="idempotency_conflict: ..."
WARN  [ledger-service]  enqueuing for manual reconciliation ... queue_depth=<N>
```

### Recovery signals

```
INFO  [fraud-engine]  POST /v1/fraud/score completed  latency_ms=<40-60>  (back to baseline)
WARN  [payment-gateway]  circuit_breaker state=CLOSED service=fraud-engine
INFO  [ledger-service]  POST /v1/ledger/reconcile/drain completed queue_depth=0
```

---

## Appendix: Rollback Procedures

### Rollback: payment-gateway degraded mode

```bash
kubectl set env deployment/payment-gateway FRAUD_ENGINE_REQUIRED=true
kubectl rollout status deployment/payment-gateway
```

**Effect:** Transactions will again be blocked if fraud-engine is unhealthy.
Only revert this once fraud-engine is confirmed healthy (Step 6.1).

### Rollback: ledger write-hold

```bash
kubectl set env deployment/ledger-service WRITE_HOLD_MODE=false
kubectl exec -it $(kubectl get pod -l app=ledger-service -o name | head -1) -- \
  curl -X POST localhost:8080/v1/ledger/reconcile/drain
```

**Effect:** Deferred writes flush to Postgres. Monitor for Postgres pool
saturation during drain (Step 5.3). If pool saturates, re-enable hold and
drain more slowly via `RECONCILE_DRAIN_RATE_PER_SEC` env var.

### Rollback: fraud-engine model version

```bash
# Undo the most recent rollout
kubectl rollout undo deployment/fraud-engine

# Verify previous revision is active
kubectl rollout history deployment/fraud-engine
kubectl rollout status deployment/fraud-engine
```

**Effect:** Re-loads the previous model artifact. Takes 2–3 minutes for all
pods to cycle. Monitor heap_used_pct — should drop below 70% within 5 minutes
if a bad model was the cause.

### Rollback: fraud-engine scale-out

```bash
# Return to original replica count (replace N with original value)
kubectl scale deployment fraud-engine --replicas=<N>
```

Only perform after root cause is resolved and load has returned to baseline.

---

*RB-FRAUD-001 — Derived from incident 2025-02-10. Review after any future
fraud-engine pool exhaustion events to keep commands and thresholds current.*
