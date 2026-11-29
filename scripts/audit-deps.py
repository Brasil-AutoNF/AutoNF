#!/usr/bin/env python3
"""Check the pinned production dependencies against the PyPI advisory database.

Audits `requirements.txt`, not the venv: that file is what both images install
(`deploy/addon/washfiscal/Dockerfile`, `deploy/vps/tenant/Dockerfile`), while
the venv also holds pytest, openpyxl and pip-audit's own dependency tree —
none of which ever reach the box. Auditing the venv would report on packages
that are not in produção and miss nothing extra.

Exit codes exist so `make-addon-bundle.sh` can tell two different situations
apart, which `pip-audit` itself cannot — it exits 1 both when it finds a
vulnerability and when it fails to run at all:

    0  clean
    1  at least one advisory affects a pinned package
    2  the audit could not be performed (pip-audit missing, no network,
       resolution failed) — the caller decides whether that blocks a deploy

Run directly:  .venv/bin/python scripts/audit-deps.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
# A deploy is sometimes made from the laundromat LAN; a hung advisory-database
# fetch must not hold the build open indefinitely.
TIMEOUT_SECONDS = 180


def _pip_audit_command() -> list[str] | None:
    venv_bin = ROOT / ".venv" / "bin" / "pip-audit"
    if venv_bin.exists():
        return [str(venv_bin)]
    try:
        subprocess.run([sys.executable, "-m", "pip_audit", "--version"],
                       capture_output=True, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return [sys.executable, "-m", "pip_audit"]


def main() -> int:
    cmd = _pip_audit_command()
    if cmd is None:
        print("pip-audit is not installed — no dependency audit was performed.\n"
              "Install it with: .venv/bin/pip install -r requirements-dev.txt",
              file=sys.stderr)
        return 2

    # --no-deps: requirements.txt pins the transitive packages too, so there is
    # nothing to resolve. --format json: the human format cannot be told apart
    # from an error message programmatically.
    argv = [*cmd, "-r", str(REQUIREMENTS), "--no-deps", "--format", "json"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        print(f"pip-audit did not finish within {TIMEOUT_SECONDS}s — "
              "no dependency audit was performed.", file=sys.stderr)
        return 2

    try:
        report = json.loads(proc.stdout)
        dependencies = report["dependencies"]
    except (json.JSONDecodeError, KeyError, TypeError):
        # Exit 1 with unparseable output means pip-audit failed rather than
        # found something: offline, PyPI unreachable, a package it cannot
        # resolve. Report it as "could not check", never as "clean".
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        print("pip-audit could not complete — no dependency audit was "
              "performed. Last output:", file=sys.stderr)
        for line in detail[-5:]:
            print(f"  {line}", file=sys.stderr)
        return 2

    affected = [d for d in dependencies if d.get("vulns")]
    if not affected:
        print(f"No known vulnerabilities in {len(dependencies)} pinned packages.")
        return 0

    print(f"{len(affected)} of {len(dependencies)} pinned packages have "
          f"advisories:\n", file=sys.stderr)
    for dep in affected:
        for vuln in dep["vulns"]:
            fixes = ", ".join(vuln.get("fix_versions") or []) or "none published"
            print(f"  {dep['name']} {dep['version']} — {vuln['id']} "
                  f"(fixed in: {fixes})", file=sys.stderr)
    print("\nBump the pin in requirements.txt, install it on dev, run the "
          "suite, then deploy (CONTRACT.md §8.7).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
