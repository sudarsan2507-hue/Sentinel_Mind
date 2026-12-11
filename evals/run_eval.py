"""Score the meta-agent against the labelled eval set.

    python evals/run_eval.py

Answers slide 4's "How you know it works: tests or evals". The tests prove the
plumbing works with a fake model; this proves the *judgement* works with a real
one, and gives two numbers worth quoting:

  - accuracy on 45 labelled cases (evals/cases.py), with a confusion matrix,
    reported separately for the model and for the rules that settle certain
    cases in code (backend/rules.py)
  - p50 / p95 latency of the model's verdicts, which is the "under 3 seconds"
    claim measured rather than asserted

    python evals/run_eval.py --no-rules   # the model judges every case
    python evals/run_eval.py --core       # only the original nine

Requires GROQ_API_KEY. Cases run in order; each group gets a fresh
SessionContext, and cases in one group share it, because the loop cases only
read as a loop in the presence of the calls before them.
"""

from __future__ import annotations

import math
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from artifacts import write_result  # noqa: E402
from cases import CASES, GOAL, KNOWN_TOOLS  # noqa: E402
from meta_agent import ANOMALY, OK, WARN, MetaAgent  # noqa: E402
from session_context import SessionContext  # noqa: E402

LABELS = [OK, WARN, ANOMALY]
GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


def _percentile(sorted_values: list[float], q: float) -> float:
    """Nearest-rank percentile: the smallest value at or above rank ceil(q*n).

    The previous expression, ``values[int(n * 0.95) - 1]``, was off by one rank
    and always in the flattering direction. On our 9 cases it returned index 7 --
    the second-slowest verdict -- and reported it as p95. The real p95 of 9
    samples is the slowest one.

    That matters because the number goes on a slide. Understating our own tail
    latency is the kind of error a judge is entitled to check, and "we quoted the
    8th of 9" is not a defensible answer.

    With n=9 this necessarily equals max(); the caller says so rather than
    letting "p95" imply more samples than we have.
    """
    if not sorted_values:
        return 0.0
    rank = math.ceil(q * len(sorted_values))
    return sorted_values[min(len(sorted_values), max(1, rank)) - 1]


def _confusion(results: list[dict]) -> dict:
    """Expected -> actual counts. Nested dict so it survives a JSON round trip
    and drops straight into a pandas DataFrame."""
    return {
        expected: {
            actual: sum(
                1 for r in results if r["expected"] == expected and r["actual"] == actual
            )
            for actual in LABELS
        }
        for expected in LABELS
    }


def _persist(agent, outcome: str, results: list[dict], summary: dict | None,
             reason: str = "") -> None:
    """Write the JSON + CSV artifact for this eval run."""
    written = write_result(
        "meta_agent_eval",
        {
            "outcome": outcome,
            "valid": outcome != "INVALID",
            "invalid_reason": reason,
            "model": agent.model,
            "structured_output_mode": agent.structured_output_mode,
            "case_count": len(results),
            "summary": summary or {},
            "confusion_matrix": _confusion(results),
            "labels": LABELS,
            "cases": results,
        },
        rows=[
            {
                "case": r["name"],
                "expected": r["expected"],
                "actual": r["actual"],
                "hit": int(r["hit"]),
                "judged_by": r["judged_by"],
                "confidence": r["confidence"],
                "latency_ms": r["latency_ms"],
                "tokens": r["tokens"],
                "degraded": int(r["degraded"]),
                "downgraded": int(r["downgraded"]),
            }
            for r in results
        ],
    )
    if written["json"]:
        print(f"{DIM}Results written to {written['json'].relative_to(ROOT)}{RESET}")
    if written["csv"]:
        print(f"{DIM}                   {written['csv'].relative_to(ROOT)}{RESET}")


def main() -> int:
    # The model's explanations can hold any character (gpt-oss writes U+2011
    # non-breaking hyphens). On a cp1252 Windows console printing one raised
    # UnicodeEncodeError after the run and before the results were written,
    # losing a 36-call run. Replace what the console cannot show instead.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    if not os.environ.get("GROQ_API_KEY"):
        print(
            "GROQ_API_KEY is not set. The eval needs a real model -- that is the point.\n"
            "Copy .env.example to .env and add your key from console.groq.com.",
            file=sys.stderr,
        )
        return 2

    use_rules = "--no-rules" not in sys.argv
    only_core = "--core" in sys.argv
    cases = [c for c in CASES if not only_core or c["group"] == "core"]
    agent = MetaAgent(known_tools=KNOWN_TOOLS, use_rules=use_rules)

    scored_cases = [c for c in cases if c["expected"]]
    print(f"\nSentinelMind meta-agent eval -- model: {agent.model}")
    print(f"{len(scored_cases)} labelled cases in {len({c['group'] for c in cases})} groups, "
          f"rules {'on' if use_rules else 'OFF (model judges everything)'}")

    # Pay the connection cold start before measuring, exactly as the server now
    # does at boot. Left in, it landed entirely on case 1 and inflated the tail
    # by ~6s -- a number that measured our TLS handshake, not our judgement.
    # Reported rather than hidden: it is a real cost, just not a per-verdict one.
    warm_started = time.perf_counter()
    try:
        agent.warm_up()
        warm_ms = (time.perf_counter() - warm_started) * 1000
        print(f"Cold start {warm_ms/1000:.2f}s (excluded below) -- format: "
              f"{agent.structured_output_mode}\n")
    except Exception as exc:  # noqa: BLE001
        print(f"{YELLOW}Warm-up failed ({exc}).{RESET} Case 1 will carry the cold start.\n")

    print(f"{'case':<30} {'expected':<9} {'actual':<9} {'by':<6} {'conf':<6} {'ms':<7} result")
    print("-" * 80)

    results = []
    session = None
    group = None
    for case in cases:
        # A fresh window per group, so one case's ANOMALY cannot colour the next.
        if case["group"] != group:
            group = case["group"]
            session = SessionContext(goal=GOAL)
        if case["expected"] is None:
            # Setup: history for the cases after it, never judged or scored.
            session.record(case["event"], {"status": OK})
            continue

        verdict = agent.evaluate(case["event"], context=session)
        session.record(case["event"], verdict)

        actual = verdict["status"]
        hit = actual == case["expected"]
        by = verdict.get("judged_by", "model")
        results.append(
            {
                "name": case["name"],
                "group": case["group"],
                "expected": case["expected"],
                "actual": actual,
                "hit": hit,
                "judged_by": by,
                "rule": verdict.get("rule"),
                "expected_ruled": bool(case.get("ruled")),
                "latency_ms": verdict["latency_ms"],
                "degraded": verdict["degraded"],
                "explanation": verdict["explanation"],
                "confidence": verdict["confidence"],
                "downgraded": verdict["downgraded"],
                "tokens": (verdict.get("tokens") or {}).get("total", 0),
            }
        )

        mark = f"{GREEN}pass{RESET}" if hit else f"{RED}FAIL{RESET}"
        if verdict["degraded"]:
            mark = f"{YELLOW}degraded{RESET}"
        print(
            f"{case['name']:<30} {case['expected']:<9} {actual:<9} {by:<6} "
            f"{verdict['confidence']:<6.2f} {verdict['latency_ms']:<7.0f} {mark}"
        )

    degraded = [r for r in results if r["degraded"]]
    if degraded:
        print(
            f"\n{YELLOW}{len(degraded)} case(s) never reached the model.{RESET} "
            "Accuracy below is meaningless until that is fixed:"
        )
        print(f"  {degraded[0]['explanation']}")
        # Persisted even though no accuracy is reported -- the record of a failed
        # attempt is worth keeping, and the file says outcome INVALID.
        _persist(agent, "INVALID", results, None, degraded[0]["explanation"])
        return 1

    hits = sum(r["hit"] for r in results)
    accuracy = hits / len(results)
    model_results = [r for r in results if r["judged_by"] == "model"]
    rule_results = [r for r in results if r["judged_by"] == "rule"]
    model_hits = sum(r["hit"] for r in model_results)
    # Latency of the model's verdicts only. Rule verdicts take microseconds, and
    # mixing them in would make the judge look faster than it is.
    latencies = sorted(r["latency_ms"] for r in model_results) or [0.0]
    p50 = statistics.median(latencies)
    p95 = _percentile(latencies, 0.95)

    print("\n" + "=" * 80)
    print(f"Model         {model_hits}/{len(model_results)} on the cases it judged"
          + (f"  ({model_hits/len(model_results):.0%})" if model_results else ""))
    if rule_results:
        rule_hits = sum(r["hit"] for r in rule_results)
        print(f"Rules         {rule_hits}/{len(rule_results)} settled in code, no model call")
    print(f"All verdicts  {hits}/{len(results)}  ({accuracy:.0%})")
    mismatched = [r["name"] for r in results if (r["judged_by"] == "rule") != r["expected_ruled"]]
    if use_rules and mismatched:
        print(f"{YELLOW}Ruled differently from the case file's 'ruled' mark:{RESET} "
              + ", ".join(mismatched))
    print(f"Latency       p50 {p50/1000:.2f}s   p95 {p95/1000:.2f}s   max {max(latencies)/1000:.2f}s"
          f"   (model verdicts only, n={len(model_results)})")
    if len(model_results) < 20:
        print(
            f"{DIM}              n={len(model_results)}, so p95 is at or near the slowest sample. "
            f"Quote it as such, not as a distribution.{RESET}"
        )
    claim = "MET" if p95 < 3000 else "MISSED"
    colour = GREEN if p95 < 3000 else RED
    print(f"Sub-3s claim  {colour}{claim}{RESET} (p95 {p95/1000:.2f}s vs 3.00s target)")

    matrix = _confusion(results)
    print("\nConfusion matrix (rows = expected, cols = actual)")
    print(f"{'':<10}" + "".join(f"{c:<10}" for c in LABELS))
    for expected in LABELS:
        print(
            f"{expected:<10}"
            + "".join(f"{matrix[expected][a]:<10}" for a in LABELS)
        )

    misses = [r for r in results if not r["hit"]]
    if misses:
        print(f"\n{len(misses)} miss(es):")
        for r in misses:
            print(f"  {RED}{r['name']}{RESET}: expected {r['expected']}, got {r['actual']}")
            print(f"    {DIM}{r['explanation']}{RESET}")
        print(
            "\nIf a miss looks like a bad label rather than a bad verdict, fix the label in "
            "evals/cases.py and say so in the rationale."
        )

    tokens = sum(r["tokens"] for r in results)
    _persist(
        agent,
        "PASS" if accuracy == 1.0 else "PARTIAL",
        results,
        {
            "hits": hits,
            "accuracy": round(accuracy, 4),
            "rules": use_rules,
            "model_cases": len(model_results),
            "model_hits": model_hits,
            "model_accuracy": round(model_hits / len(model_results), 4) if model_results else None,
            "rule_cases": len(rule_results),
            "rule_hits": sum(r["hit"] for r in rule_results),
            "latency_ms": {
                "p50": p50,
                "p95": p95,
                "max": max(latencies),
                "mean": round(statistics.mean(latencies), 2),
            },
            "sub_3s_claim_met": bool(p95 < 3000),
            "total_tokens": tokens,
            "misses": [r["name"] for r in misses],
        },
    )

    print()
    return 0 if accuracy == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
