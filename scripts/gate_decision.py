"""Approve, reject, or redo a workflow parked at a configured human intervention gate."""

from __future__ import annotations

import argparse
import asyncio


async def _decide(issue_key: str, *, gate: str, verdict: str, actor: str) -> int:
    from services.orchestration.gate_decision import GateVerdict, run_gate_decision

    result = await run_gate_decision(
        issue_key, gate=gate, verdict=GateVerdict(verdict), actor=actor
    )
    print(f"[gate] {result.message}")
    return 0 if result.resumed else 1


def main() -> int:
    from scripts.operator_identity import local_operator

    parser = argparse.ArgumentParser(
        description="Decide a workflow parked at a configured human intervention gate."
    )
    parser.add_argument(
        "issue", help="Jira issue key parked at a human gate, for example ADSER-24."
    )
    parser.add_argument(
        "--gate", required=True, help="Name of the human gate to resolve, for example plan."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--approve", action="store_true", help="Approve the gate and continue the run."
    )
    group.add_argument("--reject", action="store_true", help="Reject the gate and cancel the run.")
    group.add_argument(
        "--redo",
        action="store_true",
        help="Rerun the parked stage on the current version and configuration.",
    )
    args = parser.parse_args()
    verdict = "approve" if args.approve else "reject" if args.reject else "redo"
    return asyncio.run(_decide(args.issue, gate=args.gate, verdict=verdict, actor=local_operator()))


if __name__ == "__main__":
    raise SystemExit(main())
