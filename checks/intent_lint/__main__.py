"""intent-lint'i yerelde çalıştırır: python -m checks.intent_lint --pr-dir . --base-dir ../main --change <id> --branch wi/<id>/spec"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..common.policy import Policy
from . import run


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="intent-lint")
    ap.add_argument("--pr-dir", required=True)
    ap.add_argument("--base-dir", required=True)
    ap.add_argument("--change", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--skip-openspec", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = run(Path(a.pr_dir), Path(a.base_dir), a.change, a.branch, Policy(), skip_openspec=a.skip_openspec)
    print(res.to_json() if a.json else res.markdown())
    return 0 if res.ok else 1


if __name__ == "__main__":
    sys.exit(main())
