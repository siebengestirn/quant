from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "run_test_suites.sh"
CONSTRAINTS = ROOT / "python" / "constraints" / "python-research.txt"


def _normalized_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@pytest.mark.parametrize(
    ("executable", "use_override"),
    [("python3", False), ("selected-python", True)],
)
def test_test_runner_uses_one_selected_interpreter_for_every_suite(
    tmp_path: Path, executable: str, use_override: bool
) -> None:
    log = tmp_path / "invocations.log"
    fake_python = tmp_path / executable
    fake_python.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"$NIRNAY_TEST_PYTHON_LOG\"\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{tmp_path}:/usr/bin:/bin"
    env["NIRNAY_TEST_PYTHON_LOG"] = str(log)
    if use_override:
        env["PYTHON"] = str(fake_python)
    else:
        env.pop("PYTHON", None)

    result = subprocess.run(
        ["bash", str(RUNNER)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    invocations = log.read_text(encoding="utf-8").splitlines()
    assert len(invocations) == 8
    assert all(call.startswith("-m pytest -q ") for call in invocations)


def test_constraints_cover_the_declared_python_312_environment() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = list(project["dependencies"])
    for extra in ("kdbx", "test", "research", "security"):
        requirements.extend(project["optional-dependencies"][extra])
    required = {
        _normalized_name(match.group(1))
        for requirement in requirements
        if (match := re.match(r"([A-Za-z0-9_.-]+)", requirement))
    }

    contents = CONSTRAINTS.read_text(encoding="utf-8")
    assert "--python-version 3.12" in contents
    pinned: set[str] = set()
    for line in contents.splitlines():
        if not line or line[0].isspace() or line.startswith("#"):
            continue
        pin = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s]+)", line)
        assert pin is not None, line
        pinned.add(_normalized_name(pin.group(1)))

    assert required <= pinned
