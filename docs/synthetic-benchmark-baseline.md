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

## Current local recheck (2026-11-30)

The same harness was run against the current local branch:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 12 --workers 4
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 12 of 12 returned HTTP 201 |
| Concurrent HTTP clients / Uvicorn workers | 4 / 1 |
| Load wall time | 5.123 s |
| Throughput | 2.34 runs/s |
| HTTP latency p50 / p95 / max | 1,426.40 / 2,007.31 / 2,007.31 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Resumed review stages | `intake`, `evidence`, `investigation-lanes`, `design`, `build`, `verify`, `review`, `gate`, `human` |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is one local synthetic smoke run, not a repeated capacity test. The timing is not a reliable performance trend and does not measure Postgres, multiple workers, live connectors, or hosted control-plane capacity. The simulated interruption returns HTTP 503, then the retry resumes the private checkpoint as attempt 2; the recovery harness does not kill the operating-system process.

## Two-process idempotency smoke (2026-11-30)

The new two-process runner harness was run locally against a shared temporary SQLite database:

```powershell
python backend/scripts/smoke_postgres_multiworker.py --sqlite
```

Two independent Uvicorn processes received the same published synthetic run request at the same time. One returned HTTP 201 and the other HTTP 409 while the run was active. Both processes observed the same durable run; the database contained one `workflow.started` event. The run stayed at human review, made zero model calls, and did not publish a reply or contact an external service.

This verifies the HTTP idempotency path across two local processes on SQLite. It does not establish Postgres behavior, general multi-worker API coordination, throughput, or production capacity. CI now runs the same harness against its Postgres service without `--sqlite`; that PostgreSQL-backed run has not yet been observed for this local branch revision.

## Independent multi-process workflow smoke (2026-12-02)

The two-process harness now also starts two different synthetic tickets at once, one request through each runner process, using a shared store. The local SQLite run returned HTTP 201 for both requests with distinct run IDs. Each process then read the other process's run and audit event. Both runs stopped at `awaiting_human`, with zero model calls and no publication. The existing same-idempotency-key case also continued to produce one shared run ID, one `workflow.started` event, and a 201/409 response pair.

This verifies concurrent independent-run visibility and persisted state across two local processes on shared SQLite only. CI invokes the expanded harness against PostgreSQL, but the PostgreSQL result for this branch revision still needs to be observed. This smoke does not establish broad API multi-worker safety, hosted capacity, live integrations, or production readiness.

## Cross-process human-decision race (2026-12-02)

The two-process harness now submits the same synthetic rejection through both runner processes at once. The local shared-SQLite smoke returned HTTP 200 from one worker and HTTP 409 from the other, stored exactly one `decision.rejected` event, and left `ticket_comment_published` false. The action is a rejection of synthetic data; it makes no external call. CI runs the same harness against PostgreSQL, but that result has not yet been observed for this local branch revision.

This verifies the API-level compare-and-set boundary for one human decision across two local runner processes on SQLite. It does not verify PostgreSQL on this branch, different conflicting decisions, role authorization in hosted mode, or full production multi-worker readiness.

## Current local recheck (2026-12-01)

After routing inbox launches through the immutable published workflow and adding the end-to-end approval/simulation test, the benchmark was rerun:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 12 --workers 4
```

| Setting | Observed value |
|---|---:|
| Published synthetic runs | 12 of 12 returned HTTP 201 |
| Concurrent HTTP clients / Uvicorn workers | 4 / 1 |
| Load wall time | 8.048 s |
| Throughput | 1.49 runs/s |
| HTTP latency p50 / p95 / max | 2,268.63 / 3,393.30 / 3,393.30 ms |
| Completed-run replay after app-server restart | Same run ID; one `workflow.started` event; HTTP 201 |
| Interrupted-run recovery | Injected HTTP 503; resumed after restart and lease expiry as attempt 2; HTTP 201 |
| Guardrails | 0 external ITSM, remote knowledge, or model calls; 0 public replies; human review required |

This is one local synthetic measurement and must not be treated as a capacity guarantee or compared as a performance trend with earlier runs. It uses one Uvicorn worker and SQLite; queue delay is included in HTTP latency and not measured separately. It does not establish PostgreSQL, multi-worker, hosted-control-plane, or live-provider capacity.

### Repeated current recheck (3 trials)

The same command and workload was run three times sequentially on the same local setup. All trials returned HTTP 201 for 12/12 runs, and each completed-run replay plus interrupted-run resume check passed. All reported zero external ITSM, remote knowledge, or model calls and zero public replies.

| Trial | Load wall time | Throughput | HTTP p50 | HTTP p95 |
|---|---:|---:|---:|---:|
| 1 | 8.340 s | 1.44 runs/s | 2,491.75 ms | 3,511.35 ms |
| 2 | 9.880 s | 1.22 runs/s | 3,074.11 ms | 3,911.29 ms |
| 3 | 9.240 s | 1.30 runs/s | 2,328.16 ms | 3,599.15 ms |
| Median | 9.240 s | 1.30 runs/s | 2,491.75 ms | 3,599.15 ms |
| Observed range | 8.340–9.880 s | 1.22–1.44 runs/s | 2,328.16–3,074.11 ms | 3,511.35–3,911.29 ms |

These are repeatable observations for this local synthetic workload, not a capacity limit or production SLO. The broad latency variation and uninstrumented queue delay remain visible limits; Postgres, multiple Uvicorn workers, live providers, and hosted routing still require separate controlled tests.

## Current local recheck (2026-12-02)

The same 12-request / 4-client benchmark was run three times sequentially on this Windows 11 build 26320 host with Python 3.12.7 and 20 logical CPUs. Every trial returned HTTP 201 for all 12 published synthetic runs. Each run also passed completed-run replay after server restart and interrupted-run checkpoint recovery. Every trial made zero external ITSM, remote knowledge, or model calls, published no reply, and left runs awaiting human review.

| Trial | Load wall time | Throughput | HTTP p50 | HTTP p95 | HTTP max |
|---|---:|---:|---:|---:|---:|
| 1 | 8.679 s | 1.38 runs/s | 2,324.03 ms | 4,075.79 ms | 4,075.79 ms |
| 2 | 8.484 s | 1.41 runs/s | 2,293.08 ms | 3,431.03 ms | 3,431.03 ms |
| 3 | 8.239 s | 1.46 runs/s | 2,301.87 ms | 3,443.73 ms | 3,443.73 ms |
| Median | 8.484 s | 1.41 runs/s | 2,301.87 ms | 3,443.73 ms | 3,443.73 ms |
| Observed range | 8.239–8.679 s | 1.38–1.46 runs/s | 2,293.08–2,324.03 ms | 3,431.03–4,075.79 ms | 3,431.03–4,075.79 ms |

These are synthetic single-process SQLite observations. Queue delay remains included in HTTP latency and is not instrumented separately. They do not measure Postgres, multiple Uvicorn workers, live ITSM/model providers, or hosted control-plane capacity, and must not be used as a production capacity or SLO claim.

## Repeated higher-volume local recheck (2026-12-02)

The current branch was exercised in three sequential trials, each with 64 concurrent synthetic requests and eight HTTP clients:

```powershell
python backend/scripts/benchmark_synthetic_runner.py --requests 64 --workers 8
```

| Trial | Load wall time | Throughput | HTTP p50 | HTTP p95 | HTTP max |
|---|---:|---:|---:|---:|---:|
| 1 | 42.575 s | 1.50 runs/s | 4,808.02 ms | 6,743.46 ms | 6,776.52 ms |
| 2 | 42.369 s | 1.51 runs/s | 5,404.28 ms | 6,285.80 ms | 6,293.51 ms |
| 3 | 43.155 s | 1.48 runs/s | 5,328.66 ms | 5,985.42 ms | 5,992.89 ms |
| Median | 42.575 s | 1.50 runs/s | 5,328.66 ms | 6,285.80 ms | 6,293.51 ms |
| Observed range | 42.369–43.155 s | 1.48–1.51 runs/s | 4,808.02–5,404.28 ms | 5,985.42–6,743.46 ms | 5,992.89–6,776.52 ms |

All three trials returned HTTP 201 for 64/64 requests. In every trial, completed-run replay after server restart returned the same run ID with one `workflow.started` event, and an interrupted run resumed from its durable checkpoint as attempt 2 after an injected HTTP 503. Each run used the real local HTTP runner against temporary SQLite and the deterministic demo provider; every trial made zero external ITSM, knowledge, or model calls, zero public replies, and kept human review required.

This is a repeated synthetic local measurement, not a production capacity test. It uses one Uvicorn worker and does not measure Postgres, multiple Uvicorn workers, live connectors/providers, hosted routing, or queue delay separately. The p95 near 6.3 seconds at this workload is a latency issue to investigate before scaling; it is not a capacity claim or production SLO.

## PostgreSQL multi-process CI measurement

The CI smoke harness also runs independent published synthetic workflows across two runner processes sharing the ephemeral PostgreSQL service. The current CI invocation uses 32 requests and eight HTTP clients. It records wall time, throughput, p50/p95/maximum request latency, HTTP status counts, and confirms each run stops at human review with zero model calls and zero public replies. The JSON summary is printed in the GitHub Actions log for the matching commit. The same harness supports a smaller local two-process check with `--sqlite`, but that is SQLite evidence and must not be presented as PostgreSQL performance.

Latest observed CI run: [run 47614338747](https://github.com/Younsko/support-workflow-studio/actions/runs/47614338747), commit `089c149`, recorded 32/32 HTTP 201 responses across two runner processes: 12.31 runs/s over 2.599 seconds, p50 641.59 ms, p95 801.31 ms, maximum 801.72 ms. All 32 synthetic runs remained at human review; the harness observed zero external model calls and zero public replies. This single GitHub-hosted run is a reproducible smoke measurement, not a capacity limit or SLO.

This CI measurement is a reproducible synthetic observation on a GitHub-hosted runner, not a maximum-concurrency search, production capacity guarantee, or SLO. Quote a measured value only alongside the matching Actions run and its runner configuration. It does not measure a live model, ITSM, knowledge service, customer network, hosted routing, or encrypted review relay.

## Node-event write reduction recheck (2026-12-02)

After the runner stopped persisting redundant initial `pending` events for every node, the same 64-request / 8-client benchmark was repeated three times. The final per-node result events and the explicit human-approval wait remain durable; the complete node status map remains in the run result. For the linear synthetic graph, this reduces lifecycle-event transactions from 18 to 11 per run.

| Trial | Load wall time | Throughput | HTTP p50 | HTTP p95 | HTTP max |
|---|---:|---:|---:|---:|---:|
| 1 | 36.029 s | 1.78 runs/s | 4,634.16 ms | 6,050.50 ms | 6,055.77 ms |
| 2 | 38.223 s | 1.67 runs/s | 4,898.01 ms | 5,870.80 ms | 5,873.46 ms |
| 3 | 33.511 s | 1.91 runs/s | 3,954.94 ms | 4,999.60 ms | 5,812.17 ms |
| Median | 36.029 s | 1.78 runs/s | 4,634.16 ms | 5,870.80 ms | 5,873.46 ms |
| Observed range | 33.511–38.223 s | 1.67–1.91 runs/s | 3,954.94–4,898.01 ms | 4,999.60–6,050.50 ms | 5,812.17–6,055.77 ms |

All three trials returned HTTP 201 for 64/64 requests and passed completed-run replay plus interrupted-run checkpoint recovery. Compared with the immediately preceding three-trial 64/8 batch, the observed median moved from 1.50 to 1.78 runs/s and p50 from 5,328.66 to 4,634.16 ms. This before/after comparison is indicative only: host load was not controlled, queue delay is not separated, and this still measures one local Uvicorn worker with SQLite and the deterministic demo provider. It does not establish a production capacity limit or SLO.

## Batched node-event persistence recheck (2026-12-02)

The runner now keeps both `running` and terminal node events in the timeline but writes the pair together in one lease-fenced database transaction. If a node fails, the same transaction stores its `running` and `failed` events; a standalone pending human-approval event remains durable. This reduces lifecycle-event transactions for the synthetic graph while preserving the ordered event history.

The same 64-request / 8-client benchmark was repeated three times on the same local setup:

| Trial | Throughput | HTTP p50 | HTTP p95 | HTTP result |
|---|---:|---:|---:|---:|
| 1 | 2.46 runs/s | 3,326.13 ms | 4,079.07 ms | 64/64 returned 201 |
| 2 | 2.20 runs/s | 3,169.87 ms | 5,563.67 ms | 64/64 returned 201 |
| 3 | 2.26 runs/s | 3,538.57 ms | 4,348.86 ms | 64/64 returned 201 |
| Median | 2.26 runs/s | 3,326.13 ms | 4,348.86 ms | 64/64 each trial |

The immediately preceding 64/8 batch measured 1.78 runs/s median, p50 4,634.16 ms, and p95 5,870.80 ms. The current measurements are better, but machine load was not controlled and the benchmark still uses one local Uvicorn worker, SQLite, synthetic tickets, and the deterministic demo provider. Recovery checks passed in each trial; there were no external calls or public replies. This is an indicative local comparison, not a production capacity result or SLO.
