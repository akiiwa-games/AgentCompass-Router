"""Run one usage collection with the router's collector (skills/agent-compass/scripts/usage_collector.py), then end the
transfer repository's due records (transfer_repo.sweep: a branch or returned change older than its keep time), so one
left by a task never collected ends without another transfer.

The tray starts this every 5 minutes as a low-priority child. It needs the agent-compass skill but not Usage Float.
The sweep reads a directory and asks GitHub only for a record that is due.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import component_launch


def main(argv: list[str] | None = None) -> int:
    scripts = component_launch.skill_scripts()
    if scripts is None:
        sys.stderr.write("agent-compass skill not found; run `agentcompass setup`\n")
        return 2
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import usage_collector
    code = usage_collector.main(["--once", *(sys.argv[1:] if argv is None else argv)])
    try:
        import transfer_repo
        try:
            transfer_repo.maintain()
        except Exception as error:
            sys.stderr.write(f"transfer maintain: {type(error).__name__}\n")
        transfer_repo.sweep()
    except Exception as error:      # its own failure is said here and leaves the collection's answer alone
        sys.stderr.write(f"transfer sweep: {type(error).__name__}\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
