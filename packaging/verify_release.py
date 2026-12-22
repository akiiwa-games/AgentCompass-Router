"""Reusable pstack release verification runner for AgentCompass and usage-float.

    python -X utf8 packaging/verify_release.py [--wheel X.whl] [--with-windows-sandbox] [--report DIR] [--pytest-workers N|auto]

Runs the full pre-release verification suite:
  0. Privacy check of tracked files against generic patterns and the local denylist (privacy_check.py)
  1. Foreign-machine packaged wheel & cloned usage-float behavioral verification (F01..F15)
  2. Zero-credential 13-surface dispatch & scorer verification (zero_dispatch_check.py)
  3. Gateway coverage: every offered pair of the saved gateway catalogs is scored or on the declared known-gap list
     (audit/gateway_coverage.py)
  4. The release ships the published reference set of its data schema, and every released reader of that schema
     accepts it (`agentcompass data publish --check --release` and `--check-released`, as the release workflow runs them)
  5. One repository-wide pytest regression (capped at 8 local xdist workers by default; override with --pytest-workers),
     then usage-float/ when installed; every step's full stdout/stderr is persisted under the report directory's logs/
  6. The installer's install -> use -> uninstall check is not run here: it runs on a GitHub Windows runner (the
     `installer-check` job of release.yml; before a tag: `gh workflow run release.yml --ref <pushed branch>`).
     Optional by hand: real Windows Sandbox installer + tray verification (W01, --with-windows-sandbox)
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
USAGE_FLOAT_DIR = ROOT / "usage-float"


REQUIRED_MODULES = ("pystray", "PIL", "psutil", "pytest", "xdist")
DEFAULT_MAX_PYTEST_WORKERS = 8
TAIL_CHARS = 2000
FAILURE_TAIL_CHARS = 1500


def _resolve_pytest_workers(spec: str | None, cpu_count: int | None = None) -> str:
    """Resolve the xdist worker setting: default caps local concurrency at DEFAULT_MAX_PYTEST_WORKERS."""
    if spec is None:
        cpus = os.cpu_count() if cpu_count is None else cpu_count
        return str(max(1, min(cpus or 1, DEFAULT_MAX_PYTEST_WORKERS)))
    cleaned = spec.strip()
    if cleaned.lower() == "auto":
        return "auto"
    try:
        workers = int(cleaned)
    except ValueError:
        raise ValueError(f"--pytest-workers must be a positive integer or 'auto', got {spec!r}") from None
    if workers < 1:
        raise ValueError(f"--pytest-workers must be a positive integer or 'auto', got {spec!r}")
    return str(workers)


def _step_slug(index: int, name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name)
    slug = re.sub(r"-{2,}", "-", slug).strip("-.")[:60] or "step"
    return f"{index:02d}-{slug}"


def _read_tail(path: Path, limit: int = TAIL_CHARS) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - limit * 4))
        data = fh.read()
    return data.decode("utf-8", errors="replace")[-limit:]


def _check_interpreter() -> str:
    """The running interpreter runs every step; it must hold the tray and test dependencies."""
    missing = [m for m in REQUIRED_MODULES if importlib.util.find_spec(m) is None]
    if missing:
        raise SystemExit(f"{sys.executable} lacks required module(s): {', '.join(missing)}; run this script with an "
                         'interpreter that has the dev, tray and calibration extras installed '
                         '(pip install -e ".[dev,tray]")')
    return sys.executable


def _run_step(name: str, argv: list[str], cwd: Path = ROOT, *, log_dir: Path | None = None,
              step_index: int | None = None, report_dir: Path | None = None) -> dict:
    started = time.time()
    print(f"==> [{name}] {' '.join(str(a) for a in argv)}", flush=True)
    stdout_log: Path | None = None
    stderr_log: Path | None = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        prefix = _step_slug(step_index or 1, name)
        stdout_log = log_dir / f"{prefix}.stdout.log"
        stderr_log = log_dir / f"{prefix}.stderr.log"
        with (stdout_log.open("w", encoding="utf-8", errors="replace", newline="\n") as out_f,
              stderr_log.open("w", encoding="utf-8", errors="replace", newline="\n") as err_f):
            proc = subprocess.run(argv, cwd=str(cwd), stdout=out_f, stderr=err_f)
        stdout_tail = _read_tail(stdout_log, TAIL_CHARS)
        stderr_tail = _read_tail(stderr_log, TAIL_CHARS)
    else:
        proc = subprocess.run(argv, cwd=str(cwd), text=True, encoding="utf-8", errors="replace", capture_output=True)
        stdout_tail = (proc.stdout or "")[-TAIL_CHARS:]
        stderr_tail = (proc.stderr or "")[-TAIL_CHARS:]

    elapsed = round(time.time() - started, 1)
    status = "PASS" if proc.returncode == 0 else "FAIL"
    print(f"    [{status}] {name} ({elapsed}s, rc={proc.returncode})", flush=True)
    if proc.returncode != 0:
        tail = (stdout_tail + "\n" + stderr_tail).strip()[-FAILURE_TAIL_CHARS:]
        print(f"    --- failure tail ---\n{tail}\n    --------------------", flush=True)
        if stdout_log is not None and stderr_log is not None:
            print(f"    full logs: {stdout_log} | {stderr_log}", flush=True)
    record = {
        "name": name,
        "argv": [str(a) for a in argv],
        "cwd": str(cwd),
        "returncode": proc.returncode,
        "status": status,
        "elapsed_seconds": elapsed,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }
    if stdout_log is not None and stderr_log is not None:
        if report_dir is not None:
            record["stdout_log"] = stdout_log.relative_to(report_dir).as_posix()
            record["stderr_log"] = stderr_log.relative_to(report_dir).as_posix()
        else:
            record["stdout_log"] = str(stdout_log)
            record["stderr_log"] = str(stderr_log)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wheel", type=Path, help="Existing wheel to verify.")
    parser.add_argument("--with-windows-sandbox", action="store_true", help="By hand only: also run windows_sandbox_check.py --connect (W01) on this machine. The release check runs on a runner.")
    parser.add_argument("--report", type=Path, default=ROOT / "verify-release-report")
    parser.add_argument("--pytest-workers", help=f"xdist worker count for the repository pytest step (positive integer or 'auto'; default caps at {DEFAULT_MAX_PYTEST_WORKERS}).")
    args = parser.parse_args(argv)
    try:
        pytest_workers = _resolve_pytest_workers(args.pytest_workers)
    except ValueError as exc:
        parser.error(str(exc))

    py = _check_interpreter()
    started = time.time()
    report_dir = args.report.resolve() / time.strftime("run-%Y%m%d-%H%M%S")
    logs_dir = report_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    steps: list[dict] = []

    def run(name: str, cmd: list[str], cwd: Path = ROOT) -> None:
        steps.append(_run_step(name, cmd, cwd=cwd, log_dir=logs_dir, step_index=len(steps) + 1, report_dir=report_dir))

    run("privacy_check (tracked files)", [py, "-X", "utf8", str(HERE / "privacy_check.py")])

    foreign_cmd = [py, "-X", "utf8", str(HERE / "foreign_machine_check.py")]
    if args.wheel:
        foreign_cmd.extend(["--wheel", str(args.wheel.resolve())])
    run("F01-F15 foreign_machine_check", foreign_cmd)

    zd_cmd = [py, "-X", "utf8", str(HERE / "zero_dispatch_check.py")]
    if args.wheel:
        zd_cmd.extend(["--wheel", str(args.wheel.resolve())])
    run("zero_dispatch_check (13 surfaces)", zd_cmd)

    run("gateway_coverage (saved gateway catalogs)",
        [py, "-X", "utf8", str(ROOT / "audit" / "gateway_coverage.py")])
    public_data = ROOT / "skills" / "agent-compass" / "scripts" / "public_data.py"
    run("published reference set (data publish --check --release)",
        [py, "-X", "utf8", str(public_data), "publish", "--check", "--release"])
    run("released readers accept it (data publish --check-released)",
        [py, "-X", "utf8", str(public_data), "publish", "--check-released"])
    run(f"pytest -n {pytest_workers}", [py, "-X", "utf8", "-m", "pytest", "-n", pytest_workers])
    if USAGE_FLOAT_DIR.is_dir():
        run("pytest usage-float/", [py, "-X", "utf8", "-m", "pytest", "-q"], cwd=USAGE_FLOAT_DIR)

    if args.with_windows_sandbox:
        run("W01 windows_sandbox_check", [py, "-X", "utf8", str(HERE / "windows_sandbox_check.py"), "--connect"])

    failed = [s for s in steps if s["returncode"] != 0]
    summary = {
        "overall": "PASS" if not failed else "FAIL",
        "failed_count": len(failed),
        "elapsed_seconds": round(time.time() - started, 1),
        "pytest_workers": pytest_workers,
        "steps": steps,
    }
    (report_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
                                             encoding="utf-8", newline="\n")
    lines = [
        f"# Release Verification Summary ({summary['overall']})",
        "",
        f"- Failed steps: **{len(failed)}** / {len(steps)}",
        f"- Total elapsed: **{summary['elapsed_seconds']}s**",
        f"- Pytest workers: **{pytest_workers}**",
        "",
        "| Step | Status | Elapsed | RC | Logs |",
        "|---|---|---|---|---|",
    ]
    for s in steps:
        log_cell = (f"[stdout]({s['stdout_log']}) / [stderr]({s['stderr_log']})"
                    if "stdout_log" in s and "stderr_log" in s else "-")
        lines.append(f"| {s['name']} | {s['status']} | {s['elapsed_seconds']}s | {s['returncode']} | {log_cell} |")
    if failed:
        lines.extend(["", "## Failed Step Logs", ""])
        for s in failed:
            if "stdout_log" in s and "stderr_log" in s:
                lines.append(f"- **{s['name']}**: `{s['stdout_log']}`, `{s['stderr_log']}`")
    (report_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    (args.report.resolve() / "latest.txt").write_text(report_dir.name + "\n", encoding="utf-8", newline="\n")
    print(f"\nRelease verification: {summary['overall']} ({len(failed)} failed step(s)); report {report_dir / 'report.md'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
