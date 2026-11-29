"""Print a Markdown table from the CSV files Locust writes with --csv.

    python benchmarks/summarize.py benchmarks/results/direct benchmarks/results/gateway

Each argument is the --csv prefix of one run (without _stats.csv).
"""

import csv
import sys
from pathlib import Path


def row(prefix):
    path = Path(f"{prefix}_stats.csv")
    with path.open() as f:
        rows = list(csv.DictReader(f))
    total = next(r for r in rows if r["Name"] == "Aggregated")
    return Path(prefix).name, total


def main(prefixes):
    print("| Scenario | Requests | Req/s | p50 ms | p95 ms | p99 ms | Failures |")
    print("|---|---|---|---|---|---|---|")
    for prefix in prefixes:
        name, t = row(prefix)
        print(
            f"| {name} | {t['Request Count']} | {float(t['Requests/s']):.0f} | "
            f"{t['50%']} | {t['95%']} | {t['99%']} | {t['Failure Count']} |"
        )


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
