"""Shared local/CI quality gate. Checks never format or publish files."""

from __future__ import annotations

import argparse
import ast
import importlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Keep the repository clean when this script is run directly.
sys.dont_write_bytecode = True

try:
    from .release import (
        PACKAGE_ITEMS,
        PLUGIN,
        build_archive,
        package_smoke,
        release_info,
    )
except ImportError:
    from release import (
        PACKAGE_ITEMS,
        PLUGIN,
        build_archive,
        package_smoke,
        release_info,
    )

ROOT = Path(__file__).resolve().parents[1]
PINNED_RUFF = "0.15.22"
LAYERS = {
    "shared": 0,
    "config": 1,
    "storage": 1,
    "media_support": 2,
    "ai": 2,
    "rendering": 2,
    "delivery": 2,
    "scheduler": 3,
    "command_handlers": 3,
    "plugin_api": 3,
    "main": 3,
}
RETIRED_MIGRATION_SYMBOLS = frozenset(
    {
        "migrate_legacy_grouped_config",
        "migrate_default_group_config",
        "migrate_group_content_policy",
        "migrate_group_schedule",
        "_cleanup_legacy_media_cache_once",
        "MEDIA_CACHE_CLEANUP_MIGRATION_KEY",
        "MEDIA_CACHE_SEND_DELETE_MIGRATION_KEY",
        "LEGACY_CONFIG_MIGRATION_KEY",
        "DEFAULT_GROUP_CONFIG_MIGRATION_KEY",
    }
)


def _require_git(root: Path) -> None:
    if not (root / ".git").exists():
        raise RuntimeError(
            "This gate needs a git checkout (clone the repository instead of downloading an archive)"
        )


def ruff_command() -> list[str]:
    """Prefer an installed ruff binary; fall back to the pinned Python package."""
    executable = shutil.which("ruff")
    return [executable] if executable else [sys.executable, "-m", "ruff"]


def _installed_version(distribution: str) -> str:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError as exc:
        raise RuntimeError(
            f"Missing development dependency {distribution!r}; install requirements-dev.txt"
        ) from exc


def prerequisites() -> None:
    if sys.version_info < (3, 12):
        raise RuntimeError(
            f"Python >=3.12 is required (running {sys.version.split()[0]})"
        )
    for module in (
        "astrbot.api",
        "astrbot.api.all",
        "astrbot.api.event",
        "astrbot.core.message.components",
    ):
        try:
            imported = importlib.import_module(module)
        except ImportError as exc:
            raise RuntimeError(
                f"Real AstrBot SDK required ({module}); install requirements-dev.txt"
            ) from exc
        if not getattr(imported, "__file__", None):
            raise RuntimeError(f"Real AstrBot SDK required: {module}")
    _installed_version("astrbot")
    if not shutil.which("node"):
        raise RuntimeError("Node is required; frontend tests must not silently skip")
    result = subprocess.run(
        [*ruff_command(), "--version"], capture_output=True, text=True
    )
    if result.returncode:
        raise RuntimeError("Ruff is required; install requirements-dev.txt")
    if PINNED_RUFF not in result.stdout:
        raise RuntimeError(
            f"Ruff must match the pinned {PINNED_RUFF} development version (found {result.stdout.strip()})"
        )


def _import_paths(name: str, node: ast.Import | ast.ImportFrom) -> list[str]:
    """Qualify relative imports so local siblings stay in their own layer."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    package = ".".join((PLUGIN, *Path(name).parent.parts))
    module = importlib.util.resolve_name(
        "." * node.level + (node.module or ""), package
    )
    return [f"{module}.{alias.name}" for alias in node.names]


def _plugin_module(path: str) -> str:
    parts = path.split(".")
    if PLUGIN in parts:
        parts = parts[parts.index(PLUGIN) + 1 :]
    return parts[0] if parts else ""


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute)
        and isinstance(test.value, ast.Name)
        and test.value.id in {"typing", "typing_extensions"}
        and test.attr == "TYPE_CHECKING"
    )


def _node_symbols(node: ast.AST) -> tuple[str, ...]:
    """Inspect identifiers, not comments, docstrings or configuration data."""
    if isinstance(node, ast.alias):
        return (*node.name.split("."), node.asname or "")
    if isinstance(node, ast.ImportFrom) and node.module:
        return tuple(node.module.split("."))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return (node.name,)
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        return (node.attr,)
    if isinstance(node, ast.arg):
        return (node.arg,)
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return tuple(node.names)
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
        return (node.name,)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"getattr", "setattr", "hasattr", "delattr"}
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return (node.args[1].value,)
    return ()


def _check_runtime_tree(name: str, tree: ast.Module) -> None:
    source = name.split("/")[0].removesuffix(".py")
    layer = LAYERS.get(source)
    type_imports = set()
    for node in ast.walk(tree):
        for symbol in _node_symbols(node):
            if symbol in RETIRED_MIGRATION_SYMBOLS:
                raise ValueError(
                    f"Retired migration symbol {symbol}: {name}:{node.lineno}"
                )
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            # The else branch still runs. Logging and retired names apply everywhere.
            type_imports.update(
                child
                for statement in node.body
                for child in ast.walk(statement)
                if isinstance(child, (ast.Import, ast.ImportFrom))
            )
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for path in _import_paths(name, node):
            if path.split(".")[0] == "logging":
                raise ValueError(
                    f"Forbidden runtime logging import: {name}:{node.lineno}"
                )
            if layer not in (0, 1) or node in type_imports:
                continue
            target = _plugin_module(path)
            if LAYERS.get(target, -1) > layer:
                raise ValueError(
                    f"Forbidden runtime dependency L{layer} {source} -> "
                    f"L{LAYERS[target]} {target}: {name}:{node.lineno}"
                )


def runtime_contracts(root: Path) -> None:
    json.loads((root / "_conf_schema.json").read_text(encoding="utf-8"))
    release_info(root)
    paths = (
        subprocess.check_output(["git", "-C", str(root), "ls-files", "-z"])
        .decode("utf-8")
        .split("\0")
    )
    for name in filter(None, paths):
        if not name.endswith(".py") or not any(
            name == item or name.startswith(item + "/") for item in PACKAGE_ITEMS
        ):
            continue
        tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name)
        _check_runtime_tree(name, tree)


def run_gate(root: Path, artifacts: Path) -> None:
    _require_git(root)
    prerequisites()
    runtime_contracts(root)
    ruff = ruff_command()
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "TEMP": str(artifacts),
        "TMP": str(artifacts),
    }
    commands = [
        [*ruff, "check", "--no-cache", "."],
        [*ruff, "format", "--check", "--no-cache", "."],
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(artifacts / "pytest"),
        ],
        ["git", "diff", "--check"],
        ["git", "diff", "--cached", "--check"],
    ]
    js_files = sorted((root / "pages/dashboard").glob("*.js"))
    if not js_files:
        raise ValueError("Dashboard scripts are missing")
    commands.extend(["node", "--check", str(path)] for path in js_files)
    for command in commands:
        print("+ " + " ".join(command), flush=True)
        subprocess.run(command, cwd=root, env=env, check=True)
    archive = build_archive(root, artifacts / "package")
    package_smoke(archive, artifacts / "package")
    print(f"Quality gate passed; artifacts: {artifacts}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--temp-root",
        type=Path,
        help="Parent for isolated artifacts; defaults to <root>/Temp/quality-gate",
    )
    args = parser.parse_args()
    root = args.root.resolve()
    temp_root = args.temp_root or root / "Temp" / "quality-gate"
    temp_root.mkdir(parents=True, exist_ok=True)
    artifacts = Path(tempfile.mkdtemp(prefix="quality-gate-", dir=temp_root))
    run_gate(root, artifacts)


if __name__ == "__main__":
    main()
