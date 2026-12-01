"""Run the app-server budget workload and check it against budgets.toml.

uv run python -m scripts.perf.budget run [--runtime local --runtime target] [--update --runs 5]
uv run python -m scripts.perf.budget check <report.json>... [--update]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from scripts.perf.budget.check import (
    MIN_UPDATE_RUNS,
    check,
    load_budgets,
    render,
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

    if args.command == "check":
        if not args.reports:
            parser.error("check needs a report")
        reports = []
        for path in args.reports:
            loaded = json.loads(path.read_text())
            reports.extend(loaded if isinstance(loaded, list) else [loaded])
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

    budgets = load_budgets(args.budgets) if args.budgets.exists() else {}
    if args.update:
        limits, kept = updated_limits(reports, budgets)
        args.budgets.write_text(render(budgets, limits))
        updated = [f"{r}/{p}" for r, phases in limits.items() for p in phases]
        print(f"Updated {args.budgets}: {', '.join(updated) or 'no phase'}.")
        for phase in kept:
            print(
                f"Not updated: {phase}; it needs {MIN_UPDATE_RUNS} runs that settled"
                " with no failed request.",
                file=sys.stderr,
            )
        return 1 if kept else 0

    violations = [v for report in reports for v in check(report, budgets)]
    text = summary(reports, violations)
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
    if violations:
        print(
            f"\n{len(violations)} budget(s) exceeded. If the extra work is intended, raise the number in "
            f"{args.budgets.relative_to(Path.cwd()) if args.budgets.is_relative_to(Path.cwd()) else args.budgets} "
            "(or run with --update) so reviewers see it.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
