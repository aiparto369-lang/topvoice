#!/usr/bin/env python3
"""
Turn a captured test run into a GitHub annotation.

Reading a workflow log needs a token; reading annotations does not. When a
build passes on one runner and fails on another, whoever is looking needs the
difference without credentials - so the lines that explain a failure are
emitted as an annotation instead of being left in the log.

    python packaging/ci_annotate.py test_output.txt

Prints nothing and exits 0 when there is nothing worth surfacing, so it is
safe to call unconditionally.

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

INTERESTING = re.compile(
    r"^(FAIL|ERROR): |AssertionError|"
    r"^[A-Za-z_.]*(Error|Exception): |No such filter|Unknown filter")

MAX_LINES = 25
MAX_WIDTH = 220


def main() -> int:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "test_output.txt")
    if not source.exists():
        return 0
    lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
    keep = [ln.strip() for ln in lines if INTERESTING.search(ln)][:MAX_LINES]
    if not keep:
        # Nothing matched, so the tail is more use than silence.
        keep = [ln.strip() for ln in lines if ln.strip()][-MAX_LINES:]
    if not keep:
        return 0
    # Workflow commands take one line; newlines and percent signs are escaped.
    body = "%0A".join(ln.replace("%", "%25")[:MAX_WIDTH] for ln in keep)
    print(f"::error title=test suite::{body}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
