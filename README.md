# PulseMarket - Distributed Binary Prediction Market

**CSS4004 · Distributed Systems - Final Course Project**

**PulseMarket** is a containerized, multi-node distributed backend (with a zero-dependency single-page UI) for a **play-money collective forecasting and binary prediction market (`YES` / `NO`)** built with **FastAPI**, **PostgreSQL 16**, **Redis 7**, **Nginx**, and **Docker Compose**.

Users trade fractional `YES` / `NO` outcome shares against an automated **Constant Product Market Maker (CPMM)** liquidity pool ($yes\_reserve \times no\_reserve = k$), where implied probability is $P(\text{YES}) = \frac{no\_reserve}{yes\_reserve + no\_reserve}$. At market resolution, winning shares settle at **`100 PMC`** (`0 PMC` for losing shares, **`50 PMC`** on `VOID`).

- **Currency Representation:** All monetary amounts stored in `*_cents` integer columns use fixed integer accounting (`1 unit = 1 PMC`, PulseMarket Coin - no floating-point arithmetic).
- **Interactive API Docs (OpenAPI / Swagger):** `http://localhost:8080/docs` (ReDoc: `/redoc`, Spec JSON: `/openapi.json`)
- **Web Dashboard:** `http://localhost:8080/`

---

## 1. Problem Definition, Requirements & Capacity Estimation

### Problem Statement
Real-time forecasting and trading platforms must remain **strictly consistent** on monetary balances, pool reserves, and payout settlement while still serving **low-latency live odds, historical charts, and leaderboards** under concurrent traffic and node failures. Naïve CRUD APIs suffer from race conditions (negative balances, lost updates on pool reserves), duplicate mutations under network timeouts/retries, and single-node downtime.

### Functional Requirements (10 Core Requirements)
1. **FR-1 · Account Registration & JWT Authentication:** Register accounts with unique normalized email/username (`409` on conflict), bcrypt password hashing, and stateless HS256 JWT login (`POST /api/v1/auth/register`, `POST /api/v1/auth/login`, `GET /api/v1/auth/me`).
2. **FR-2 · Role-Based Access Control (RBAC):** Enforce `user`, `moderator`, and `admin` roles on every protected endpoint with database-backed verification (`401`/`403`).
3. **FR-3 · Market Lifecycle & Filtering:** Authenticated market creation (`POST /api/v1/markets` with optional `Idempotency-Key`), public listing with status/category/text search and pagination (`GET /api/v1/markets`), and detail view (`GET /api/v1/markets/{id}`).
4. **FR-4 · Optimistic-Locked State Transitions & Cancel Guard:** Moderator/admin transitions (`draft -> open/cancelled`, `open -> closed/cancelled`, `closed -> cancelled`) guarded by `FOR UPDATE` + `expected_version` (`409` on stale version) and active-position protection (`409` if `shares > 0`, directing admins to `resolve(VOID)`).
5. **FR-5 · Play-Money Wallet & Double-Entry Ledger:** Wallet summary (`GET /api/v1/wallet`), idempotent virtual deposits (`POST /api/v1/wallet/deposit`), and paginated audit trail (`GET /api/v1/wallet/ledger`) preserving `user.balance_cents == SUM(ledger_entries.delta_cents)`.
6. **FR-6 · CPMM Quote & Atomic Trading Engine:** Non-mutating pre-trade quotes (`GET /api/v1/markets/{id}/quote`), atomic `BUY`/`SELL` execution with fee deduction and slippage protection (`min_shares_out` / `min_payout_cents` → `409`), trade tape, and user positions (`GET /api/v1/users/me/positions`).
7. **FR-7 · Transactional Idempotency:** Mandatory `Idempotency-Key` on `trades`, `deposit`, and `resolve` (and optional on `POST /markets`) returning cached responses on exact replay and `409 Conflict` on payload mismatch.
8. **FR-8 · Live Odds Cache, History & SSE Streaming:** Redis-cached odds with 30s TTL and Postgres fallback (`GET /api/v1/markets/{id}/odds`), probability history (`GET /api/v1/markets/{id}/history`), Redis `ZSET` leaderboard (`GET /api/v1/leaderboard`), and Server-Sent Events via Redis Pub/Sub (`GET /api/v1/markets/{id}/stream`).
9. **FR-9 · Asynchronous Distributed Settlement:** Market resolution (`POST /api/v1/admin/markets/{id}/resolve`) atomically enqueues `settlement_jobs`, processed concurrently by `worker-1` and `worker-2` using `FOR UPDATE SKIP LOCKED` with a 30-second lease (`locked_until`).
10. **FR-10 · Financial Reconciliation & Observability:** Per-market audit endpoint (`GET /api/v1/admin/markets/{id}/reconcile`) verifying zero ledger discrepancy and zero duplicate payouts, plus `/health` and Prometheus `/metrics`.

### Measurable Non-Functional Requirements
| ID | Category | Measurable Target | Verification |
|---|---|---|---|
| **NFR-1** | **Consistency** | `0` ledger discrepancy (`wallet_discrepancy_cents == 0`) and `0` negative balances under concurrent trades | `test_concurrent_buys_prevent_negative_balance`, `stress_test.py` (`discrepancy = 0`) |
| **NFR-2** | **Idempotency** | `0` duplicate trades/deposits/payouts on client retries with the same `Idempotency-Key` | `test_quote_buy_sell_slippage_and_idempotency`, `stress_test.py` (10 retries, 0 dupes) |
| **NFR-3** | **Read Latency** | Cached `/odds` reads p95 < `50 ms` via Redis (30s TTL) | `100/100` sequential Redis hits via Nginx: **`2.21 ms` p50**, **`2.73 ms` p95** (`120/120` @ 20T: `435.80 RPS`, `59.85 ms` p95) |
| **NFR-4** | **Write Latency** | Concurrent transactional trade p95 < `300 ms` at `20` threads | `stress_test.py` (**`242.49 ms`** p95, `145.07 RPS`) |
| **NFR-5** | **Availability & Failover** | `0%` HTTP errors during API replica failure (`api-2` stopped) via Nginx `proxy_next_upstream` | `scripts/chaos_demo.ps1` (**`0%`** errors across Baseline/Chaos/Recovered) |
| **NFR-6** | **Crash Recovery** | Stuck worker leases (`locked_until < now`) automatically reclaimed after `30s` TTL (+ `<= 1s` poll) with `0` double payouts | `test_worker_crash_recovery_lease_reclaim` |

### Capacity Estimation (Target Production Sizing)
| Metric | Assumption / Formula | Estimate |
|---|---|---|
| **Users & Concurrency** | `10,000` registered users · `1,000` DAU (10%) · `100` peak concurrent users | `~100` active sessions |
| **Read / Write Traffic** | `10:1` read-to-write ratio; ~`1.5` req/s per active user at peak | **~136 Read RPS** / **~14 Write RPS** (~150 total RPS) |
| **Storage - `users` (10k rows)** | ~350 B/row + B-tree indexes (`email`, `username`) | ~5 MB |
| **Storage - `markets` (5k rows/yr)** | ~600 B/row + indexes (`status`, `category`) | ~4 MB/yr |
| **Storage - `trades` (~500k rows/yr)** | ~240 B/row + composite index `(market_id, created_at)` | ~140 MB/yr |
| **Storage - `ledger_entries` (~600k rows/yr)** | ~220 B/row + `(user_id, ref_type, ref_id)` unique index | ~155 MB/yr |
| **Storage - `positions`, `settlement_jobs`, `idempotency_keys`** | Combined ~200k-500k rows (with periodic key pruning) | ~75 MB/yr |
| **Total Yearly DB Footprint** | Sum of operational tables + WAL/index overhead | **~380-500 MB/year** |
| **Redis Memory Footprint** | Market odds JSON (`~300 B × 5k`) + Leaderboard `ZSET` (`10k` users) + Pub/Sub buffers | **< 20 MB RAM** |

---

## 2. High-Level Design (HLD)

```mermaid
flowchart TB
    Client["Web Browser (frontend/index.html) / API Clients"] -->|":8080 HTTP + SSE"| Nginx["Nginx 1.27 Reverse Proxy & Load Balancer"]

    Nginx -->|"Round-Robin + Failover"| API1["FastAPI Replica: api-1"]
    Nginx -->|"Round-Robin + Failover"| API2["FastAPI Replica: api-2"]

    API1 -->|"CP Write & Auth (ACID + FOR UPDATE)"| PG[("PostgreSQL 16 Primary")]
    API2 -->|"CP Write & Auth (ACID + FOR UPDATE)"| PG

    API1 -->|"AP Cache / ZSET / PubSub"| Redis[("Redis 7")]
    API2 -->|"AP Cache / ZSET / PubSub"| Redis

    Migrate["One-Shot Init: migrate (alembic + seed.py)"] -->|"Schema + 5 Users + 4 Markets"| PG

    W1["Settlement Worker: worker-1"] -->|"FOR UPDATE SKIP LOCKED (30s lease)"| PG
    W2["Settlement Worker: worker-2"] -->|"FOR UPDATE SKIP LOCKED (30s lease)"| PG
    W1 -->|"Leaderboard ZSET update"| Redis
    W2 -->|"Leaderboard ZSET update"| Redis
```

---

## 3. Database Schema & ERD (3NF)

All **7 tables** are normalized to **Third Normal Form (3NF)**:
- **1NF:** All columns are atomic (`Decimal`/`Numeric(24,6)` shares & reserves, `BigInteger` currency units, explicit enum `CHECK` constraints).
- **2NF:** Every table uses a single-column UUID primary key (`id`), eliminating partial dependencies.
- **3NF:** Transitive dependencies are removed (`ledger_entries` records immutable deltas referencing `(ref_type, ref_id)` without duplicating user email/role; `positions` is keyed by `(user_id, market_id, outcome)` without duplicating market title/status; `settlement_jobs` references `position_id` directly).

```mermaid
erDiagram
    users ||--o{ ledger_entries : "has audit entries"
    users ||--o{ markets : "creates"
    users ||--o{ positions : "holds"
    users ||--o{ trades : "executes"
    users ||--o{ idempotency_keys : "scopes"
    markets ||--o{ positions : "tracks"
    markets ||--o{ trades : "records"
    markets ||--o{ settlement_jobs : "queues"
    positions ||--o| settlement_jobs : "settled by"

    users {
        string id PK
        string email UK
        string username UK
        string password_hash
        string role
        bigint balance_cents
        datetime created_at
        datetime updated_at
    }

    ledger_entries {
        string id PK
        string user_id FK
        bigint delta_cents
        bigint balance_after_cents
        string ref_type
        string ref_id
        string description
        datetime created_at
    }

    markets {
        string id PK
        string creator_id FK
        string title
        text description
        string category
        string status
        string resolution_outcome
        numeric yes_reserve
        numeric no_reserve
        numeric k_invariant
        int fee_bps
        int version
        datetime closes_at
        datetime resolved_at
        datetime created_at
    }

    positions {
        string id PK
        string user_id FK
        string market_id FK
        string outcome
        numeric shares
        bigint cost_basis_cents
        datetime settled_at
        datetime updated_at
    }

    trades {
        string id PK
        string market_id FK
        string user_id FK
        string side
        string outcome
        bigint amount_cents
        bigint fee_cents
        numeric shares_delta
        numeric price_before_yes
        numeric price_after_yes
        datetime created_at
    }

    settlement_jobs {
        string id PK
        string market_id FK
        string position_id FK
        string status
        string worker_id
        datetime locked_until
        int attempts
        bigint payout_cents
        string last_error
        datetime created_at
        datetime completed_at
    }

    idempotency_keys {
        string id PK
        string user_id FK
        string endpoint
        string idempotency_key
        string request_hash
        int status_code
        text response_body
        datetime created_at
    }
```

Key database integrity protections:
- `uq_ledger_user_ref (user_id, ref_type, ref_id)`: prevents duplicate deposits or duplicate settlement payouts even under crash/retry.
- `uq_position_user_market_outcome (user_id, market_id, outcome)`: guarantees one aggregated position row per user/market/side.
- `uq_idempotency_scope (user_id, endpoint, idempotency_key)`: transactional deduplication scoped per user & endpoint.
- `ck_users_balance_non_negative`, `ck_market_yes_positive`, `ck_market_no_positive`, `ck_position_shares_non_negative`: hard DB-level invariants.

---

## 4. Low-Level Design (LLD) - Atomic Trade & Worker Settlement

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Nginx
    participant API as "FastAPI (api-1 / api-2)"
    participant PG as "PostgreSQL 16"
    participant Redis as "Redis 7"
    participant Worker as "Worker (worker-1 / worker-2)"

    User->>Nginx: POST /api/v1/markets/{id}/trades (Idempotency-Key)
    Nginx->>API: Proxy request
    API->>PG: Check idempotency_keys (user_id, endpoint, key)
    alt Exact key + hash already committed
        PG-->>API: Cached status_code + JSON body
        API-->>User: 201 Created (safe idempotent replay)
    else New key
        API->>PG: SELECT User -> Market -> Position FOR UPDATE
        API->>API: Compute CPMM quote_buy / quote_sell (Decimal)
        API->>PG: Update balance, reserves, Position, insert Trade, LedgerEntry, IdempotencyKey
        PG-->>API: COMMIT
        API->>Redis: SET market:odds:{id} (TTL 30s) + ZADD leaderboard + PUBLISH market:{id}
        Redis-->>API: Pub/Sub message delivered (market:{id})
        API-->>Nginx: SSE "event: odds" streamed
        Nginx-->>User: Push live event (proxy_buffering off)
        API-->>User: 201 Created (TradeResponse + X-Instance-Id)
    end

    Note over Worker,PG: After admin calls POST /api/v1/admin/markets/{id}/resolve
    Worker->>PG: SELECT settlement_jobs WHERE pending OR expired lease FOR UPDATE SKIP LOCKED
    Worker->>PG: Claim batch (status=processing, locked_until=now+30s) & COMMIT
    Worker->>PG: Lock Job -> Position -> User, credit payout_cents + insert LedgerEntry (ref_type=settlement)
    Worker->>PG: Mark job completed & COMMIT
    Worker->>Redis: ZADD leaderboard with updated balance
```

---

## 5. Distributed Systems Guarantees (CAP / PACELC & Concurrency)

### CAP / PACELC Architecture
| Subsystem | Path | CAP Choice | PACELC Choice | Engineering Rationale |
|---|---|---|---|---|
| **Auth, Markets, Wallet, Trading, Settlement** | PostgreSQL 16 (Write Path) | **CP** (Consistency over Availability) | **PC / EC** (Consistency over Latency) | Financial balances, CPMM reserves, status state machine, and settlement payouts cannot tolerate split-brain or lost updates; on DB failure writes reject cleanly rather than corrupting state. |
| **Odds Cache, Leaderboard, SSE Pub/Sub** | Redis 7 (Read & Stream Path) | **AP-oriented** (Availability over Consistency) | **PA / EL** (Latency over Consistency) | `/odds` (30s TTL, measured `2.73 ms` p95 sequential) and `ZSET` leaderboard serve cached reads via Nginx; single-node Redis falls back transparently to `InMemoryRedis` / PostgreSQL (`cache_status: "fallback"`, `/health` reports `"redis": "degraded"`). |

### Concurrency, Locking & Idempotency Controls
- **Deadlock-Preventing Lock Ordering (`User → Market → Position`):** In `app/modules/trading/service.py`, every trade locks rows in canonical order to prevent deadlocks across concurrent threads/replicas. `settlement/service.py` locks `SettlementJob → Position → User` strictly on `resolved` markets (and never acquires the `Market` row lock), while `wallet/deposit` locks only a single `User` row.
- **Optimistic Locking (`expected_version`):** `PATCH /api/v1/markets/{id}/status` combines row locking (`FOR UPDATE`) with `market.version != payload.expected_version -> 409 Conflict` to eliminate lost updates between moderators.
- **Active-Position Cancel Guard:** `PATCH /api/v1/markets/{id}/status` with `status="cancelled"` checks `Position.shares > 0` and rejects with `409 Conflict` (`"Cannot cancel market with active positions; resolve with VOID instead"`), ensuring user funds can never be stranded without settlement.
- **Transactional Idempotency:** `Idempotency-Key` records are persisted inside the **same ACID transaction** as the mutation (`trades`, `deposit`, `resolve`, and optionally `POST /markets`), returning the original response on exact retry and `409 Conflict` if the same key is reused with a different SHA-256 request payload hash.
- **AMM Invariant Preservation (`k_invariant`):** `markets.k_invariant` records initial $k_0 = yes\_0 \times no\_0$. During CPMM swaps, `amm.py` rounds pool reserves upward (`ROUND_UP`) and output shares downward (`ROUND_DOWN`), enforcing $yes\_reserve \times no\_reserve \ge k_0$ so rounding never leaks value out of the pool.
- **SQLite CI vs PostgreSQL Production Concurrency:** Unit/integration `pytest` runs against isolated per-test SQLite databases using an in-process `threading.RLock` in `trading/service.py` (since SQLite lacks `SELECT ... FOR UPDATE`). On PostgreSQL 16, `RLock` is disabled and native database row-level locking (`FOR UPDATE` / `SKIP LOCKED`) enforces concurrency across `api-1`, `api-2`, `worker-1`, and `worker-2`, verified directly via `scripts/stress_test.py`.

---

## 6. Quick Start & API Reference

### One-Command Clean-Clone Reproduction
```powershell
git clone https://github.com/in0w4k/pulsemarket-distributed.git
cd pulsemarket-distributed
docker compose up --build -d
```

Wait ~10-15 seconds for `postgres` and `redis` healthchecks, `migrate` (`alembic upgrade head && python -m app.seed`), `api-1`, `api-2`, `worker-1`, `worker-2`, and `nginx` to start:
- **Web Dashboard:** `http://localhost:8080/`
- **Swagger / OpenAPI UI:** `http://localhost:8080/docs`
- **Health Check:** `http://localhost:8080/health`
- **Prometheus Metrics:** `http://localhost:8080/metrics`
- **PostgreSQL (host port):** `localhost:15432` (`pulsemarket` / `pulsemarket` / `pulsemarket`)

### Demo Seed Accounts (`python -m app.seed`, `100,000 PMC` initial balance each)
| Email | Username | Password | Role |
|---|---|---|---|
| `admin@pulsemarket.dev` | `admin` | `AdminPass123!` | `admin` |
| `ilya@pulsemarket.dev` | `ilya` | `UserPass123!` | `moderator` |
| `daniil@pulsemarket.dev` | `daniil` | `UserPass123!` | `user` |
| `ravil@pulsemarket.dev` | `ravil` | `UserPass123!` | `user` |
| `fatima@pulsemarket.dev` | `fatima` | `UserPass123!` | `user` |

### Complete REST API Reference (21 Paths / 23 Operations)
| Method & Path | Auth / Role | Purpose |
|---|---|---|
| `GET /health` | Public | DB + Redis connectivity check and `instance_id` |
| `GET /metrics` | Public | Prometheus text metrics per API replica |
| `POST /api/v1/auth/register` | Public | Create user (`role="user"`) + issue JWT (`409` on duplicate) |
| `POST /api/v1/auth/login` | Public | Verify bcrypt password + issue JWT (`401` on mismatch) |
| `GET /api/v1/auth/me` | Bearer | Current authenticated user profile |
| `POST /api/v1/markets` | Bearer | Create prediction market (optional `Idempotency-Key`) |
| `GET /api/v1/markets` | Public | Filterable/searchable paginated list of markets |
| `GET /api/v1/markets/{market_id}` | Public | Market detail with `Decimal` YES/NO probabilities |
| `PATCH /api/v1/markets/{market_id}/status` | Mod / Admin | State transition with `expected_version` (`409`) & cancel guard |
| `GET /api/v1/markets/{market_id}/quote` | Public | Non-mutating CPMM `BUY`/`SELL` quote & price impact |
| `POST /api/v1/markets/{market_id}/trades` | Bearer + `Idempotency-Key` | Atomic `BUY`/`SELL` trade, ledger entry, Redis odds & SSE update |
| `GET /api/v1/markets/{market_id}/trades` | Public | Paginated trade tape for a market |
| `GET /api/v1/users/me/positions` | Bearer | Active `YES`/`NO` holdings for current user |
| `GET /api/v1/wallet` | Bearer | Wallet balance, total deposited, total settled |
| `POST /api/v1/wallet/deposit` | Bearer + `Idempotency-Key` | Idempotent play-money deposit + ledger + leaderboard update |
| `GET /api/v1/wallet/ledger` | Bearer | Paginated double-entry ledger history |
| `GET /api/v1/markets/{market_id}/odds` | Public | Redis-cached odds (30s TTL) with Postgres fallback |
| `GET /api/v1/markets/{market_id}/history` | Public | Chronological `yes_probability` points from trades |
| `GET /api/v1/leaderboard` | Public | Top balances from Redis `ZSET` (hydrates from Postgres on miss) |
| `GET /api/v1/markets/{market_id}/stream` | Public | Live Server-Sent Events stream (`event: odds`) via Redis Pub/Sub |
| `POST /api/v1/admin/markets/{market_id}/resolve` | Mod / Admin + `Idempotency-Key` | Set outcome (`YES`/`NO`/`VOID`) & enqueue `settlement_jobs` |
| `GET /api/v1/admin/markets/{market_id}/settlement` | Mod / Admin | Inspect `pending`/`processing`/`completed`/`failed` job counts |
| `GET /api/v1/admin/markets/{market_id}/reconcile` | Mod / Admin | Audit ledger balance invariant (`wallet_discrepancy_cents`, `duplicate_payouts`) |

Also included: Postman v2.1 collection at [`scripts/PulseMarket.postman_collection.json`](scripts/PulseMarket.postman_collection.json).

---

## 7. Automated Testing, Coverage & Real Benchmark Results

### Pytest Suite (Executed Locally & in GitHub Actions CI)
```powershell
.\.venv\Scripts\pytest.exe -v --cov=app --cov-report=term-missing
```
**Observed Result:** **`41 passed`** in `13.98s`, **`92%` total coverage** across `1,515` statements (with `app/core/models.py`, `app/main.py`, `app/core/metrics.py`, `app/modules/*/schemas.py` at `100%`, `app/worker.py` at `97%`, `app/core/idempotency.py` at `96%`, `app/modules/realtime/router.py` at `95%`, `app/modules/markets/router.py` at `92%`, `app/modules/settlement/service.py` at `92%`, `app/modules/auth/router.py` at `92%`, `app/core/security.py` at `92%`, and `app/core/redis_client.py` at `91%`).

Test suite coverage includes:
- `tests/test_amm_unit.py`: CPMM buy/sell math, $k$ invariant preservation, input rejection, idempotency replay/mismatch (`409`).
- `tests/test_auth_markets.py`: registration/login/RBAC, market filtering/search, optimistic locking (`409`), state-machine transitions, seed idempotency, Redis cache invalidation on status update, active-position cancel guard (`409`), optional market-create idempotency.
- `tests/test_trading_concurrency.py`: slippage protection (`409`), idempotent trade replay, post-lock idempotency replay on exhausted balance, batch-loaded trades/positions (`IN (...)`), and 12-thread barrier concurrency test verifying zero negative balances and `SUM(ledger_entries.delta_cents) == 0`.
- `tests/test_wallet.py`, `tests/test_wallet_settlement.py` & `tests/test_worker.py`: idempotent deposits, ledger ordering/isolation, `YES`/`NO`/`VOID` settlement batch execution, worker lease expiry (`locked_until`) crash recovery, 3-attempt retry limit (`pending` -> `failed`), background worker loop shutdown, and `/reconcile` verification.
- `tests/test_realtime_system.py`, `tests/test_redis_client.py`, `tests/test_metrics.py`, `tests/test_health.py`: Redis miss/hit/fallback, `ZSET` leaderboard hydration (including partial-ZSET regression test), SSE `max_events` & Pub/Sub subscription cleanup, thread-safe Prometheus `/metrics`.

### Live Stress Benchmark (`scripts/stress_test.py` via Nginx `:8080` → `api-1`/`api-2` + PostgreSQL 16 + Workers)
Command executed against the live 8-container Docker Compose stack:
```powershell
.\.venv\Scripts\python.exe scripts/stress_test.py --accounts 15 --threads 20 --requests 120
```
Verbatim output:
```text
Registered 15 test accounts.
Created benchmark market: 593773c0-2c5b-4ac8-849d-8c59f84afb0f
=== PulseMarket Full Trading Stress Test ===
Total requests (incl. idempotency retries): 130
Success: 130, Expected conflicts (409): 0, Errors: 0
Wall time: 0.90s | RPS: 145.07
Latency p50: 133.18 ms | p95: 242.49 ms
Instance distribution: {'api-1': 65, 'api-2': 65}
Reconcile discrepancy: 0
```
- **Concurrency & Idempotency Verified:** `120` concurrent `BUY YES/NO` trades across `20` threads + `10` intentional duplicate `Idempotency-Key` retries completed with **`0` errors**, **`0` ledger discrepancy**, **`unsettled_jobs == 0`** (`exit code 0`), and exact **`50/50` round-robin load balancing** (`65` requests on `api-1`, `65` on `api-2`).

### Live Redis `/odds` Cache-Hit Benchmark (Nginx `:8080` -> `api-1`/`api-2` + Redis 7)
Measured against the live Docker Compose stack on `GET /api/v1/markets/{market_id}/odds` after cache warmup:
- **Sequential (100 requests, keep-alive):** `100/100` Redis `cache_status="hit"`, `0` errors, **`p50 = 2.21 ms`**, **`p95 = 2.73 ms`**, balanced `50` on `api-1` / `50` on `api-2`.
- **Concurrent burst (120 requests, 20 threads):** `120/120` Redis `cache_status="hit"`, `0` errors, **`435.80 RPS`**, **`p50 = 43.40 ms`**, **`p95 = 59.85 ms`**, balanced `60` on `api-1` / `60` on `api-2`.

### Live Chaos & Failover Demo (`scripts/chaos_demo.ps1`)
Command executed against the live Docker Compose stack:
```powershell
powershell -ExecutionPolicy Bypass -File scripts/chaos_demo.ps1
```
Verbatim output:
```text
=== 1. Baseline load balancing check ===
[Baseline] Total=10, Errors=0 (0%), Instances={"api-2":5,"api-1":5}
=== 2. Stopping api-2 of current Compose project ===
=== 3. Sending 20 /health requests via Nginx while api-2 is down ===
[Chaos (api-2 down)] Total=20, Errors=0 (0%), Instances={"api-1":20}
=== 4. Restoring api-2 ===
=== 5. Verifying load balancing recovery ===
[Recovered] Total=20, Errors=0 (0%), Instances={"api-2":10,"api-1":10}
```
- **Zero-Downtime Failover Verified:** Stopping `api-2` mid-run caused **`0` failed requests (`0%` error rate)** as Nginx automatically routed all `20` requests to `api-1`, and immediately rebalanced `10/10` once `api-2` passed its healthcheck.

---

## 8. Team Ownership & Engineering Process

| Team Member | GitHub | Owned Modules & Deliverables |
|---|---|---|
| **Daniil Muntyan** | `@Shalllapai` | Auth & RBAC (`app/core/security.py`, `app/modules/auth/*`), Markets CRUD & Optimistic Locking (`app/modules/markets/*`), Idempotent Seed (`app/seed.py`), Web UI (`frontend/index.html`), Architecture Docs & Presentation (`README.md`) |
| **Ilya Lishkevich** | `@in0w4k` | Core Project Setup & 3NF Schema (`app/core/models.py`, `alembic/*`), Transactional Idempotency (`app/core/idempotency.py`), CPMM AMM Math (`app/modules/trading/amm.py`), Atomic Trading Engine (`app/modules/trading/*`) |
| **Ravil Gubaidullin** | `@rava1506` | Wallet & Double-Entry Ledger (`app/modules/wallet/*`), Market Resolution, Reconciliation & Lease-Based Settlement Workers (`app/modules/settlement/*`, `app/worker.py`) |
| **Fatima Maisar** | `@fatimamaisarUwU` | Redis Client & In-Memory Fallback (`app/core/redis_client.py`), Prometheus Metrics (`app/core/metrics.py`), Realtime Odds/History/Leaderboard/SSE (`app/modules/realtime/*`), Nginx Load Balancer (`nginx/nginx.conf`), CI (`.github/workflows/ci.yml`), Stress/Chaos Scripts & Postman (`scripts/*`) |

---

## 9. Known Limitations & Production Hardening Path

1. **Single PostgreSQL Primary:** The Compose topology uses a single PostgreSQL 16 instance (`CP` single-leader) rather than streaming read replicas or CockroachDB; database node loss makes the write path unavailable while preserving consistency.
2. **Development Secrets & Container User:** `app/core/config.py` includes a default development `JWT_SECRET` for one-command local boot, and `Dockerfile` uses the default image user; production deployments must inject secret keys via a vault/environment and run as a dedicated non-root user.
3. **Per-Replica In-Memory Metrics:** `app/core/metrics.py` tracks counters per process (`api-1` and `api-2` expose independent `/metrics`), while `worker-1`/`worker-2` increment `pulsemarket_settlement_jobs_completed_total` inside their worker processes; authoritative settlement progress is queried from PostgreSQL via `/api/v1/admin/markets/{id}/settlement`.
4. **Plain HTTP on Localhost:** Nginx listens on port `80` (`localhost:8080`) for local demonstration; production deployments should terminate TLS at an external ingress/load balancer.

---

## 10. AI-Use Statement

In accordance with CSS4004 course policy, generative AI coding assistants (**ChatGPT / OpenAI**, **Claude / Anthropic**, and **Google Gemini / Antigravity**) were used during development for boilerplate scaffolding, test case ideation, frontend HTML/CSS/JS assembly, and documentation/diagram formatting (`README.md`). All database schemas, locking invariants, CPMM calculations, distributed worker lease logic, and test/benchmark executions were reviewed, verified locally against live Docker Compose and `pytest` runs, and understood by the respective module owners.
