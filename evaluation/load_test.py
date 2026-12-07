#!/usr/bin/env python3
"""Measure authenticated read or real-model workflow latency against a chosen deployment."""
import argparse
import asyncio
import math
import os
import time
import uuid
from collections import Counter

import httpx


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


async def run(args, tokens, auth_credentials=None):
    semaphore = asyncio.Semaphore(args.concurrency)
    outcomes = []

    async with httpx.AsyncClient(base_url=args.base_url, timeout=args.timeout, trust_env=False) as client:
        async def attempt(index):
            async with semaphore:
                started = time.perf_counter()
                code = "network_error"
                try:
                    headers = {"Authorization": "Bearer " + tokens[index % len(tokens)]} if tokens else {}
                    if args.scenario == "auth":
                        response = await client.post("/api/auth/login", json=auth_credentials)
                    elif args.scenario == "read":
                        response = await client.get("/api/auth/me", headers=headers)
                    else:
                        session = "load-" + uuid.uuid4().hex
                        response = await client.post(f"/api/sessions/{session}/plan",
                                                     json={"question": args.question, "provider": args.provider}, headers=headers)
                        if response.is_success:
                            response = await client.post(f"/api/sessions/{session}/resume",
                                                         json={"provider": args.provider}, headers=headers)
                            if response.is_success and response.json().get("status") != "completed":
                                code = "workflow_incomplete"
                                outcomes.append((code, time.perf_counter() - started))
                                return
                    code = str(response.status_code)
                except (httpx.HTTPError, ValueError):
                    pass
                outcomes.append((code, time.perf_counter() - started))

        overall = time.perf_counter()
        await asyncio.gather(*(attempt(index) for index in range(args.requests)))
        elapsed = time.perf_counter() - overall

    successes = [duration for code, duration in outcomes
                 if code.startswith("2") or (args.scenario == "auth" and code == "401")]
    all_durations = [duration for _, duration in outcomes]
    return {
        "scenario": args.scenario, "requests": len(outcomes), "concurrency": args.concurrency,
        "token_count": len(tokens),
        "elapsed_seconds": elapsed, "throughput_requests_per_second": len(outcomes) / elapsed,
        "outcomes": dict(Counter(code for code, _ in outcomes)),
        "all_mean_seconds": sum(all_durations) / len(all_durations),
        "all_p99_seconds": percentile(all_durations, .99),
        "success_count": len(successes),
        "success_mean_seconds": sum(successes) / len(successes) if successes else None,
        "success_p99_seconds": percentile(successes, .99),
    }


def main():
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--scenario", choices=("read", "workflow", "auth"), default="read")
    parser.add_argument("--requests", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--question", help="Required for workflow; sends real model requests")
    parser.add_argument("--provider", choices=("openai", "deepseek"), default="deepseek")
    args = parser.parse_args()
    if args.requests < 1 or args.concurrency < 1 or args.timeout <= 0:
        parser.error("requests, concurrency and timeout must be positive")
    if args.scenario == "workflow" and not args.question:
        parser.error("--question is required for workflow")
    tokens_json = os.environ.get("PAPER_LOAD_TOKENS")
    try:
        tokens = json.loads(tokens_json) if tokens_json else [os.environ.get("PAPER_LOAD_TOKEN", "")]
    except json.JSONDecodeError:
        parser.error("PAPER_LOAD_TOKENS must be a JSON array of tokens")
    if args.scenario != "auth" and (not isinstance(tokens, list) or not tokens
                                    or any(not isinstance(token, str) or not token for token in tokens)):
        parser.error("set PAPER_LOAD_TOKEN or PAPER_LOAD_TOKENS in the environment")
    auth = None
    if args.scenario == "auth":
        username = os.environ.get("PAPER_LOAD_USERNAME", "")
        password = os.environ.get("PAPER_LOAD_PASSWORD", "")
        if not username or not password:
            parser.error("set PAPER_LOAD_USERNAME and PAPER_LOAD_PASSWORD for auth")
        auth = {"username": username, "password": password}
        tokens = []
    print(json.dumps(asyncio.run(run(args, tokens, auth)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
