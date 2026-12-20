"""Verify production smart-contract Line and Branch Coverage thresholds from LCOV reports.

Standard library only. Excludes third-party libraries and test/mock contracts by checking
only the three required production contracts of Lab 2.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REQUIRED_CONTRACTS = (
    "contracts/ImageRegistry.sol",
    "contracts/AccessPayment.sol",
    "contracts/CacheAuditRegistry.sol",
)


def parse_lcov(lcov_path: Path) -> dict[str, dict[str, int]]:
    if not lcov_path.is_file():
        raise FileNotFoundError(f"LCOV report not found: {lcov_path}")
    text = lcov_path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"LCOV report is empty: {lcov_path}")

    records: dict[str, dict[str, int]] = {}
    current_file: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("SF:"):
            normalized = line[3:].replace("\\", "/").lstrip("./")
            current_file = normalized
            records.setdefault(current_file, {"LF": 0, "LH": 0, "BRF": 0, "BRH": 0})
        elif line == "end_of_record":
            current_file = None
        elif current_file is not None:
            for key in ("LF", "LH", "BRF", "BRH"):
                prefix = f"{key}:"
                if line.startswith(prefix):
                    records[current_file][key] = int(line[len(prefix) :])
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description="Enforce LCOV coverage thresholds on production contracts.")
    parser.add_argument("lcov_file", type=Path, help="Path to LCOV report file")
    parser.add_argument("--min-line", type=float, default=85.0, help="Minimum required line coverage percent")
    parser.add_argument("--min-branch", type=float, default=85.0, help="Minimum required branch coverage percent")
    parser.add_argument(
        "--require-branches",
        action="store_true",
        help="Require non-zero BRF and Branch Coverage >= --min-branch for all production contracts",
    )
    args = parser.parse_args()

    try:
        records = parse_lcov(args.lcov_file)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    total_lf = total_lh = total_brf = total_brh = 0
    failed = False

    for target in REQUIRED_CONTRACTS:
        matched_key = next((k for k in records if k == target or k.endswith("/" + target)), None)
        if matched_key is None:
            print(f"ERROR: Missing required production contract in LCOV: {target}", file=sys.stderr)
            failed = True
            continue

        metrics = records[matched_key]
        lf, lh, brf, brh = metrics["LF"], metrics["LH"], metrics["BRF"], metrics["BRH"]
        if lf <= 0:
            print(f"ERROR: Zero instrumented lines (LF=0) for {target}", file=sys.stderr)
            failed = True
            continue

        line_pct = (lh / lf) * 100.0
        total_lf += lf
        total_lh += lh

        if args.require_branches:
            if brf <= 0:
                print(f"ERROR: Zero instrumented branches (BRF=0) for {target}", file=sys.stderr)
                failed = True
                continue
            branch_pct = (brh / brf) * 100.0
            total_brf += brf
            total_brh += brh
            print(f"{target}: Lines {line_pct:.2f}% ({lh}/{lf}) | Branches {branch_pct:.2f}% ({brh}/{brf})")
            if branch_pct < args.min_branch:
                print(
                    f"ERROR: {target} Branch Coverage {branch_pct:.2f}% < {args.min_branch:.2f}%",
                    file=sys.stderr,
                )
                failed = True
        else:
            print(f"{target}: Lines {line_pct:.2f}% ({lh}/{lf})")

        if line_pct < args.min_line:
            print(
                f"ERROR: {target} Line Coverage {line_pct:.2f}% < {args.min_line:.2f}%",
                file=sys.stderr,
            )
            failed = True

    if failed or total_lf == 0:
        return 1

    agg_line = (total_lh / total_lf) * 100.0
    if args.require_branches:
        if total_brf == 0:
            print("ERROR: Aggregate BRF is 0", file=sys.stderr)
            return 1
        agg_branch = (total_brh / total_brf) * 100.0
        print(
            f"TOTAL (production): Lines {agg_line:.2f}% ({total_lh}/{total_lf}) | "
            f"Branches {agg_branch:.2f}% ({total_brh}/{total_brf})"
        )
        if agg_line < args.min_line or agg_branch < args.min_branch:
            return 1
    else:
        print(f"TOTAL (production): Lines {agg_line:.2f}% ({total_lh}/{total_lf})")
        if agg_line < args.min_line:
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
