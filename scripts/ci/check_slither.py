"""Validate Slither JSON output against the triaged Lab 2 production baseline.

Standard library only. Fails if Slither did not complete cleanly, if any required
production contract was not analyzed, if any High/Critical finding appears, or if any
new untriaged finding appears in production code.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

REQUIRED_CONTRACTS = ("ImageRegistry", "AccessPayment", "CacheAuditRegistry")

# Triaged production findings documented in docs/lab2/security-analysis.md (§4.2):
# (detector_check, relative_file) -> maximum allowed triaged count
TRIAGED_BASELINE: dict[tuple[str, str], int] = {
    ("incorrect-equality", "contracts/ImageRegistry.sol"): 1,  # S-01: False positive (struct taint)
    ("timestamp", "contracts/ImageRegistry.sol"): 1,           # S-02: False positive (struct taint)
    ("timestamp", "contracts/AccessPayment.sol"): 1,           # S-03: Accepted risk (buyAccess deadline)
    ("low-level-calls", "contracts/AccessPayment.sol"): 1,     # S-04: Informational (CEI + nonReentrant withdraw)
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Slither production JSON report.")
    parser.add_argument("slither_json", type=Path, help="Path to Slither production JSON report")
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Optional Slither --print contract-summary output to confirm all 3 contracts were analyzed",
    )
    args = parser.parse_args()

    if not args.slither_json.is_file():
        print(f"ERROR: Slither JSON report not found: {args.slither_json}", file=sys.stderr)
        return 1

    try:
        report = json.loads(args.slither_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: Malformed Slither JSON report: {exc}", file=sys.stderr)
        return 1

    if report.get("success") is not True:
        print(f"ERROR: Slither did not succeed (error={report.get('error')!r})", file=sys.stderr)
        return 1

    results = report.get("results")
    if not isinstance(results, dict) or not isinstance(results.get("detectors"), list):
        print("ERROR: Slither JSON missing results.detectors array", file=sys.stderr)
        return 1

    if args.summary_file is not None:
        if not args.summary_file.is_file():
            print(f"ERROR: Slither contract-summary file not found: {args.summary_file}", file=sys.stderr)
            return 1
        summary_text = args.summary_file.read_text(encoding="utf-8", errors="replace")
        for contract in REQUIRED_CONTRACTS:
            if f"Contract {contract}" not in summary_text:
                print(f"ERROR: Production contract {contract} missing from Slither analysis", file=sys.stderr)
                return 1

    detectors = results["detectors"]
    observed: Counter[tuple[str, str]] = Counter()
    errors: list[str] = []

    for finding in detectors:
        check = str(finding.get("check", ""))
        impact = str(finding.get("impact", ""))
        confidence = str(finding.get("confidence", ""))
        files = sorted(
            {
                str(e.get("source_mapping", {}).get("filename_relative", "")).replace("\\", "/")
                for e in finding.get("elements", [])
                if isinstance(e, dict) and e.get("source_mapping")
            }
        )
        primary_file = files[0] if files else "<unknown>"

        if impact in {"Critical", "High"}:
            errors.append(f"Disallowed {impact}/{confidence} finding: {check} in {primary_file}")
            continue

        key = (check, primary_file)
        observed[key] += 1
        allowed_max = TRIAGED_BASELINE.get(key, 0)
        if observed[key] > allowed_max:
            errors.append(
                f"New untriaged finding ({impact}/{confidence}): {check} in {primary_file} "
                f"(count={observed[key]}, allowed={allowed_max})"
            )

    print(f"Slither production findings checked: {len(detectors)}")
    for (check, rel_file), count in sorted(observed.items()):
        status = "TRIAGED" if count <= TRIAGED_BASELINE.get((check, rel_file), 0) else "UNTRIAGED"
        print(f"  - [{status}] {check} @ {rel_file} (count={count})")

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print("Slither gate PASSED: zero High/Critical and zero new untriaged production findings.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
