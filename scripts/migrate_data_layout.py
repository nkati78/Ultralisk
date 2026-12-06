"""One-time move of a data directory from the pre-2026-12-05 layout to data/paths.py's.

    python scripts/migrate_data_layout.py [ROOT] [--apply]

ROOT defaults to ULTRALISK_DATA_DIR. Without --apply it only prints the plan. Folders are renamed
(same drive: instant, nothing copied); if a target already exists its files are moved in one by one
and any that would overwrite are left in place and reported. Download logs (logs/*download*)
go to market/logs. history/bars5_broken (the bad
downloads of two days, kept after their re-download) is deleted. Empty old folders are removed.
"""

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from ultralisk.data.paths import DATA_DIR  # noqa: E402

MOVES = [  # old -> new, relative to the root; order matters (logs/studies before logs)
    ("history/daily", "market/stocks/daily"),
    ("history/bars5", "market/stocks/bars5"),
    ("history/bars1", "market/stocks/bars1"),
    ("spreads_history", "market/stocks/spreads"),
    ("history/options", "market/options"),
    ("holdings", "captured/holdings"),
    ("spreads", "captured/live_spreads"),
    ("logs/studies", "research/logs"),
    ("logs", "runs/stocks/logs"),
    ("decisions", "runs/stocks/decisions"),
    ("fills", "runs/stocks/fills"),
    ("options/logs", "runs/options/logs"),
    ("options/decisions", "runs/options/decisions"),
    ("options/fills", "runs/options/fills"),
]
DELETE = ["history/bars5_broken"]
EMPTY_AFTER = ["history", "options"]


def migrate(root: Path, apply: bool) -> list[str]:
    """Returns the files left behind because their target existed."""
    conflicts: list[str] = []
    for f in sorted((root / "logs").glob("*download*")) if (root / "logs").exists() else []:
        print(f"logs/{f.name} -> market/logs/{f.name}")
        if apply:
            (root / "market" / "logs").mkdir(parents=True, exist_ok=True)
            f.rename(root / "market" / "logs" / f.name)
    for old, new in MOVES:
        src, dst = root / old, root / new
        if not src.exists():
            continue
        print(f"{old} -> {new}")
        if not apply:
            continue
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            continue
        for f in list(src.iterdir()):
            if (dst / f.name).exists():
                conflicts.append(str(f))
            else:
                f.rename(dst / f.name)
        if not any(src.iterdir()):
            src.rmdir()
    for old in DELETE:
        if (root / old).exists():
            print(f"delete {old}")
            if apply:
                shutil.rmtree(root / old)
    for old in EMPTY_AFTER:
        d = root / old
        if apply and d.exists() and not any(d.iterdir()):
            d.rmdir()
    return conflicts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", nargs="?", type=Path, default=DATA_DIR)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(f"data root: {args.root.resolve()}" + ("" if args.apply else " (plan only; --apply to move)"))
    conflicts = migrate(args.root, args.apply)
    for c in conflicts:
        print(f"left in place, target exists: {c}")


if __name__ == "__main__":
    main()
