"""Run the app-server budget workload and check it against budgets.toml.

uv run python -m scripts.perf.budget run [--runtime local --runtime target] [--update --runs 5]
uv run python -m scripts.perf.budget check <report.json>... [--update]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from scripts.perf.budget.check import (
    MIN_UPDATE_RUNS,
    Violation,
    check,
    dropped_gates,
    load_budgets,
    render,
    run_globs,
    summary,
    updated_limits,
)
from scripts.perf.budget.workload import RUNTIMES, run_workload

BUDGETS = Path(__file__).with_name("budgets.toml")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.perf.budget", description=__doc__
    )
    parser.add_argument("command", choices=["run", "check"])
    parser.add_argument(
        "reports", nargs="*", type=Path, help="check: the reports to check"
    )
    parser.add_argument("--budgets", type=Path, default=BUDGETS)
    parser.add_argument("--out", type=Path, help="run: write the report here")
    parser.add_argument("--summary", type=Path, help="write a Markdown summary here")
    parser.add_argument(
        "--python", default=sys.executable, help="the app server's interpreter"
    )
    parser.add_argument(
        "--pythonpath",
        help="PYTHONPATH for the app server (default: this script's vibe/ tree)",
    )
    parser.add_argument(
        "--keep", type=Path, help="run: keep each run's home, project and logs here"
    )
    parser.add_argument(
        "--runtime",
        action="append",
        choices=sorted(RUNTIMES),
        help="run: the runtime sessions run on (repeat to compare; default local)",
    )
    parser.add_argument(
        "--update", action="store_true", help="rewrite the limits from the runs"
    )
    parser.add_argument(
        "--runs", type=int, default=1, help="run: how many runs (the worst one counts)"
    )
    args = parser.parse_args(argv)
    try:
        budgets = load_budgets(args.budgets) if args.budgets.exists() else {}
    except (OSError, ValueError) as error:
        print(f"cannot read {args.budgets}: {error}", file=sys.stderr)
        return 2

    if args.command == "check":
        if not args.reports:
            parser.error("check needs a report")
        reports = []
        for path in args.reports:
            try:
                loaded = json.loads(path.read_text())
                read = loaded if isinstance(loaded, list) else [loaded]
                for report in read:
                    _check_shape(report)
            except (OSError, ValueError) as error:
                print(f"cannot read {path}: {error}", file=sys.stderr)
                return 2
            reports.extend(read)
    else:
        reports = [
            run_workload(
                python=args.python,
                pythonpath=args.pythonpath,
                runtime=runtime,
                keep=args.keep / f"{runtime}-{index}" if args.keep else None,
            )
            for runtime in args.runtime or ["local"]
            for index in range(args.runs)
        ]
        if args.out:
            args.out.write_text(
                json.dumps(reports if len(reports) > 1 else reports[0], indent=1)
            )

    if args.update:
        update = updated_limits(reports, budgets)
        if dropped := dropped_gates(budgets, update):
            for phase in dropped:
                print(
                    f"Not updated: {phase} has an outside:bytes_written limit and"
                    " these reports measured none (no /proc/<pid>/io, e.g. on"
                    " macOS). Recalibrate from the CI lanes' reports (see the"
                    " README).",
                    file=sys.stderr,
                )
            return 2
        args.budgets.write_text(render(budgets, update))
        updated = [
            *(f"{r}/{p}" for r, phases in update.phases.items() for p in phases),
            *(f"{r}/run" for r in update.run),
        ]
        print(f"Updated {args.budgets}: {', '.join(updated) or 'no phase'}.")
        for phase in update.kept:
            print(
                f"Not updated: {phase}; it needs {MIN_UPDATE_RUNS} runs that settled,"
                " had no failed request and saw what their runtime expects (in every"
                " phase, for the run).",
                file=sys.stderr,
            )
        return 1 if update.kept else 0

    violations = [v for report in reports for v in check(report, budgets)]
    text = summary(reports, violations, run_globs(budgets))
    if args.summary:
        args.summary.write_text(text + "\n")
    print(text)
    for report in reports:
        sources = ", ".join(
            f"{k} from {v}" for k, v in report.get("sources", {}).items()
        )
        print(
            f"\n{report.get('runtime', 'local')}: {sources or 'sources not recorded'}"
        )
    return _verdict(reports, violations, args.budgets)


def _verdict(
    reports: list[dict[str, Any]], violations: list[Violation], budgets: Path
) -> int:
    """Say what to do about the reports' outcome; 1 when any failed."""
    stopped = [report for report in reports if report.get("stopped")]
    for report in stopped:
        # The phases it never reached fail as missing: no number to raise.
        workload = (
            f"{report.get('runtime', 'local')} workload"
            if len(reports) > 1
            else "workload"
        )
        print(
            f"\nThe {workload} stopped early ({report['stopped']}): no budget was"
            " compared for the phases after it.",
            file=sys.stderr,
        )
    if stopped:
        return 1
    if violations:
        shown = (
            budgets.relative_to(Path.cwd())
            if budgets.is_relative_to(Path.cwd())
            else budgets
        )
        print(
            f"\n{len(violations)} budget(s) exceeded. If the extra work is intended,"
            f" raise the number in {shown} (or recalibrate from the CI lanes' reports,"
            " see the README) so reviewers see it.",
            file=sys.stderr,
        )
        return 1
    return 0


def _check_shape(report: object) -> None:
    phases = report.get("phases") if isinstance(report, dict) else None
    if not isinstance(phases, dict):
        raise ValueError("not a budget report: no phases")
    for name, phase in phases.items():
        after = phase.get("after") if isinstance(phase, dict) else None
        if not isinstance(after, dict) or not isinstance(after.get("counts"), dict):
            raise ValueError(f"phase {name} has no counts")


if __name__ == "__main__":
    sys.exit(main())
