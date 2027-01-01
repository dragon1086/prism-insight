#!/usr/bin/env python3
"""Optional development hook: hand the event to a personal hook when one is linked.

A developer who keeps a personal guide links it as ``CLAUDE.local.md`` (not tracked). If that guide's
folder also has ``tools/harness/hook.py``, it receives the same arguments and stdin. Without one this
does nothing. It never blocks a session and is not used by the application.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main(argv):
    script = (ROOT / "CLAUDE.local.md").resolve().parent / "tools/harness/hook.py"
    if script == Path(__file__).resolve() or not script.is_file():
        return 0
    try:
        subprocess.run([sys.executable, str(script), *argv[1:]], timeout=8, check=False,
                       env={**os.environ, "PRISM_HARNESS_ROOT": str(ROOT)})
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"local hook skipped: {exc!r}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
