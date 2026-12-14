from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def test_workflow_is_hosted_read_only_and_covers_pull_requests() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "pull_request:" in text
    assert "workflow_dispatch:" in text
    assert "permissions:\n  contents: read" in text
    assert "runs-on: ubuntu-latest" in text
    assert "self-hosted" not in text


def test_all_external_actions_are_pinned_to_full_commit_shas() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    actions = re.findall(r"uses:\s*[^\s@]+@([0-9a-f]+)", text)
    assert actions
    assert all(len(sha) == 40 for sha in actions)


def test_native_and_python_checks_are_required_in_core_job() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for required in (
        "python -m pip install --constraint python/constraints/python-research.txt -e '.[test,research]'",
        "cmake --build build --parallel 2",
        "ctest --test-dir build --output-on-failure",
        "./build/quant_tests",
        "bash scripts/run_test_suites.sh",
        "QUANT_WITH_KDBX=OFF",
    ):
        assert required in text


def test_programme_semantics_and_pr_base_freshness_run_in_core_ci() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for required in (
        "python scripts/programme_dashboard.py check",
        "PROGRAMME_BASE_SHA: ${{ github.event.pull_request.base.sha }}",
        'git fetch --no-tags --depth=1 origin "$PROGRAMME_BASE_SHA"',
        'python scripts/programme_dashboard.py freshness '
        '--base "$PROGRAMME_BASE_SHA"',
    ):
        assert required in text
    assert "$GITHUB_BASE_SHA" not in text


def test_sanitizer_job_is_separate_and_enabled() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "sanitizers:" in text
    assert "-DQUANT_SANITIZERS=ON" in text
    assert "./build-san/quant_tests" in text


def test_active_required_checks_are_actual_workflow_jobs() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    policy = json.loads((ROOT / "git-policy.json").read_text(encoding="utf-8"))
    for name in policy["github_protection_audit"]["required_status_checks"]:
        assert f"    name: {name}\n" in text


def test_generated_path_prefixes_are_enforced(monkeypatch) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "check_git_policy", ROOT / "scripts" / "check_git_policy.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return "main"
        if args == ("ls-files",):
            return (
                "build-ci/quant\n"
                "data/review-fixtures/dataset-adversarial/manifest.json\n"
                "python/src/nirnay/research/data/universe.py\n"
                "python/src/nirnay/research/data/__pycache__/"
                "universe.cpython-312.pyc\n"
                "python/src/nirnay/research/data/build-ci/quant\n"
                "python/src/nirnay/research/data/evidence/result.json"
            )
        if args == ("remote",):
            return "origin"
        return ""

    monkeypatch.setattr(module, "git", fake_git)
    violations = module.violations(True)
    assert "generated file is tracked: build-ci/quant" in violations
    assert not any(
        violation.endswith("data/review-fixtures/dataset-adversarial/manifest.json")
        for violation in violations
    )
    assert not any("data/universe.py" in violation for violation in violations)
    for generated in (
        "data/__pycache__/universe.cpython-312.pyc",
        "data/build-ci/quant",
        "data/evidence/result.json",
    ):
        assert any(violation.endswith(generated) for violation in violations)


def test_git_policy_forbids_tags(monkeypatch) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "check_git_policy_tags", ROOT / "scripts" / "check_git_policy.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    policy = json.loads((ROOT / "git-policy.json").read_text(encoding="utf-8"))
    assert policy["milestone_tags"]["allowed"] is False
    assert policy["branch_cleanup"]["tags_allowed"] is False

    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return "main"
        if args == ("remote",):
            return "origin"
        if args == ("tag", "--list"):
            return "baseline-20261205"
        if args == ("ls-remote", "--tags", "origin"):
            return (
                "e9f52a47a66335ee061e80a118789126cffa8f1c"
                "\trefs/tags/baseline-20261205"
            )
        return ""

    monkeypatch.setattr(module, "git", fake_git)
    violations = module.violations(True)
    assert "tag is forbidden by policy: baseline-20261205" in violations
    assert (
        "remote tag is forbidden by policy: refs/tags/baseline-20261205"
        in violations
    )


def test_assurance_generated_path_gate_uses_the_same_exceptions(monkeypatch) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "assurance", ROOT / "scripts" / "assurance.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    legitimate = "python/src/nirnay/research/data/universe.py"
    review_fixture = "data/review-fixtures/dataset-adversarial/manifest.json"
    monkeypatch.setattr(module, "tracked", lambda: [legitimate, review_fixture])
    assert module.check_generated_paths()
    monkeypatch.setattr(
        module,
        "tracked",
        lambda: [
            legitimate,
            "python/src/nirnay/research/data/generated.pyc",
            "python/src/nirnay/research/data/evidence/result.json",
        ],
    )
    assert not module.check_generated_paths()
