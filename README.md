# Copper Basin — Idempotent Ingest & Golden Member Service

A tenant-isolated FastAPI service that ingests paginated member exports and recent claims into golden member records, merges updates by event time, and serves lookup, search, and care-manager priority APIs.

## Quick Start

### Local
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# Copy members_page_1.json..3.json and recent_claims.json into ./data/
uvicorn app.main:app --reload --port 8000
```

### Docker
```bash
docker build -t copper-basin-service .
docker run -p 8000:8000 copper-basin-service
```

### Tests
```bash
pytest -v
```

## Key Endpoints
- `GET /` — Minimal HTML status view (ingest counts & recent runs)
- `GET /health` & `GET /ready` — Liveness and readiness probes
- `POST /v1/ingest/members` — Idempotent member snapshot ingestion (`X-Tenant-ID` header)
- `POST /v1/ingest/claims` — Idempotent claims ingestion (`X-Tenant-ID` header)
- `GET /v1/members/{member_key}` — Golden member lookup
- `GET /v1/members?q=&care_manager=&enrollment_status=&gap=` — Search & filter
- `GET /v1/care-managers/{care_manager}/priority` — Ranked outreach list
- `GET /v1/status` — JSON ingest status

## Assumptions
- **Tenant Isolation:** Modeled via `tenant_id` on all tables and composite primary keys `(tenant_id, member_key)` / `(tenant_id, claim_hash)`. Defaults to `copper-basin` when `X-Tenant-ID` is omitted for easy testing.
- **Event-Time Merge:** Member snapshots use `snapshot_date` as event time; older snapshots never overwrite newer ones. Claims with `note == "closes_gap"` and `service_date >= snapshot_date` close the matching open gap regardless of file arrival order.
- **PHI-Free Logs:** Structured JSON logs emit only `tenant_id`, source name, and record counts—never names, phones, or birth years.

## Data Issues Found
1. **Suspected Duplicate Members (Nickname + Distinct `member_key`):**
   - `SYN-M-843302` (Pat Prewitt) & `SYN-M-043089` (Patricia Prewitt) — same DOB year, sex, phone, risk score, `last_contact_at`; different care managers.
   - `SYN-M-257981` (Paco Zamora) & `SYN-M-517543` (Francisco Zamora) — same DOB year, sex, phone, care manager, risk score; different `open_gaps`.
   - `SYN-M-551918` (Bob Yarbrough) & `SYN-M-265094` (Robert Yarbrough) — same DOB year, sex, phone, care manager, risk score; conflicting `contact_prefs` (both `do_not_contact: true`).
2. **Deceased Members with Open Gaps:** `SYN-M-389286`, `SYN-M-009875`, `SYN-M-410556` are `deceased` yet list open gaps; excluded from priority outreach.
3. **Contradictory `contact_prefs`:** Several records have `do_not_contact: true` alongside `phone: true`/`sms: true`. Treated `do_not_contact: true` as a hard exclusion.
4. **Pending Enrollment:** 4 members are `pending` (`SYN-M-309325`, `SYN-M-616680`, `SYN-M-288358`, `SYN-M-326683`); excluded from active outreach.
5. **Sex/Measure Mismatch:** Several `sex: "M"` members list `BCS-E` (Breast Cancer Screening) in `open_gaps`.
6. **Post-Snapshot Gap Closures:** 4 `closes_gap` claims occur after `2026-12-10` (`SYN-M-530573`, `SYN-M-867939`, `SYN-M-087217`, `SYN-M-963697`); 4 `informational` claims do not close gaps.

## What I Cut
- Probabilistic/fuzzy deduplication across distinct `member_key`s (documented above instead of silently merging without clinical sign-off).
- Full JWT/OIDC auth middleware (kept `X-Tenant-ID` header scoping).
- Dead-letter queue and `/metrics` Prometheus endpoint.

---

## Architecture Note (Scaling to 5M Records / Tenant) — ~210 words
To scale to 5M members per tenant, I would decouple ingestion from serving using a partitioned durable queue (e.g., Kafka or SQS FIFO partitioned by `tenant_id + member_key`). Ingest endpoints would validate schemas, write raw payloads to object storage (S3), and enqueue lightweight event pointers. Stateless worker pools would consume partitions in parallel, ensuring per-member ordering while scaling horizontally.

**Retries & Backpressure:** Workers would use bounded concurrency with exponential backoff + jitter for transient DB errors. Poison records failing validation or exhausting retries route to a Dead-Letter Queue (DLQ) with a replay CLI. When queue depth or DB write latency crosses a threshold, ingestion APIs apply backpressure via HTTP 429 (`Retry-After`) and per-tenant token buckets so one noisy ACO cannot starve others.

**What SQLite Gives Up:** SQLite was chosen for zero-ops single-container deployment, but it gives up concurrent multi-writer throughput (single write lock), horizontal sharding, and network-attached high availability. At 5M records/tenant, I would migrate to **PostgreSQL** partitioned by `tenant_id` (with Row-Level Security for strict tenant isolation), partial indexes on active outreach candidates, and read replicas for care-manager priority queries.

---

## AI-Usage Note Template (Edit to reflect your actual workflow, ≤150 words)
I used Gemini to scaffold the FastAPI project structure, SQLite schema, Dockerfile, and pytest suite, and to cross-check the synthetic JSON exports for data anomalies. One AI output I fixed was the initial Dockerfile/deployment setup and ensuring `last_contact_at` event-time precedence was preserved when re-ingesting same-day snapshots, which I caught while reviewing the merge logic against the brief's event-time requirement. I personally inspected the raw JSON files, verified the duplicate-member and claim-closure edge cases, ran the test suite locally, committed incrementally to GitHub, and deployed and verified the live service endpoints.
