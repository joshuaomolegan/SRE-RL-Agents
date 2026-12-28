"""Write the parquet file that verl reads: one row per prompt, pointing at a Harbor task.

    python train/make_dataset.py --out data/train.parquet --incidents inc-001 --rows 8

The real prompt (the rendered page) exists only once an instance is running,
so the agent loop builds it. The prompt column here is a placeholder.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

TASKS = Path(__file__).resolve().parents[1] / "tasks"


def rows(incidents: list[str], profile: str, n: int, tasks: Path = TASKS) -> list[dict]:
    out = []
    for i in range(n):
        inc = incidents[i % len(incidents)]
        out.append({
            "data_source": f"sre/{inc}", "agent_name": "sre_incident",
            "prompt": [{"role": "user", "content": f"placeholder for {inc}"}],
            "reward_model": {"style": "environment", "ground_truth": ""},
            "extra_info": {"index": i, "task_dir": str(tasks / inc), "profile": profile},
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--incidents", nargs="+", default=["inc-001", "inc-002"])
    ap.add_argument("--profile", default="fast")
    ap.add_argument("--rows", type=int, default=8)
    args = ap.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows(args.incidents, args.profile, args.rows)).to_parquet(args.out)
    print(f"wrote {args.rows} rows to {args.out}")


if __name__ == "__main__":
    main()
