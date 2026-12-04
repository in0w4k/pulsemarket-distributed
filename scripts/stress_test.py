"""Local load and idempotency benchmark for PulseMarket via Nginx (localhost:8080).

Supports two execution modes:
- full: exercises auth, wallet deposit, concurrent BUY YES/NO trades with Idempotency-Key
  retries, market resolve, settlement wait, and reconciliation discrepancy == 0.
- available: benchmarks currently merged endpoints (auth, markets, odds, history,
  leaderboard, SSE max_events=1, health) when trading/wallet/settlement modules
  are not yet present on the branch.
- auto (default): inspects /openapi.json and selects 'full' if trading/wallet/settlement
  contracts are registered, otherwise runs 'available' and reports missing contracts.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import os
import statistics
import sys
import time
import uuid

import httpx

MISSING_CONTRACT_PREFIXES = (
    "/api/v1/wallet",
    "/trades",
    "/resolve",
    "/reconcile",
)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def discover_missing_contracts(base_url: str) -> list[str]:
    resp = httpx.get(f"{base_url}/openapi.json", timeout=5.0)
    resp.raise_for_status()
    paths = set(resp.json().get("paths", {}).keys())

    missing: list[str] = []
    if not any("wallet" in p and "deposit" in p for p in paths):
        missing.append("POST /api/v1/wallet/deposit")
    if not any("trades" in p for p in paths):
        missing.append("POST /api/v1/markets/{market_id}/trades")
    if "/api/v1/admin/markets/{market_id}/resolve" not in paths:
        missing.append("POST /api/v1/admin/markets/{market_id}/resolve")
    if "/api/v1/admin/markets/{market_id}/reconcile" not in paths:
        missing.append("GET /api/v1/admin/markets/{market_id}/reconcile")
    return missing


def register_accounts(base_url: str, count: int) -> list[dict[str, str]]:
    accounts: list[dict[str, str]] = []
    run_tag = uuid.uuid4().hex[:8]
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        for idx in range(count):
            email = f"bench_{run_tag}_{idx}@example.com"
            username = f"bench_{run_tag}_{idx}"
            password = f"BenchPass!{run_tag}"
            resp = client.post(
                "/api/v1/auth/register",
                json={"email": email, "username": username, "password": password},
            )
            resp.raise_for_status()
            data = resp.json()
            accounts.append(
                {
                    "user_id": data["user"]["id"],
                    "email": email,
                    "username": username,
                    "token": data["access_token"],
                }
            )
    return accounts


def login_admin(base_url: str, email: str, password: str) -> str:
    resp = httpx.post(
        f"{base_url}/api/v1/auth/login",
        json={"email": email, "password": password},
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def create_test_market(base_url: str, token: str) -> str:
    closes_at = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    resp = httpx.post(
        f"{base_url}/api/v1/markets",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "title": f"Benchmark Market {uuid.uuid4().hex[:6]}",
            "description": "Automated stress test market",
            "category": "tech",
            "closes_at": closes_at,
            "initial_liquidity": "5000",
            "fee_bps": 100,
            "status": "open",
        },
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()["id"]


def run_full_trading_benchmark(
    base_url: str,
    accounts: list[dict[str, str]],
    admin_token: str,
    market_id: str,
    threads: int,
    total_requests: int,
) -> int:
    # 1. Virtual deposit for every account
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        for acc in accounts:
            dep = client.post(
                "/api/v1/wallet/deposit",
                headers={
                    "Authorization": f"Bearer {acc['token']}",
                    "Idempotency-Key": f"dep-{uuid.uuid4().hex}",
                },
                json={"amount_cents": 100_000},
            )
            dep.raise_for_status()

    # 2. Prepare BUY YES/NO payloads + Idempotency-Key retries
    tasks: list[tuple[dict[str, str], str, str]] = []
    for idx in range(total_requests):
        acc = accounts[idx % len(accounts)]
        outcome = "YES" if idx % 2 == 0 else "NO"
        idem_key = f"bench-{uuid.uuid4().hex}"
        tasks.append((acc, outcome, idem_key))

    # Add 10 intentional duplicate Idempotency-Key retries
    retry_tasks = tasks[:10]
    all_tasks = tasks + retry_tasks

    latencies_ms: list[float] = []
    instances: Counter[str] = Counter()
    conflicts = 0
    errors = 0
    successes = 0

    def execute_trade(item: tuple[dict[str, str], str, str]) -> tuple[int, float, str]:
        acc, outcome, idem_key = item
        start = time.perf_counter()
        resp = httpx.post(
            f"{base_url}/api/v1/markets/{market_id}/trades",
            headers={
                "Authorization": f"Bearer {acc['token']}",
                "Idempotency-Key": idem_key,
            },
            json={"side": "BUY", "outcome": outcome, "amount_cents": 500},
            timeout=15.0,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        inst = resp.headers.get("X-Instance-Id", "unknown")
        return resp.status_code, elapsed_ms, inst

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=threads) as pool:
        futures = [pool.submit(execute_trade, task) for task in all_tasks]
        for fut in as_completed(futures):
            try:
                code, elapsed_ms, inst = fut.result()
                latencies_ms.append(elapsed_ms)
                instances[inst] += 1
                if code in (200, 201):
                    successes += 1
                elif code == 409:
                    conflicts += 1
                else:
                    errors += 1
            except Exception:
                errors += 1
    wall_seconds = time.perf_counter() - wall_start

    # 3. Resolve, wait for settlement, reconcile
    resolve_resp = httpx.post(
        f"{base_url}/api/v1/admin/markets/{market_id}/resolve",
        headers={
            "Authorization": f"Bearer {admin_token}",
            "Idempotency-Key": f"resolve-{market_id}",
        },
        json={"outcome": "YES"},
        timeout=10.0,
    )
    resolve_resp.raise_for_status()

    discrepancy = None
    unsettled = None
    for _ in range(20):
        rec = httpx.get(
            f"{base_url}/api/v1/admin/markets/{market_id}/reconcile",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=10.0,
        )
        if rec.status_code == 200:
            body = rec.json()
            discrepancy = body.get("wallet_discrepancy_cents")
            unsettled = body.get("unsettled_jobs", 0)
            if discrepancy == 0 and unsettled == 0:
                break
        time.sleep(0.5)

    rps = len(all_tasks) / wall_seconds if wall_seconds > 0 else 0.0
    print("=== PulseMarket Full Trading Stress Test ===")
    print(f"Total requests (incl. idempotency retries): {len(all_tasks)}")
    print(f"Success: {successes}, Expected conflicts (409): {conflicts}, Errors: {errors}")
    print(f"Wall time: {wall_seconds:.2f}s | RPS: {rps:.2f}")
    print(
        f"Latency p50: {percentile(latencies_ms, 50):.2f} ms | "
        f"p95: {percentile(latencies_ms, 95):.2f} ms"
    )
    print(f"Instance distribution: {dict(instances)}")
    print(f"Reconcile discrepancy: {discrepancy}")

    if errors > 0 or discrepancy != 0 or unsettled != 0:
        return 1
    return 0


def run_available_benchmark(
    base_url: str,
    market_id: str,
    threads: int,
    total_requests: int,
) -> int:
    endpoints = [
        f"/api/v1/markets/{market_id}/odds",
        f"/api/v1/markets/{market_id}/history",
        "/api/v1/leaderboard?limit=10",
        "/health",
    ]
    latencies_ms: list[float] = []
    instances: Counter[str] = Counter()
    errors = 0
    successes = 0

    def fetch(idx: int) -> tuple[int, float, str]:
        path = endpoints[idx % len(endpoints)]
        start = time.perf_counter()
        resp = httpx.get(f"{base_url}{path}", timeout=10.0)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        inst = resp.headers.get("X-Instance-Id", "unknown")
        return resp.status_code, elapsed_ms, inst

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=threads) as pool:
        futures = [pool.submit(fetch, i) for i in range(total_requests)]
        for fut in as_completed(futures):
            try:
                code, elapsed_ms, inst = fut.result()
                latencies_ms.append(elapsed_ms)
                instances[inst] += 1
                if code == 200:
                    successes += 1
                else:
                    errors += 1
            except Exception:
                errors += 1
    wall_seconds = time.perf_counter() - wall_start

    # Quick SSE max_events=1 verification
    with httpx.stream(
        "GET",
        f"{base_url}/api/v1/markets/{market_id}/stream",
        params={"max_events": 1},
        timeout=10.0,
    ) as sse_resp:
        sse_status = sse_resp.status_code
        sse_body = "".join(sse_resp.iter_text())

    rps = total_requests / wall_seconds if wall_seconds > 0 else 0.0
    print("=== PulseMarket Available Endpoints Benchmark ===")
    print(f"Requests: {total_requests} | Threads: {threads}")
    print(f"Success: {successes} | Errors: {errors}")
    print(f"Wall time: {wall_seconds:.2f}s | RPS: {rps:.2f}")
    print(
        f"Latency p50: {percentile(latencies_ms, 50):.2f} ms | "
        f"p95: {percentile(latencies_ms, 95):.2f} ms | "
        f"mean: {statistics.mean(latencies_ms):.2f} ms"
    )
    print(f"Instance distribution: {dict(instances)}")
    print(f"SSE max_events=1 status={sse_status}, has_odds={'event: odds' in sse_body}")
    return 0 if errors == 0 and sse_status == 200 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="PulseMarket stress test runner")
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--accounts", type=int, default=15)
    parser.add_argument("--threads", type=int, default=20)
    parser.add_argument("--requests", type=int, default=120)
    parser.add_argument(
        "--admin-email",
        default=os.getenv("PULSEMARKET_ADMIN_EMAIL", "admin@pulsemarket.dev"),
    )
    parser.add_argument(
        "--admin-password",
        default=os.getenv("PULSEMARKET_ADMIN_PASSWORD", "AdminPass123!"),
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "full", "available"],
        default="auto",
    )
    args = parser.parse_args()

    if not 10 <= args.accounts <= 20:
        print("Warning: --accounts is outside recommended 10..20 range.", file=sys.stderr)

    missing = discover_missing_contracts(args.base_url)
    if args.mode == "full" and missing:
        print("Cannot run full mode; missing teammate endpoints:", file=sys.stderr)
        for item in missing:
            print(f"  - {item}", file=sys.stderr)
        return 2

    accounts = register_accounts(args.base_url, args.accounts)
    print(f"Registered {len(accounts)} test accounts.")
    admin_token = login_admin(args.base_url, args.admin_email, args.admin_password)
    market_id = create_test_market(args.base_url, admin_token)
    print(f"Created benchmark market: {market_id}")

    if args.mode == "full" or (args.mode == "auto" and not missing):
        return run_full_trading_benchmark(
            args.base_url,
            accounts,
            admin_token,
            market_id,
            args.threads,
            args.requests,
        )

    print("Missing teammate contracts (running available benchmark only):")
    for item in missing:
        print(f"  - {item}")
    return run_available_benchmark(
        args.base_url,
        market_id,
        args.threads,
        args.requests,
    )


if __name__ == "__main__":
    raise SystemExit(main())
