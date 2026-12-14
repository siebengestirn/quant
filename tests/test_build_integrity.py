from __future__ import annotations

import ast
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
    outer_logs = tmp_path / "outer-logs"
    outer_logs.mkdir()
    sentinels = {
        outer_logs / "environment.log": "outer environment\n",
        outer_logs / "research.log": "outer research\n",
    }
    for path, contents in sentinels.items():
        path.write_text(contents, encoding="utf-8")
    env["PATH"] = f"{tmp_path}:/usr/bin:/bin"
    env["NIRNAY_TEST_PYTHON_LOG"] = str(log)
    env["NIRNAY_TEST_LOG_DIR"] = str(tmp_path / "nested-logs")
    env["NIRNAY_TEST_RUN_ID"] = "selected-interpreter"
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
    for path, contents in sentinels.items():
        assert path.read_text(encoding="utf-8") == contents
    nested_environment = (
        tmp_path
        / "nested-logs"
        / "selected-interpreter"
        / "environment.log"
    )
    assert nested_environment.is_file()


def test_required_runner_selects_every_top_level_test_module() -> None:
    listed = set(
        re.findall(
            r"tests/test_[A-Za-z0-9_]+\.py",
            RUNNER.read_text(encoding="utf-8"),
        )
    )
    actual = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").glob("test_*.py")
        if path.name != "test_loader_support.py"
    }
    assert listed == actual


def test_lower_layers_never_import_research() -> None:
    """Shared, data, identity, and provider packages cannot depend on research."""
    package_root = ROOT / "python" / "src" / "nirnay"
    for package in ("contracts", "data", "identity", "providers"):
        for path in (package_root / package).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            imported: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.append(node.module)
            assert not any(
                module == "nirnay.research"
                or module.startswith("nirnay.research.")
                for module in imported
            ), path.relative_to(ROOT)


def _nirnay_imports(path: Path) -> list[str]:
    """Return absolute nirnay.* imports from one module, rejecting relatives."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import in {path.relative_to(ROOT)}"
            if node.module:
                imported.append(node.module)
                if node.module == "nirnay":
                    imported.extend(f"nirnay.{alias.name}" for alias in node.names)
    return [name for name in imported if name == "nirnay" or name.startswith("nirnay.")]


def _module_name(path: Path, package_root: Path) -> str:
    """Return the dotted module name for one nirnay source file."""
    parts = list(path.relative_to(package_root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def test_python_module_graph_is_acyclic() -> None:
    """G1: the nirnay module-level import graph has no dependency cycles."""
    package_root = ROOT / "python" / "src" / "nirnay"
    modules = {
        _module_name(path, package_root)
        for path in package_root.rglob("*.py")
    }
    graph: dict[str, set[str]] = {name: set() for name in modules}
    for path in package_root.rglob("*.py"):
        source = _module_name(path, package_root)
        for imported in _nirnay_imports(path):

            parts = imported.split(".")
            for end in range(len(parts), 0, -1):
                candidate = ".".join(parts[:end])
                if candidate in modules:
                    if candidate != source:
                        graph[source].add(candidate)
                    break
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        visiting.add(node)
        for target in sorted(graph[node]):
            assert target not in visiting, f"import cycle through {node} -> {target}"
            if target not in visited:
                visit(target)
        visiting.discard(node)
        visited.add(node)

    for name in sorted(modules):
        if name not in visited:
            visit(name)


def test_research_never_imports_providers() -> None:
    """G1: research consumes provider-neutral events, never provider adapters."""
    package_root = ROOT / "python" / "src" / "nirnay" / "research"
    for path in package_root.rglob("*.py"):
        for module in _nirnay_imports(path):
            assert not (
                module == "nirnay.providers"
                or module.startswith("nirnay.providers.")
            ), path.relative_to(ROOT)


def test_providers_never_import_research_or_identity() -> None:
    """G1: provider adapters depend only on contracts/data, not identity."""
    package_root = ROOT / "python" / "src" / "nirnay" / "providers"
    for path in package_root.rglob("*.py"):
        for module in _nirnay_imports(path):
            assert not (
                module == "nirnay.research"
                or module.startswith("nirnay.research.")
                or module == "nirnay.identity"
                or module.startswith("nirnay.identity.")
            ), path.relative_to(ROOT)


def test_no_package_level_mutual_dependencies() -> None:
    """G1/TD-053: no two nirnay packages depend on each other cyclically."""
    package_root = ROOT / "python" / "src" / "nirnay"
    packages = {"contracts", "data", "identity", "providers", "research"}
    edges: set[tuple[str, str]] = set()
    for path in package_root.rglob("*.py"):
        parts = path.relative_to(package_root).parts
        if len(parts) < 2:
            continue
        source = parts[0]
        for module in _nirnay_imports(path):
            imported_parts = module.split(".")
            if len(imported_parts) >= 2 and imported_parts[1] in packages:
                if imported_parts[1] != source:
                    edges.add((source, imported_parts[1]))
    for source, target in sorted(edges):
        assert (target, source) not in edges, (
            f"mutual package dependency: {source} <-> {target}"
        )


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
