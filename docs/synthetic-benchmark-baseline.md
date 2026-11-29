# Synthetic runner benchmark baseline

**Run date:** 2026-11-27
**Purpose:** Local baseline for concurrent synthetic published runs, completed-run idempotent replay, and an interrupted run resuming from a durable checkpoint after an app-server restart. This is not a production capacity claim.

## Measurement

Command:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 12 --workers 4
```

| Setting | Observed value |
|---|---:|
| Operating system | Windows 11, build 26320 |
| Python | 3.12.7 |
| Processor report | Intel64 Family 6 Model 154 Stepping 3, GenuineIntel |
| Logical CPU count | 20 |
| Runner database | Temporary local SQLite |
| Uvicorn workers | 1 |
| Concurrent HTTP clients | 4 |
| Published synthetic runs | 12 of 12 returned HTTP 201 |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event |
| Interrupted-run recovery | A simulated failure followed the durable `investigation-lanes` checkpoint; the lease was expired, app caches were cleared, and the same idempotency key resumed as attempt 2 |
| Resumed review state | Awaiting human review; no ticket publication; earlier `intake` and `investigation-lanes` stages were not duplicated |
| Current recovery trial | HTTP 503 injected interruption; HTTP 201 after resume; 1 workflow-start event for the resumed run |
Four repeat runs used the same command and settings; the fourth was run again on 2026-11-27 after the latest runner recovery change:

| Trial | Load wall time | Throughput | HTTP latency p50 | HTTP latency p95 | Replay latency |
|---|---:|---:|---:|---:|---:|
| 1 | 5.876 s | 2.04 runs/s | 1,549.31 ms | 2,222.70 ms | 824.40 ms |
| 2 | 3.726 s | 3.22 runs/s | 865.91 ms | 1,583.24 ms | 822.93 ms |
| 3 | 5.913 s | 2.03 runs/s | 1,762.00 ms | 2,254.38 ms | 863.82 ms |
| 4 | 5.752 s | 2.09 runs/s | 1,622.68 ms | 2,184.76 ms | 855.06 ms |
| Median | 5.814 s | 2.07 runs/s | 1,586.00 ms | 2,203.73 ms | 839.73 ms |
| Observed range | 3.726–5.913 s | 2.03–3.22 runs/s | 865.91–1,762.00 ms | 1,583.24–2,254.38 ms | 822.93–863.82 ms |
| Extended-harness verification (one run) | 5.391 s | 2.23 runs/s | 1,524.03 ms | 2,018.68 ms | 834.95 ms |

All four load trials returned HTTP 201 for 12/12 requests. Completed-run replay after each app-server restart returned the same run ID and retained one `workflow.started` event. The fourth run also resumed an interrupted synthetic run from attempt 2 after an injected HTTP 503, without duplicating its prior stages or publishing a ticket reply. The latency spread reflects uncontrolled local machine load; these measurements remain illustrative rather than a capacity guarantee.

All tickets came from the synthetic fixture with the deterministic demo provider. The run blocked any ITSM or configured remote-knowledge access; no external model call or public reply occurred. Every run stopped at human review.

## Small smoke run (2026-11-27)

After the four-trial baseline, a smaller non-comparable smoke run used:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 4 --workers 2
```

It returned HTTP 201 for 4/4 requests in 3.507 seconds (1.14 runs/s), with p50 latency 1,617.25 ms and p95 1,886.83 ms. Completed-run replay after restart and interrupted-run resume both passed. The same synthetic-only guardrails held: zero external ITSM, knowledge, or model calls; zero public replies; human review remained required. This small run checks that the recovery harness still executes; its different request/concurrency settings mean it must not be compared to, or folded into, the 12-request median above.

## Larger synthetic smoke run (2026-11-27)

After the repeat trials and smaller smoke run, a 20-request run used:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 20 --workers 4
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 20 of 20 returned HTTP 201 |
| Concurrent HTTP clients | 4 |
| Load wall time | 5.657 s |
| Throughput | 3.54 runs/s |
| HTTP latency p50 / p95 / max | 912.61 / 1,441.10 / 1,798.09 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Resumed stages | `intake`, `evidence`, `investigation-lanes`, `design`, `build`, `verify`, `review`, `gate`, `human`; prior stages were not duplicated |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is one additional synthetic smoke run, not a repeated benchmark. It is not statistically comparable to the earlier 12-request trials and does not establish throughput, capacity, or a production target. It ran on the same Windows/Python/single-Uvicorn/SQLite environment described above.

## Higher-concurrency smoke run (2026-11-27)

A one-off run exercised 40 synthetic requests with 8 concurrent HTTP clients:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 40 --workers 8
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 40 of 40 returned HTTP 201 |
| Concurrent HTTP clients | 8 |
| Load wall time | 10.705 s |
| Throughput | 3.74 runs/s |
| HTTP latency p50 / p95 / max | 1,879.84 / 3,572.85 / 3,574.83 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is a single-run local smoke measurement, not a repeated load test. It runs one Uvicorn worker against SQLite on one machine; its wall time includes queueing and persistence, and queue delay is not instrumented separately. It proves only that this 40-request synthetic batch completed with recovery checks under this local configuration. It does not establish a maximum safe concurrency, availability, multi-worker correctness, or hosted capacity.

## Current worktree recheck (2026-11-27)

The benchmark was rerun against the current worktree after the local connector-secret and setup changes:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 40 --workers 8
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 40 of 40 returned HTTP 201 |
| Concurrent HTTP clients | 8 |
| Uvicorn workers / runner database | 1 / temporary SQLite |
| Load wall time | 10.196 s |
| Throughput | 3.92 runs/s |
| HTTP latency p50 / p95 / max | 2,174.48 / 2,600.62 / 2,677.74 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is another one-off run and is not a repeated capacity test. It cannot be compared as a reliable performance improvement over the previous 40/8 run because machine load was uncontrolled. The same limitations apply: a single process, local SQLite, no separate queue-delay measurement, no live connectors, and no hosted control plane.

## Follow-up synthetic smoke run (2026-11-27)

After the workflow role-help copy update, the same harness completed another 12-request run with 4 concurrent HTTP clients:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 12 --workers 4
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 12 of 12 returned HTTP 201 |
| Concurrent HTTP clients / Uvicorn workers | 4 / 1 |
| Load wall time | 6.246 s |
| Throughput | 1.92 runs/s |
| HTTP latency p50 / p95 / max | 1,868.56 / 2,384.96 / 2,384.96 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is a single-run recovery and smoke check. It is not comparable to the earlier trials as a performance trend and does not establish capacity. It used synthetic tickets, the deterministic demo provider, one Uvicorn worker, and temporary SQLite; queue delay, Postgres, multiple workers, live integrations, and hosted control-plane load were not measured.

## Repeat check after the local demo launch fix (2026-11-27)

The same synthetic harness was run twice, sequentially, against the current worktree:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 12 --workers 4
```

| Trial | HTTP 201 runs | Load wall time | Throughput | HTTP latency p50 / p95 / max | Completed-run replay latency |
|---|---:|---:|---:|---:|---:|
| 1 | 12/12 | 3.428 s | 3.50 runs/s | 844.53 / 1,318.24 / 1,318.24 ms | 381.22 ms |
| 2 | 12/12 | 5.436 s | 2.21 runs/s | 1,611.72 / 2,043.05 / 2,043.05 ms | 895.62 ms |

Both trials replayed the completed run with the same run ID and one `workflow.started` event, then resumed an interrupted run from attempt 2 after the injected HTTP 503. Each run reached human review. The harness reported zero external ITSM, remote knowledge, model, or public-reply calls. These sequential measurements show material local timing variation; they are not a stable performance estimate or capacity claim. They use one Uvicorn worker and temporary SQLite and do not verify Postgres, multiple workers, a live provider, or a hosted control plane.

## Limits

The repeated 12-run trials and one-off smoke runs were uncontrolled and used one local machine; their variation shows local background load affects results. The recovery harness restarts the Uvicorn app server and clears the case, run, and lock caches while keeping the Python interpreter and temporary SQLite files. The active-run case injects an application-level failure immediately after a durable checkpoint and expires its worker lease before retry; it does not kill the operating-system process. Neither path measures Postgres, multiple server processes, multiple hosts, a hosted control plane, or a live connector/provider. HTTP latency includes time waiting for the single event loop and SQLite writes; queue delay is not measured separately. These small synthetic runs do not establish a capacity target or scale claim. Repeat the recovery and load measurements under controlled machine load, add Postgres and multi-worker runs, measure queue delay, and report the environment and repeated-run variation before using this as a release benchmark.

The harness is [benchmark_synthetic_runner.py](../backend/scripts/benchmark_synthetic_runner.py). Its tests are in [test_benchmark_synthetic_runner.py](../backend/tests/test_benchmark_synthetic_runner.py).

## Current worktree smoke check (2026-11-28)

After the durable OIDC callback and runner-session updates, the same 12-request / 4-client synthetic command completed on this worktree:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 12 --workers 4
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 12 of 12 returned HTTP 201 |
| Concurrent HTTP clients / Uvicorn workers | 4 / 1 |
| Load wall time | 5.668 s |
| Throughput | 2.12 runs/s |
| HTTP latency p50 / p95 / max | 1,586.90 / 2,082.60 / 2,082.60 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Resumed review stages | `intake`, `evidence`, `investigation-lanes`, `design`, `build`, `verify`, `review`, `gate`, `human` |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is one local synthetic smoke run, not a repeated capacity test. It uses one Uvicorn worker and temporary SQLite; it does not measure Postgres, multiple workers, live connectors, or hosted control-plane capacity. Its timing is not a reliable performance trend against earlier runs.
