"""Shell entrypoint syntax and operational-isolation contract tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = (
    ROOT / "scripts" / "run_test_suites.sh",
    ROOT / "scripts" / "container-test.sh",
)


def test_shell_entrypoints_parse_with_strict_bash_syntax() -> None:
    """Both production shell entrypoints parse without shell extensions."""
    for script in SCRIPTS:
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_shell_entrypoints_fail_closed_without_destructive_shortcuts() -> None:
    """Strict mode is mandatory and unsafe evaluation or deletion is absent."""
    for script in SCRIPTS:
        text = script.read_text(encoding="utf-8")
        assert text.startswith("#!/usr/bin/env bash\nset -euo pipefail\n")
        assert "eval " not in text
        assert "rm -rf" not in text
        assert "LIVE_TRADING_ENABLED=true" not in text


def test_test_runners_use_isolated_build_and_temporary_state() -> None:
    """Runner state cannot silently share a journal or a parallel build tree."""
    suites = (ROOT / "scripts" / "run_test_suites.sh").read_text()
    container = (ROOT / "scripts" / "container-test.sh").read_text()
    assert (
        'RUN_DIR="${NIRNAY_TEST_LOG_DIR:-${PWD}/logs/tests}/${RUN_ID}"'
        in suites
    )
    assert 'export TMPDIR="${RUN_DIR}/tmp"' in suites
    assert '--basetemp="${RUN_DIR}/tmp/${name}"' in suites
    assert "cmake -S . -B build-container" in container
    assert "ctest --test-dir build-container --output-on-failure" in container
