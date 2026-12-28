#!/usr/bin/env python3
"""AimRank eval gate: fail a pull request when the candidate version is worse.

Reads the paired comparison of two variants on one eval suite
(``GET /api/v1/eval/suites/{suite_id}/compare``) and turns it into an exit code
plus a markdown summary. Standard library only, so CI needs no install step.

The gate fails when
  * the candidate is worse: the 95% interval on the mean per-task difference
    lies below zero (the endpoint's ``candidate_worse`` verdict);
  * fewer tasks are paired than ``--min-paired-tasks`` (at least 2, the
    fewest that give an interval): a gate that cannot tell does not pass;
  * the baseline was graded on a task the candidate has no graded run on (a
    crash, or a human grade still pending), so the task cannot hide by missing;
  * with ``--fail-on-new-failures``: any task newly fails (passed every
    baseline run, no candidate run) or got significantly worse on its own
    (Holm-adjusted per-task test).
"No significant difference" passes: the gate asks "is it shown worse?", not
"is it shown better?".

Exit codes: 0 pass, 1 gate failed, 2 error (usage, auth, network, a response
the gate does not understand). An error never passes.

    AIMRANK_API_KEY=ak_... python aimrank_eval_gate.py \\
        --suite-id <id> --baseline main --candidate "$GITHUB_SHA"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import List, Optional

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
DEFAULT_BASE_URL = "https://app.aimrank.io"
# The endpoint gives no interval below two paired tasks.
MIN_PAIRED_TASKS = 2
VERDICTS = ("candidate_better", "candidate_worse", "no_significant_difference",
            "insufficient_data")
_REQUIRED = ("verdict", "n_tasks_paired", "mean_diff", "ci", "tasks",
             "tasks_only_in_baseline", "baseline_variant", "candidate_variant")
_MAX_ROWS = 25


class GateError(Exception):
    """The gate cannot decide: bad input, or a response it does not understand."""


@dataclass
class Decision:
    passed: bool
    reasons: List[str] = field(default_factory=list)   # why it failed
    notes: List[str] = field(default_factory=list)     # worth reading, not failing


def broken_tasks(payload: dict) -> list:
    """Tasks that newly fail or regressed significantly on their own, worst first."""
    return [t for t in payload["tasks"]
            if t.get("newly_failing") or t.get("change") == "regressed"]


def _fmt(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:+.3f}"


def _ci(payload: dict) -> str:
    ci = payload.get("ci")
    return "no interval" if not ci else f"95% CI [{ci[0]:+.3f}, {ci[1]:+.3f}]"


def _name(t: dict) -> str:
    return t.get("task_name") or t["task_id"]


def decide(payload: dict, fail_on_new_failures: bool = False,
           min_paired_tasks: int = MIN_PAIRED_TASKS) -> Decision:
    missing = [k for k in _REQUIRED if k not in payload]
    if missing:
        raise GateError(f"compare response lacks {', '.join(missing)}")
    if payload["verdict"] not in VERDICTS:
        raise GateError(f"unknown verdict {payload['verdict']!r}")
    if min_paired_tasks < MIN_PAIRED_TASKS:
        raise GateError(f"--min-paired-tasks must be at least {MIN_PAIRED_TASKS}")
    if fail_on_new_failures and "n_newly_failing" not in payload:
        raise GateError("the server does not report newly failing tasks; "
                        "it is older than this gate")

    d = Decision(passed=True)
    n = payload["n_tasks_paired"]
    if payload["verdict"] == "insufficient_data" or n < min_paired_tasks:
        d.reasons.append(f"not enough evidence: {n} paired task(s), "
                         f"the gate needs at least {min_paired_tasks}")
    if payload["verdict"] == "candidate_worse":
        d.reasons.append(f"candidate is worse: mean difference {_fmt(payload['mean_diff'])} "
                         f"per task, {_ci(payload)} excludes zero")
    skipped = payload["tasks_only_in_baseline"]
    if skipped:
        d.reasons.append(f"candidate has no graded run on {len(skipped)} task(s) the "
                         f"baseline was graded on: {', '.join(skipped[:5])}"
                         + (" ..." if len(skipped) > 5 else ""))
    broken = broken_tasks(payload)
    if broken:
        line = (f"{len(broken)} task(s) newly fail or got significantly worse: "
                + ", ".join(_name(t) for t in broken[:5]) + (" ..." if len(broken) > 5 else ""))
        (d.reasons if fail_on_new_failures else d.notes).append(line)
    if payload["verdict"] == "no_significant_difference":
        d.notes.append(f"no clear difference: {_ci(payload)} includes zero")
    d.passed = not d.reasons
    return d


def render_markdown(payload: dict, decision: Decision) -> str:
    b, c = payload["baseline_variant"], payload["candidate_variant"]
    head = "PASS" if decision.passed else "FAIL"
    lines = [
        f"## AimRank eval gate: {head}",
        "",
        f"`{c}` (candidate) against `{b}` (baseline), metric `{payload.get('metric')}`"
        f" k={payload.get('k')}, on suite `{payload.get('suite_id')}`.",
        "",
        "| | |", "|---|---|",
        f"| Verdict | `{payload['verdict']}` |",
        f"| Paired tasks | {payload['n_tasks_paired']} |",
        f"| Mean per task (baseline → candidate) | "
        f"{_num(payload.get('mean_baseline'))} → {_num(payload.get('mean_candidate'))} |",
        f"| Mean difference | {_fmt(payload['mean_diff'])}, {_ci(payload)} |",
        f"| Tasks newly failing / significantly worse / significantly better (per task, Holm) | "
        f"{payload.get('n_newly_failing', 'n/a')} / {payload.get('n_regressed', 'n/a')}"
        f" / {payload.get('n_improved', 'n/a')} |",
    ]
    cl = payload.get("cost_latency") or {}
    if cl:
        lines.append(f"| Cost and latency | {_cost(cl.get('baseline'))} → {_cost(cl.get('candidate'))} |")
    lines.append("")
    for r in decision.reasons:
        lines.append(f"- **Fails:** {r}")
    for n in decision.notes:
        lines.append(f"- Note: {n}")
    tasks = payload["tasks"]
    if tasks:
        lines += ["", f"### Tasks, worst first ({min(len(tasks), _MAX_ROWS)} of {len(tasks)})", "",
                  "| Task | Baseline passed | Candidate passed | Change | Holm p |",
                  "|---|---|---|---|---|"]
        for t in tasks[:_MAX_ROWS]:
            change = "newly failing" if t.get("newly_failing") else t.get("change", "")
            lines.append(f"| {_cell(_name(t))} | {t['baseline_c']}/{t['baseline_n']} | "
                         f"{t['candidate_c']}/{t['candidate_n']} | {change} | "
                         f"{t['p_value_holm']:.3f} |")
    if payload.get("ci_method"):
        lines += ["", f"<sub>Interval: {payload['ci_method']}</sub>"]
    return "\n".join(lines) + "\n"


def _num(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def _cost(side: Optional[dict]) -> str:
    # Unknown cost or latency is reported as unknown, never as zero.
    if not side:
        return "unknown"
    eur, ms = side.get("cost_eur_mean"), side.get("latency_ms_p95")
    return (f"€{eur:.4f}/run" if eur is not None else "cost unknown") + ", " + \
           (f"p95 {ms:.0f} ms" if ms is not None else "latency unknown")


def _cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def fetch_compare(base_url: str, api_key: str, suite_id: str, baseline: str,
                  candidate: str, k: int = 1, metric: Optional[str] = None,
                  timeout: float = 60) -> dict:
    params = {"baseline": baseline, "candidate": candidate, "k": k}
    if metric:
        params["metric"] = metric
    url = (f"{base_url.rstrip('/')}/api/v1/eval/suites/"
           f"{urllib.parse.quote(suite_id, safe='')}/compare?{urllib.parse.urlencode(params)}")
    req = urllib.request.Request(url, headers={"X-API-Key": api_key,
                                               "Accept": "application/json",
                                               "User-Agent": "aimrank-eval-gate"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code == 404:
            raise GateError(f"suite {suite_id} not found, or this API key cannot see it (404)")
        raise GateError(f"compare returned HTTP {e.code}: {detail}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise GateError(f"could not reach {base_url}: {e}")
    except json.JSONDecodeError:
        raise GateError("compare did not return JSON")


def _append(path: Optional[str], text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aimrank-eval-gate",
        description="Fail CI when a candidate agent version does worse than the "
                    "baseline on an AimRank eval suite.")
    p.add_argument("--suite-id")
    p.add_argument("--baseline", help="variant label of the baseline, e.g. main")
    p.add_argument("--candidate", help="variant label of the candidate, e.g. the PR's sha")
    p.add_argument("--api-key", default=os.environ.get("AIMRANK_API_KEY"),
                   help="defaults to $AIMRANK_API_KEY (prefer the variable: argv is visible)")
    p.add_argument("--base-url", default=os.environ.get("AIMRANK_BASE_URL") or DEFAULT_BASE_URL)
    p.add_argument("--k", type=int, default=1)
    p.add_argument("--metric", choices=["pass_pow_k", "pass_at_k", "pass_at_1"])
    p.add_argument("--fail-on-new-failures", action="store_true",
                   help="also fail when any task newly fails or regresses significantly")
    p.add_argument("--min-paired-tasks", type=int, default=MIN_PAIRED_TASKS)
    p.add_argument("--summary-file", help="also write the markdown summary here")
    p.add_argument("--payload-file", help="read a saved compare response instead of calling the API")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.payload_file:
            with open(args.payload_file, encoding="utf-8") as f:
                payload = json.load(f)
        else:
            if not (args.suite_id and args.baseline and args.candidate):
                raise GateError("--suite-id, --baseline and --candidate are required")
            if not args.api_key:
                raise GateError("no API key: set AIMRANK_API_KEY")
            payload = fetch_compare(args.base_url, args.api_key, args.suite_id,
                                    args.baseline, args.candidate, k=args.k, metric=args.metric)
        decision = decide(payload, fail_on_new_failures=args.fail_on_new_failures,
                          min_paired_tasks=args.min_paired_tasks)
    except (GateError, OSError, ValueError) as e:
        print(f"aimrank-eval-gate: error: {e}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=AimRank eval gate::{e}", file=sys.stderr)
        _append(os.environ.get("GITHUB_OUTPUT"), "passed=false\nverdict=error\n")
        return EXIT_ERROR

    md = render_markdown(payload, decision)
    print(md)
    _append(os.environ.get("GITHUB_STEP_SUMMARY"), md)
    if args.summary_file:
        with open(args.summary_file, "w", encoding="utf-8") as f:
            f.write(md)
    ci = payload.get("ci") or [None, None]
    _append(os.environ.get("GITHUB_OUTPUT"),
            f"passed={'true' if decision.passed else 'false'}\n"
            f"verdict={payload['verdict']}\n"
            f"mean-diff={payload['mean_diff'] if payload['mean_diff'] is not None else ''}\n"
            f"ci-low={ci[0] if ci[0] is not None else ''}\n"
            f"ci-high={ci[1] if ci[1] is not None else ''}\n"
            f"n-tasks-paired={payload['n_tasks_paired']}\n")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for r in decision.reasons:
            print(f"::error title=AimRank eval gate::{r}", file=sys.stderr)
    return EXIT_PASS if decision.passed else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
