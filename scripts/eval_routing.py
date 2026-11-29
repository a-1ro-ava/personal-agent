#!/usr/bin/env python3
# Copyright (c) 2026 a-1ro-ava
# SPDX-License-Identifier: MIT
"""Evaluate the Microsoft-Decision model router against labeled requests.

Each case in the dataset is classified once with the live router deployment. The results are then
replayed through the same decision rule the agent uses (``choose_model``) at several confidence
thresholds, so a threshold can be picked without calling the API again.

Outcome per case (effective tier = the tier whose model would answer the turn):

* correct      - effective tier equals the expected tier
* quality risk - a weaker model answers than expected (deep -> light/writing, writing -> light)
* extra cost   - the default deep model answers a light/writing request (fallback or misroute)
* lateral      - light request answered by the writing model

Usage (from the repository root, with the agent virtual environment):
    src/agent/.venv/Scripts/python.exe scripts/eval_routing.py
    src/agent/.venv/Scripts/python.exe scripts/eval_routing.py --thresholds 0.5,0.6,0.7,0.8,0.9
    src/agent/.venv/Scripts/python.exe scripts/eval_routing.py --dataset my-cases.jsonl --output result.json

The project endpoint is read from FOUNDRY_PROJECT_ENDPOINT / AZURE_AI_PROJECT_ENDPOINT, or from
``azd env get-values`` when neither is set.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from azure.identity.aio import DefaultAzureCredential

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_ROOT = REPO_ROOT / "src" / "agent"
sys.path.insert(0, str(AGENT_ROOT))

from agent_core.routing import ABSTAIN, DecisionRouter, choose_model, decision_endpoint  # noqa: E402
from agent_core.web_research import is_rate_limited  # noqa: E402

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_ERROR = 2

TIERS = ("light", "writing", "deep")
DEFAULT_TIER = "deep"
# A weaker model answering than expected; lateral moves (light -> writing) are not counted.
QUALITY_RISK = {("deep", "light"), ("deep", "writing"), ("writing", "light")}
MAX_ATTEMPTS = 4

logger = logging.getLogger(__name__)


def load_cases(path: Path) -> list[dict[str, Any]]:
    """Read JSONL cases with ``id``, ``text``, ``expected`` and optional ``previous``."""
    cases = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        case = json.loads(line)
        if case.get("expected") not in TIERS or not str(case.get("text", "")).strip():
            raise ValueError(f"{path.name}:{number}: needs text and expected in {TIERS}")
        cases.append(case)
    return cases


def project_endpoint() -> str:
    """Project endpoint from the environment or the selected azd environment."""
    for name in ("FOUNDRY_PROJECT_ENDPOINT", "AZURE_AI_PROJECT_ENDPOINT"):
        if os.environ.get(name, "").strip():
            return os.environ[name].strip()
    env = {**os.environ, "AZURE_DEV_USER_AGENT": "microsoft_foundry_skill"}
    out = subprocess.run(["azd", "env", "get-values"], capture_output=True, text=True, check=True, cwd=REPO_ROOT, env=env).stdout
    values = {k: v.strip().strip('"') for k, v in (line.split("=", 1) for line in out.splitlines() if "=" in line)}
    endpoint = values.get("FOUNDRY_PROJECT_ENDPOINT") or values.get("AZURE_AI_PROJECT_ENDPOINT")
    if not endpoint:
        raise RuntimeError("FOUNDRY_PROJECT_ENDPOINT is not set in the azd environment.")
    return endpoint


def outcome(expected: str, effective: str) -> str:
    if effective == expected:
        return "correct"
    if (expected, effective) in QUALITY_RISK:
        return "quality_risk"
    if effective == DEFAULT_TIER:
        return "extra_cost"
    return "lateral"


def evaluate_threshold(results: list[dict[str, Any]], threshold: float) -> dict[str, Any]:
    """Replay classifications through the agent's decision rule at ``threshold``."""
    identity = {tier: tier for tier in TIERS}
    counts: Counter[str] = Counter()
    routed = 0
    for r in results:
        if r.get("error"):
            effective, reason = DEFAULT_TIER, "error"
        else:
            effective, reason = choose_model(r["tier"], r["confidence"], identity, DEFAULT_TIER, threshold)
        routed += reason == "routed"
        counts[outcome(r["expected"], effective)] += 1
    total = len(results) or 1
    return {
        "threshold": threshold,
        "accuracy": counts["correct"] / total,
        "quality_risk": counts["quality_risk"] / total,
        "extra_cost": counts["extra_cost"] / total,
        "lateral": counts["lateral"] / total,
        "routed": routed / total,
    }


def recommend(rows: list[dict[str, Any]], max_quality_risk: float, min_threshold: float) -> dict[str, Any] | None:
    """Middle of the most accurate thresholds whose quality-risk rate stays within the limit.

    Thresholds below ``min_threshold`` are reported but never recommended: below 0.5 the chosen tier is
    not more likely than the others combined, so a "correct" result there is closer to luck. Thresholds
    with equal accuracy form a plateau; its middle keeps a margin from the cases just above and below it.
    """
    allowed = [row for row in rows if row["quality_risk"] <= max_quality_risk and row["threshold"] >= min_threshold]
    if not allowed:
        return None
    best = max(row["accuracy"] for row in allowed)
    plateau = sorted((row for row in allowed if row["accuracy"] == best), key=lambda row: row["threshold"])
    return plateau[(len(plateau) - 1) // 2]


async def classify_all(router: DecisionRouter, cases: list[dict[str, Any]], concurrency: int) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(concurrency)

    async def one(case: dict[str, Any]) -> dict[str, Any]:
        base = {"id": case.get("id"), "expected": case["expected"], "text": case["text"]}
        async with semaphore:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    tier, confidence = await router.classify(case["text"], case.get("previous", ""))
                    return {**base, "tier": tier, "confidence": round(confidence, 4)}
                except Exception as e:  # noqa: BLE001
                    if not is_rate_limited(e) or attempt == MAX_ATTEMPTS:
                        return {**base, "error": f"{type(e).__name__}: {e}"[:300]}
                    await asyncio.sleep(2.0 * 2 ** (attempt - 1) + random.uniform(0, 1))
        return {**base, "error": "unreachable"}

    return await asyncio.gather(*(one(case) for case in cases))


def print_report(results: list[dict[str, Any]], rows: list[dict[str, Any]], best: dict[str, Any] | None, max_quality_risk: float) -> None:
    labels = (*TIERS, ABSTAIN, "error")
    confusion: Counter[tuple[str, str]] = Counter((r["expected"], r.get("tier") or "error") for r in results)
    raw = sum(r.get("tier") == r["expected"] for r in results) / (len(results) or 1)
    print(f"\ncases: {len(results)}  raw classification accuracy: {raw:.1%}")
    print("\nconfusion (rows = expected, columns = classified)")
    print(f"{'':10}" + "".join(f"{label:>13}" for label in labels))
    for expected in TIERS:
        print(f"{expected:10}" + "".join(f"{confusion[(expected, label)]:>13}" for label in labels))
    print("\nthreshold  accuracy  quality_risk  extra_cost  lateral  routed")
    for row in rows:
        print(
            f"{row['threshold']:>9.2f}  {row['accuracy']:>8.1%}  {row['quality_risk']:>12.1%}"
            f"  {row['extra_cost']:>10.1%}  {row['lateral']:>7.1%}  {row['routed']:>6.1%}"
        )
    misses = [r for r in results if r.get("tier") != r["expected"]]
    if misses:
        print("\nmisclassified (expected -> classified, confidence)")
        for r in misses:
            print(f"  {r['id']}: {r['expected']} -> {r.get('tier') or r.get('error')} ({r.get('confidence', '-')})  {r['text'][:60]}")
    top = max((row["threshold"] for row in rows), default=0.0)
    unsure = sorted((r for r in results if r.get("confidence") is not None and r["confidence"] < top), key=lambda r: r["confidence"])
    if unsure:
        print(f"\nlow confidence (< {top:.2f}; these fall back to the default model at higher thresholds)")
        for r in unsure:
            print(f"  {r['id']}: {r['expected']} -> {r['tier']} ({r['confidence']:.2f})  {r['text'][:60]}")
    if best:
        print(f"\nrecommended ROUTER_MIN_CONFIDENCE: {best['threshold']:.2f} (accuracy {best['accuracy']:.1%}, quality_risk {best['quality_risk']:.1%})")
    else:
        print(f"\nno allowed threshold keeps quality_risk <= {max_quality_risk:.1%}; refine the router criteria or labels.")


def create_parser() -> argparse.ArgumentParser:
    """Create and configure argument parser."""
    parser = argparse.ArgumentParser(description="Evaluate the Microsoft-Decision model router.")
    parser.add_argument("--dataset", type=Path, default=AGENT_ROOT / "datasets" / "routing-cases.jsonl")
    parser.add_argument("--deployment", default=os.environ.get("ROUTER_MODEL_DEPLOYMENT_NAME", "decision-1.1"))
    parser.add_argument("--thresholds", default="0.5,0.6,0.7,0.8,0.9,0.95")
    parser.add_argument("--max-quality-risk", type=float, default=0.02, help="Allowed share of turns answered by a weaker model than expected.")
    parser.add_argument("--min-threshold", type=float, default=0.5, help="Lowest threshold that may be recommended.")
    parser.add_argument("--concurrency", type=int, default=4, help="Parallel requests (the deployment allows 60 per minute).")
    parser.add_argument("--output", type=Path, help="JSON result path (default: src/agent/results/routing-eval-<timestamp>.json).")
    return parser


async def run(args: argparse.Namespace) -> int:
    """Classify the dataset and print the threshold report."""
    cases = load_cases(args.dataset)
    thresholds = sorted({float(t) for t in args.thresholds.split(",") if t.strip()})
    endpoint = decision_endpoint(project_endpoint())
    async with DefaultAzureCredential() as credential:
        router = DecisionRouter(endpoint, args.deployment, credential)
        try:
            results = await classify_all(router, cases, max(1, args.concurrency))
        finally:
            await router.close()

    rows = [evaluate_threshold(results, t) for t in thresholds]
    best = recommend(rows, args.max_quality_risk, args.min_threshold)
    print_report(results, rows, best, args.max_quality_risk)

    output = args.output or AGENT_ROOT / "results" / f"routing-eval-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = {"dataset": args.dataset.name, "deployment": args.deployment, "thresholds": rows, "recommended": best, "results": results}
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"saved: {output}")
    errors = sum(1 for r in results if r.get("error"))
    if errors:
        logger.error("%d case(s) failed to classify", errors)
        return EXIT_FAILURE
    return EXIT_SUCCESS


def main() -> int:
    """Main entry point with error handling."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    try:
        return asyncio.run(run(create_parser().parse_args()))
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as e:
        logger.error("%s", e)
        return EXIT_ERROR
    except Exception as e:  # noqa: BLE001
        logger.exception("Routing evaluation failed: %s", e)
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
