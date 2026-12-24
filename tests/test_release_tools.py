"""发版门禁、打包和帮助图测试，隔离 GitHub 与实际发布状态。"""

from __future__ import annotations

import ast
import base64
import html
import re
import subprocess
import time
import unicodedata
import zipfile
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pyromark
import pytest
import yaml
from PIL import Image

from scripts import reuse_pr_gate
from scripts.check import _check_runtime_tree, runtime_contracts
from scripts.release import (
    PLUGIN,
    GitHub,
    ReleaseInfo,
    build_archive,
    package_smoke,
    publish,
    release_info,
)
from scripts.reuse_pr_gate import WORKFLOW, passing_pr_gate

# 发版门禁与构建工具

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("matching tree", 4),
        ("different tree", None),
        ("expired artifact", None),
        ("previous run attempt", None),
        ("no merged PR", None),
        ("failed run", None),
        ("different head repository", None),
    ],
)
def test_reuse_pr_gate_requires_matching_merge_and_passed_tree(case, expected):
    head_sha = "b" * 40
    tree = "c" * 40
    record_name = f"quality-gate-12-{tree}-2"
    urls = {
        f"commits/{SHA}/pulls": [
            {
                "merged_at": None if case == "no merged PR" else "timestamp",
                "base": {"ref": "main"},
                "merge_commit_sha": SHA,
                "number": 12,
                "head": {"sha": head_sha, "ref": "fix/test", "repo": {"id": 5}},
            }
        ],
        (
            f"actions/workflows/{WORKFLOW}/runs"
            f"?head_sha={head_sha}&event=pull_request&status=success&per_page=100"
        ): {
            "workflow_runs": [
                {
                    "id": 4,
                    "event": "pull_request",
                    "conclusion": "failure" if case == "failed run" else "success",
                    "head_sha": head_sha,
                    "head_branch": "fix/test",
                    "head_repository": {
                        "id": 6 if case == "different head repository" else 5
                    },
                    "run_attempt": 2,
                }
            ]
        },
        f"actions/runs/4/artifacts?name={record_name}": {
            "artifacts": [
                {
                    "name": {
                        "different tree": f"quality-gate-12-{'d' * 40}-2",
                        "previous run attempt": f"quality-gate-12-{tree}-1",
                    }.get(case, record_name),
                    "expired": case == "expired artifact",
                }
            ]
        },
    }
    github = GitHub("owner/repo")
    github.api = urls.__getitem__
    assert passing_pr_gate(github, SHA, tree) == expected


def test_reuse_pr_gate_lookup_failure_falls_back(monkeypatch, tmp_path):
    output = tmp_path / "github-output"

    def unavailable(github, sha, tree):
        raise RuntimeError("GitHub operation failed: HTTP 403")

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("BEFORE_SHA", "b" * 40)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        reuse_pr_gate,
        "git",
        lambda root, command, *_: b"" if command == "diff" else SHA.encode(),
    )
    monkeypatch.setattr(reuse_pr_gate, "passing_pr_gate", unavailable)

    reuse_pr_gate.main()

    assert output.read_text(encoding="utf-8") == "reused=false\n"


@pytest.mark.parametrize(
    ("before", "changed_inputs", "expected"),
    [
        ("b" * 40, b"", "true"),
        ("b" * 40, b".github/workflows/release-from-changelog.yml\n", "false"),
        ("b" * 40, b"scripts/check.py\n", "false"),
        ("b" * 40, b"requirements-dev.txt\n", "false"),
        ("0" * 40, b"", "false"),
        ("", b"", "false"),
    ],
)
def test_reuse_pr_gate_requires_unchanged_inputs(
    monkeypatch, tmp_path, before, changed_inputs, expected
):
    output = tmp_path / "github-output"
    queried = []

    def git(root, command, *args):
        if command == "diff":
            assert args[:4] == ("--name-only", before, SHA, "--")
            assert {".github/", "scripts/check.py", "requirements-dev.txt"} <= set(args)
            return changed_inputs
        return SHA.encode()

    def passing(github, sha, tree):
        queried.append(sha)
        return 4

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("BEFORE_SHA", before)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(reuse_pr_gate, "git", git)
    monkeypatch.setattr(reuse_pr_gate, "passing_pr_gate", passing)

    reuse_pr_gate.main()

    assert output.read_text(encoding="utf-8") == f"reused={expected}\n"
    assert queried == ([SHA] if expected == "true" else [])


def candidate(tmp_path):
    for name in (
        "README.md",
        "metadata.yaml",
        "main.py",
        "CHANGELOG.md",
        "_conf_schema.json",
    ):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    return tmp_path


@pytest.mark.parametrize(
    "heading", ["## [Unreleased]", "## [未发布]", "## 1.8.0", "## [1.8.0] - invalid"]
)
def test_first_heading_cannot_be_skipped(tmp_path, heading):
    root = candidate(tmp_path)
    path = root / "CHANGELOG.md"
    path.write_text(
        heading + "\n- pending\n" + path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    with pytest.raises(ValueError):
        release_info(root)


def test_publication_requires_date_and_consistent_versions(tmp_path):
    root = candidate(tmp_path)
    path = root / "CHANGELOG.md"
    text = path.read_text(encoding="utf-8")
    heading = next(line for line in text.splitlines() if line.startswith("## "))
    path.write_text(
        text.replace(heading, heading.split(" - ", 1)[0], 1), encoding="utf-8"
    )
    info = release_info(root)
    with pytest.raises(ValueError, match="requires a changelog date"):
        release_info(root, publishing=True)
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            f"## [{info.version}]",
            f"## [{info.version}] - {date.today().isoformat()}",
            1,
        ),
        encoding="utf-8",
    )
    assert release_info(root, publishing=True).version == info.version
    (root / "metadata.yaml").write_text("version: 9.9.9\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Version mismatch"):
        release_info(root)


def test_empty_notes_rejected(tmp_path):
    root = candidate(tmp_path)
    info = release_info(root)
    (root / "CHANGELOG.md").write_text(
        f"## [{info.version}]\n\n### Fixed\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="change item"):
        release_info(root)


@pytest.fixture(scope="module")
def workspace_archive(tmp_path_factory):
    return build_archive(ROOT, tmp_path_factory.mktemp("workspace"))


@pytest.fixture(scope="module")
def head_archive(tmp_path_factory):
    return build_archive(ROOT, tmp_path_factory.mktemp("head"), ref="HEAD")


def test_package_is_deterministic_and_excludes_untracked_cache(
    workspace_archive, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    second = build_archive(ROOT, Path("second"))
    assert workspace_archive.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(second) as archive:
        names = archive.namelist()
        assert any(name.endswith("/main.py") for name in names)
        assert any(name.endswith("/pages/dashboard/boot.js") for name in names)
        assert not any(
            "__pycache__" in name or "/tests/" in name or name.endswith(".pyc")
            for name in names
        )
    package_smoke(second, second.parent)


@pytest.mark.parametrize("fixture", ["workspace_archive", "head_archive"])
def test_package_excludes_dashboard_fonts_and_keeps_assets(request, fixture):
    archive = request.getfixturevalue(fixture)
    with zipfile.ZipFile(archive) as source:
        names = {name.removeprefix(f"{PLUGIN}/") for name in source.namelist()}
    assert not any(name.startswith("pages/dashboard/fonts/") for name in names)
    assert {
        "pages/dashboard/index.html",
        "pages/dashboard/boot.js",
        "pages/dashboard/style.css",
        "rendering/assets/tweet_help.png",
    } <= names


def test_source_archive_excludes_dashboard_fonts():
    assert not (ROOT / "pages/dashboard/fonts").exists()
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "pages/dashboard/fonts/ export-ignore" in attributes.splitlines()


def test_packaged_tree_uses_ref_not_dirty_working_bytes(
    head_archive, workspace_archive
):
    with zipfile.ZipFile(head_archive) as source:
        assert source.read(f"{PLUGIN}/main.py") == subprocess.check_output(
            ["git", "-C", str(ROOT), "show", "HEAD:main.py"]
        )
    with zipfile.ZipFile(workspace_archive) as source:
        assert source.read(f"{PLUGIN}/main.py") == (ROOT / "main.py").read_bytes()


class FakeGitHub(GitHub):
    repository = "example/plugin"
    prefix = "repos/example/plugin"

    def __init__(
        self, archive, notes, *, tag=None, draft=None, asset=False, fail_upload=False
    ):
        self.tag = tag
        self.release = (
            None
            if draft is None
            else {
                "id": 41,
                "tag_name": "v1.8.0",
                "draft": draft,
                "body": notes,
                "assets": [],
            }
        )
        self.data = archive.read_bytes()
        self.archive = archive
        self.notes = notes
        self.fail_upload = fail_upload
        self.writes = []
        self.download_paths = []
        if asset:
            self.release["assets"] = [{"name": archive.name, "id": 1}]

    def tag_commit(self, tag):
        return self.tag

    def api(self, path, **kwargs):
        if path == "releases/tags/v1.8.0":
            if self.release and not self.release["draft"]:
                return self.release
            if kwargs.get("missing"):
                return None
            raise RuntimeError("GitHub operation failed: HTTP 404")
        if path == "releases?per_page=100&page=1":
            return [self.release] if self.release else []
        assert path == "releases/41", path
        assert self.release is not None
        return self.release

    def download_asset(self, tag, name, destination):
        self.download_paths.append(destination)
        with destination.open("xb") as target:
            target.write(self.data)
        return destination

    def call(self, *args, **kwargs):
        self.writes.append(args)
        if args[0] == "api":
            self.tag = SHA
        elif args[1] == "create":
            assert self.release is None, "An existing draft must be resumed"
            assert "--draft" in args and "--verify-tag" in args
            self.release = {
                "id": 41,
                "tag_name": "v1.8.0",
                "draft": True,
                "body": self.notes,
                "assets": [],
            }
        elif args[1] == "upload":
            assert "--clobber" not in args
            if self.fail_upload:
                raise RuntimeError("upload failure")
            self.release["assets"] = [{"name": self.archive.name, "id": 1}]
        elif args[1] == "edit":
            if "--draft=false" in args:
                self.release["draft"] = False
            else:
                self.release["body"] = self.notes


@pytest.fixture
def publication(tmp_path):
    info = ReleaseInfo("1.8.0", "## [1.8.0]\n- Changes\n", date.today())
    archive = tmp_path / info.archive_name
    archive.write_bytes(b"zip fixture")
    notes = tmp_path / "notes.txt"
    notes.write_text(info.notes, encoding="utf-8")
    return info, archive, notes


def test_new_publication_verifies_draft_before_visibility(publication):
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes)
    assert (
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
        == "published"
    )
    assert [args[:2] for args in remote.writes] == [
        ("api", "repos/example/plugin/git/refs"),
        ("release", "create"),
        ("release", "upload"),
        ("release", "edit"),
        ("release", "edit"),
    ]
    assert remote.release["draft"] is False
    assert len(remote.download_paths) == len(set(remote.download_paths)) == 2


@pytest.mark.parametrize("outcome", ["delayed", "absent", "error", "non-draft"])
def test_created_draft_lookup_is_bounded_and_fail_closed(
    publication, monkeypatch, outcome
):
    """Retry only invisible new drafts; never recreate or upload on lookup failure."""
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes)
    find_release = remote.find_release
    lookups = []
    sleeps = []

    def lookup(tag):
        if remote.release is None:
            return find_release(tag)
        lookups.append(tag)
        if len(lookups) == 1 or outcome == "absent":
            return None
        if outcome == "error":
            raise RuntimeError("GitHub operation failed: HTTP 403")
        if outcome == "non-draft":
            return {**remote.release, "draft": False}
        return find_release(tag)

    monkeypatch.setattr(remote, "find_release", lookup)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    if outcome == "delayed":
        assert (
            publish(remote, info, archive, SHA, notes, archive.parent / "work")
            == "published"
        )
    else:
        error = RuntimeError if outcome == "error" else ValueError
        message = "HTTP 403" if outcome == "error" else "Expected a draft release"
        with pytest.raises(error, match=message):
            publish(remote, info, archive, SHA, notes, archive.parent / "work")
        assert [args[:2] for args in remote.writes] == [
            ("api", "repos/example/plugin/git/refs"),
            ("release", "create"),
        ]
    expected_lookups = 3 if outcome == "absent" else 2
    assert len(lookups) == expected_lookups
    assert sleeps == [2] * (expected_lookups - 1)
    assert sum(args[1] == "create" for args in remote.writes) == 1
    assert remote.tag == SHA


def test_tag_mismatch_never_writes(publication):
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes, tag="b" * 40, draft=False, asset=True)
    with pytest.raises(ValueError, match="different commit"):
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
    assert remote.writes == []


def test_published_identical_release_is_noop(publication):
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes, tag=SHA, draft=False, asset=True)
    assert (
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
        == "already-published"
    )
    assert remote.writes == []


@pytest.mark.parametrize("damage", ["missing", "digest", "notes"])
def test_public_release_damage_never_overwrites(publication, damage):
    info, archive, notes = publication
    remote = FakeGitHub(
        archive, info.notes, tag=SHA, draft=False, asset=damage != "missing"
    )
    if damage == "digest":
        remote.data = b"other"
    if damage == "notes":
        remote.release["body"] = "old notes"
    with pytest.raises(ValueError):
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
    assert remote.writes == []


def test_upload_failure_preserves_draft(publication):
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes, fail_upload=True)
    with pytest.raises(RuntimeError, match="upload failure"):
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
    assert remote.release["draft"] is True
    assert not any("--draft=false" in args for args in remote.writes)
    remote.fail_upload = False
    assert (
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
        == "published"
    )


def test_resume_draft_checks_existing_asset(publication):
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes, tag=SHA, draft=True, asset=True)
    assert (
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
        == "published"
    )
    assert not any(args[1] == "upload" for args in remote.writes)
    assert len(remote.download_paths) == len(set(remote.download_paths)) == 3


@pytest.mark.parametrize("status", [403, 429, 500])
def test_api_errors_are_not_absence(monkeypatch, status):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a, 1, b"", f"gh: error (HTTP {status})".encode()
        ),
    )
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        GitHub("example/plugin").api("releases/tags/v1.8.0", missing=True)


def test_only_http_404_is_absent(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a, 1, b"", b"gh: Not Found (HTTP 404)"
        ),
    )
    assert GitHub("example/plugin").api("releases/tags/v1.8.0", missing=True) is None


def test_draft_lookup_paginates_and_reads_by_id(monkeypatch):
    remote = GitHub("example/plugin")
    paths = []
    draft = {"id": 41, "tag_name": "v1.8.0", "draft": True}

    def api(path, **kwargs):
        paths.append(path)
        if path == "releases/tags/v1.8.0":
            assert kwargs == {"missing": True}
            return None
        if path == "releases?per_page=100&page=1":
            return [{"id": n, "tag_name": f"other-{n}"} for n in range(100)]
        if path == "releases?per_page=100&page=2":
            return [draft]
        assert path == "releases/41"
        return draft

    monkeypatch.setattr(remote, "api", api)
    assert remote.find_release("v1.8.0") == draft
    assert paths[-2:] == ["releases?per_page=100&page=2", "releases/41"]


def test_ambiguous_draft_lookup_stops(monkeypatch):
    remote = GitHub("example/plugin")
    monkeypatch.setattr(
        remote,
        "api",
        lambda path, **kwargs: (
            None
            if path.startswith("releases/tags/")
            else [{"id": n, "tag_name": "v1.8.0"} for n in (41, 42)]
        ),
    )
    with pytest.raises(ValueError, match="ambiguous"):
        remote.find_release("v1.8.0")


@pytest.mark.parametrize("status", [403, 429, 500])
def test_draft_list_failure_never_creates_release(publication, monkeypatch, status):
    info, archive, notes = publication
    remote = FakeGitHub(archive, info.notes, tag=SHA, draft=True)

    def api(path, **kwargs):
        if path.startswith("releases/tags/"):
            return None
        raise RuntimeError(f"GitHub operation failed: HTTP {status}")

    monkeypatch.setattr(remote, "api", api)
    with pytest.raises(RuntimeError, match=f"HTTP {status}"):
        publish(remote, info, archive, SHA, notes, archive.parent / "work")
    assert remote.writes == []


def test_annotated_tag_resolves_commit(monkeypatch):
    remote = GitHub("example/plugin")
    values = iter(
        [
            {"object": {"type": "tag", "sha": "b" * 40}},
            {"object": {"type": "commit", "sha": SHA}},
        ]
    )
    monkeypatch.setattr(remote, "api", lambda *a, **k: next(values))
    assert remote.tag_commit("v1.8.0") == SHA


def test_runtime_ast_checks_absolute_logging_not_relative(monkeypatch, tmp_path):
    root = candidate(tmp_path)
    (root / "shared").mkdir()
    module = root / "shared/example.py"
    monkeypatch.setattr(
        subprocess, "check_output", lambda *a, **kw: b"shared/example.py\0"
    )
    module.write_text("from .logging_util import helper\n", encoding="utf-8")
    runtime_contracts(root)
    module.write_text("from logging import INFO\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Forbidden runtime logging"):
        runtime_contracts(root)


@pytest.mark.parametrize(
    ("name", "code", "dependency"),
    [
        (
            "shared/util.py",
            "import os, config.reader as reader",
            "L0 shared -> L1 config",
        ),
        ("shared/util.py", "from .. import storage", "L0 shared -> L1 storage"),
        ("shared/util.py", "from ai import batch", "L0 shared -> L2 ai"),
        ("shared/util.py", "import main", "L0 shared -> L3 main"),
        (
            "config/reader.py",
            "from ..media_support import client",
            "L1 config -> L2 media_support",
        ),
        (
            "config/sub/reader.py",
            "from ... import rendering",
            "L1 config -> L2 rendering",
        ),
        (
            "storage/db.py",
            "def load():\n    import delivery.sender",
            "L1 storage -> L2 delivery",
        ),
        (
            "storage/db.py",
            "from ..scheduler import runner",
            "L1 storage -> L3 scheduler",
        ),
        (
            "config/groups.py",
            f"import {PLUGIN}.plugin_api.api",
            "L1 config -> L3 plugin_api",
        ),
        (
            "config/groups.py",
            f"from {PLUGIN} import command_handlers",
            "L1 config -> L3 command_handlers",
        ),
        (
            "config/groups.py",
            "if TYPE_CHECKING:\n    pass\nelse:\n    import main",
            "L1 config -> L3 main",
        ),
    ],
)
def test_runtime_layer_rejects_upward_imports(name, code, dependency):
    with pytest.raises(ValueError, match=dependency) as error:
        _check_runtime_tree(name, ast.parse(code))
    assert f"{name}:{len(code.splitlines())}" in str(error.value)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("main.py", "from .delivery import sender"),
        ("scheduler/config.py", "from ..media_support import client"),
        ("delivery/sender.py", "from config import config_get"),
        ("storage/db.py", "def load():\n    from ..shared import utils"),
        ("shared/util.py", "from . import config\nfrom .storage import records"),
        ("shared/util.py", "from external.config import scheduler"),
        (
            "config/groups.py",
            "if TYPE_CHECKING:\n    from ..scheduler import ScheduleGroup",
        ),
        ("storage/db.py", "if typing.TYPE_CHECKING:\n    import plugin_api"),
    ],
)
def test_runtime_layer_allows_downward_local_and_type_imports(name, code):
    _check_runtime_tree(name, ast.parse(code))


@pytest.mark.parametrize(
    ("symbol", "code"),
    [
        ("migrate_legacy_grouped_config", "from config import {} as old"),
        ("migrate_default_group_config", "def {}(): pass"),
        ("migrate_group_content_policy", "async def {}(): pass"),
        ("migrate_group_schedule", "def run():\n    compat.{}()"),
        ("_cleanup_legacy_media_cache_once", "{}()"),
        ("_cleanup_legacy_media_cache_once", "getattr(plugin, '{}')()"),
        ("MEDIA_CACHE_CLEANUP_MIGRATION_KEY", "{} = 'key'"),
        ("MEDIA_CACHE_SEND_DELETE_MIGRATION_KEY", "key = compat.{}"),
        ("LEGACY_CONFIG_MIGRATION_KEY", "import config.{} as old"),
        ("DEFAULT_GROUP_CONFIG_MIGRATION_KEY", "key = {}"),
    ],
)
def test_runtime_rejects_retired_migration_symbols(symbol, code):
    with pytest.raises(ValueError, match=f"Retired migration symbol {symbol}"):
        _check_runtime_tree("main.py", ast.parse(code.format(symbol)))


def test_runtime_ignores_retired_names_in_documentation_and_data():
    code = '"""Removed migrate_group_schedule"""\nlabel = "LEGACY_CONFIG_MIGRATION_KEY"'
    _check_runtime_tree("main.py", ast.parse(code))


def test_gate_rejects_missing_node(monkeypatch):
    import shutil

    from scripts.check import prerequisites

    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="Node"):
        prerequisites()


def test_gate_rejects_stub_sdk(monkeypatch):
    import importlib

    from scripts.check import prerequisites

    class _Stub:
        __file__ = None

    monkeypatch.setattr(importlib, "import_module", lambda name: _Stub())
    with pytest.raises(RuntimeError, match="Real AstrBot SDK"):
        prerequisites()


def test_gate_rejects_unpinned_ruff(monkeypatch):
    from scripts import check

    monkeypatch.setattr(
        check,
        "ruff_command",
        lambda: ["ruff"],
    )
    monkeypatch.setattr(
        check.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, "ruff 0.0.1\n", ""),
    )
    with pytest.raises(RuntimeError, match="pinned 0.15.22"):
        check.prerequisites()


def test_gate_requires_git_checkout(tmp_path):
    from scripts.check import _require_git

    with pytest.raises(RuntimeError, match="git checkout"):
        _require_git(tmp_path)


def test_missing_local_dashboard_asset_is_rejected():
    from scripts.release import _validate_resources

    with pytest.raises(ValueError, match="Missing local asset"):
        _validate_resources(
            {"pages/dashboard/index.html": b'<script src="./gone.js"></script>'}
        )


def test_archive_refuses_to_overwrite_output(tmp_path, workspace_archive):
    existing = tmp_path / workspace_archive.name
    existing.write_bytes(b"existing archive")
    with pytest.raises(ValueError, match="already exists"):
        build_archive(ROOT, tmp_path)
    assert existing.read_bytes() == b"existing archive"


def test_pytest_config_makes_repository_importable_without_python_m():
    """Contributors often run bare `pytest`; scripts/ and top-level modules must resolve."""
    config = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "pythonpath = ." in config


def _match_text(path: str, pattern: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    match = re.search(pattern, text, re.MULTILINE)
    assert match is not None, f"pattern not found in {path}"
    return match.group(1)


def test_release_version_is_consistent():
    assert release_info(ROOT).version == _match_text(
        "metadata.yaml", r"^version:\s*([^\s]+)\s*$"
    )


def test_qq_official_requires_supported_astrbot_version():
    minimum = _match_text(
        "metadata.yaml",
        r'^astrbot_version:\s*["\']?>=([0-9]+\.[0-9]+\.[0-9]+)',
    )
    assert tuple(int(part) for part in minimum.split(".")) >= (4, 26, 0)


def test_metadata_lists_only_canonical_platform_names():
    text = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    section = text.split("support_platforms:", 1)[1].split("keywords:", 1)[0]
    platforms = re.findall(r"^  - ([a-z0-9_]+)\s*$", section, re.MULTILINE)
    assert platforms == ["aiocqhttp", "qq_official", "telegram", "lark", "weixin_oc"]


def test_readme_title_matches_metadata_display_name():
    metadata = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"^display_name:\s*(.+)$", metadata, re.MULTILINE)
    assert match is not None
    assert readme.startswith(f"# {match.group(1).strip()}\n")


def test_readme_includes_qq_official_screenshot():
    asset = ROOT / "docs" / "assets" / "readme" / "qq-official-markdown.png"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert asset.is_file()
    assert "./docs/assets/readme/qq-official-markdown.png" in readme


DOCUMENTS = {
    "README.md",
    "AGENTS.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "docs/configuration.md",
    "docs/subscriptions.md",
    "docs/troubleshooting.md",
    "docs/architecture.md",
    "docs/development.md",
}


def test_documentation_inventory_and_entrypoint_budgets():
    # 兼顾 CI 和未暂存的工作区，跳过已从工作区移除的索引条目。
    paths = subprocess.check_output(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            "*.md",
        ],
        cwd=ROOT,
    ).decode("utf-8")
    assert {
        name
        for name in paths.split("\0")
        if name
        and not name.startswith(("Temp/", "Progress/", ".agents/"))
        and (ROOT / name).is_file()
    } == DOCUMENTS
    for directory in ("docs/project", "docs/dev"):
        assert not (ROOT / directory).exists(), directory
    for name, limit in (("AGENTS.md", 170), ("CLAUDE.md", 5)):
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        assert len(lines) <= limit, name


class _MarkdownReader(HTMLParser):
    """用渲染后的可见标题生成锚点，同时覆盖 Markdown 和内嵌 HTML 链接。"""

    def __init__(self, markdown: str):
        super().__init__()
        self.links: list[str] = []
        self.anchors: set[str] = set()
        self.heading: list[str] | None = None
        # AstrBot 的 telegramify-markdown 已依赖 pyromark。代码示例会被转义。
        self.feed(
            pyromark.html(
                markdown,
                options=pyromark.Options.ENABLE_TABLES
                | pyromark.Options.ENABLE_STRIKETHROUGH,
            )
        )
        self.close()

    def handle_starttag(self, tag, attrs):
        if re.fullmatch(r"h[1-6]", tag):
            self.heading = []
        for key, value in attrs:
            if key in {"href", "src"} and value:
                self.links.append(value)

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)

    def handle_endtag(self, tag):
        if self.heading is None or not re.fullmatch(r"h[1-6]", tag):
            return
        title = "".join(self.heading).lower()
        self.heading = None
        base = "".join(
            c for c in title if c in " -_" or unicodedata.category(c)[0] in "LMN"
        ).replace(" ", "-")
        anchor = base
        suffix = 0
        while anchor in self.anchors:
            suffix += 1
            anchor = f"{base}-{suffix}"
        self.anchors.add(anchor)


def test_markdown_reader_handles_duplicate_headings_and_ignores_examples():
    page = _MarkdownReader(
        "## 一键部署 **Nitter**！\n## 一键部署 NITTER\n## 一键部署 Nitter\n"
        "## `get_id`（v3.0）\n[转到][ref] ![图片](a.png) <img src='b.jpg'>\n\n"
        "[ref]: ./doc.md#intro\n\n`[示例](x)`\n~~~md\n# 隐藏\n[示例](y)\n~~~\n"
        "\n    [示例](z)\n"
    )
    assert page.anchors == {
        "一键部署-nitter",
        "一键部署-nitter-1",
        "一键部署-nitter-2",
        "get_idv30",
    }
    assert page.links == ["./doc.md#intro", "a.png", "b.jpg"]


def test_documentation_local_links_and_heading_anchors():
    pages = {}
    for name in sorted(DOCUMENTS):
        source = ROOT / name
        markdown = source.read_text(encoding="utf-8")
        if name == "CHANGELOG.md":
            # 旧版 Telegram 消息格式示例漏了反引号。只标记这处示例，保留原始发布记录。
            markdown = markdown.replace(
                "Telegram 首行改为 [@作者](链接)",
                "Telegram 首行改为 `[@作者](链接)`",
                1,
            )
        pages[source] = _MarkdownReader(markdown)
    errors = []
    for source, page in pages.items():
        for link in page.links:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                continue
            target = (
                (source.parent / unquote(url.path)).resolve() if url.path else source
            )
            location = f"{source.relative_to(ROOT)} -> {unquote(link)}"
            if not target.is_relative_to(ROOT) or not target.is_file():
                errors.append(f"目标文件不存在或越界 {location}")
            elif url.fragment and target.suffix.lower() == ".md":
                if (
                    target not in pages
                    or unquote(url.fragment) not in pages[target].anchors
                ):
                    errors.append(f"标题锚点不存在 {location}")
    assert not errors, "\n".join(errors)


def test_release_workflow_is_fail_closed_and_pr_safe():
    text = (ROOT / ".github/workflows/release-from-changelog.yml").read_text(
        encoding="utf-8"
    )
    workflow = yaml.safe_load(text)
    # PyYAML's YAML 1.1 loader treats the unquoted GitHub key `on` as True.
    events = workflow.get("on", workflow.get(True))
    assert events["pull_request"]["branches"] == ["main", "refactor/v3"]
    assert events["push"]["branches"] == ["main"]
    assert "pull_request_target" not in events
    dispatch = events["workflow_dispatch"]
    assert dispatch["inputs"]["publish"]["default"] is False
    assert dispatch["inputs"]["publish"]["type"] == "boolean"
    assert workflow["permissions"] == {"contents": "read"}
    check = workflow["jobs"]["check"]
    release = workflow["jobs"]["release"]
    assert check["permissions"] == {
        "actions": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    assert release["needs"] == "check"
    assert release["if"] == (
        "github.ref == 'refs/heads/main' && needs.check.outputs.should_release == 'true'"
    )
    assert release["permissions"] == {"contents": "write"}
    gate = next(
        step for step in check["steps"] if "scripts/check.py" in step.get("run", "")
    )
    assert gate["if"] == "steps.reuse.outputs.reused != 'true'"
    (reuse,) = [step for step in check["steps"] if "GH_TOKEN" in step.get("env", {})]
    assert reuse["id"] == "reuse"
    assert reuse["if"] == "github.event_name == 'push'"
    assert reuse["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert reuse["env"]["BEFORE_SHA"] == "${{ github.event.before }}"
    record = next(
        step
        for step in check["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert record["if"] == "github.event_name == 'pull_request'"
    assert any(
        "scripts/release.py publish" in step.get("run", "") for step in release["steps"]
    )
    assert "--clobber" not in text and "tag_prefix" not in text
    for job in (check, release):
        checkout = next(
            step
            for step in job["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["persist-credentials"] is False
        assert job["timeout-minutes"] <= 30


def test_manual_dispatch_does_not_publish_by_default():
    text = (ROOT / ".github/workflows/release-from-changelog.yml").read_text(
        encoding="utf-8"
    )
    candidate = text.split("id: candidate", 1)[1].split(
        "name: Publish verified commit", 1
    )[0]
    assert "PUBLISH_INPUT: ${{ inputs.publish }}" in candidate
    assert 'if [ "$PUBLISH_INPUT" = true ]' in candidate


# 帮助图内容与生成工具


@pytest.fixture(scope="module")
def help_source():
    """Load the poster's pure builders without requiring a browser installation."""
    tree = ast.parse(
        (ROOT / "scripts/render_tweet_help.py").read_text(encoding="utf-8")
    )
    constants = {"ROOT", "WIDTH", "POSTER", "GROUPS", "CSS"}
    nodes = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id in constants
                for target in node.targets
            )
        )
        or (isinstance(node, ast.FunctionDef) and node.name in {"esc", "build_html"})
    ]
    namespace = {
        "__file__": str(ROOT / "scripts/render_tweet_help.py"),
        "Path": Path,
        "base64": base64,
        "html": html,
    }
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), "tweet_help", "exec"),
        namespace,
    )
    return namespace


def test_help_commands_match_registered_handlers(help_source):
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    groups = {}
    commands = []
    for method in plugin.body:
        if not isinstance(method, ast.AsyncFunctionDef):
            continue
        for decorator in method.decorator_list:
            if not isinstance(decorator, ast.Call) or not isinstance(
                decorator.func, ast.Attribute
            ):
                continue
            if decorator.func.attr == "command_group":
                groups[method.name] = ast.literal_eval(decorator.args[0])
            elif decorator.func.attr == "command":
                command = ast.literal_eval(decorator.args[0])
                parent = decorator.func.value
                if isinstance(parent, ast.Name) and parent.id in groups:
                    command = f"{groups[parent.id]} {command}"
                commands.append(command)

    entries = [entry for group in help_source["GROUPS"] for entry in group["entries"]]
    displayed = [help_source["POSTER"]["help_command"].removeprefix("/")] + [
        entry["id"] for entry in entries
    ]
    assert len(displayed) == len(set(displayed)) == len(commands)
    assert set(displayed) == set(commands)
    assert all("example" not in entry for entry in entries)


@pytest.mark.parametrize(
    ("command", "arguments"),
    [
        ("推文", "<用户名> [数量]"),
        ("推图", "<用户名> [数量] [图片/视频]"),
        ("推文搜索", "<关键词或标签> [-数量] [-top/-last]"),
        ("推文搜图", "<关键词或标签> [-数量] [-top/-last]"),
        ("订阅导出", "[分组名]"),
        ("订阅导入", "<用户名列表> [分组名]"),
        ("订阅删除", "<用户名列表> [分组名]"),
        ("标签导入", "<标签或关键词列表> <分组名>"),
        ("标签删除", "<标签或关键词列表> <分组名>"),
        ("推文黑名单 添加", "<用户名列表>"),
        ("推文黑名单 删除", "<用户名列表>"),
        ("推文黑名单 查看", ""),
        ("推文检查", "[分组名]"),
        ("推文暂停", "[分组名]"),
        ("推文恢复", "[分组名]"),
        ("镜像测试", "[用户名] [数量] <实例URL>"),
        ("推文记录清理", "[分组名]"),
        ("推特热搜", ""),
        ("订阅列表", ""),
        ("订阅去重", ""),
        ("推文状态", ""),
        ("推文缓存清理", ""),
    ],
)
def test_help_parameter_contract(help_source, command, arguments):
    usages = {
        entry["id"]: entry["usage"]
        for group in help_source["GROUPS"]
        for entry in group["entries"]
    }
    assert usages[command] == f"/{command} {arguments}".rstrip()


class _UsageReader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_usage = False
        self.usages = []

    def handle_starttag(self, tag, attrs):
        if tag == "p" and dict(attrs).get("class") == "usage":
            self.in_usage = True

    def handle_endtag(self, tag):
        if tag == "p":
            self.in_usage = False

    def handle_data(self, data):
        if self.in_usage:
            self.usages.append(data)


def test_help_html_preserves_literal_parameter_brackets(help_source):
    document = help_source["build_html"]()
    reader = _UsageReader()
    reader.feed(document)
    expected = [
        entry["usage"] for group in help_source["GROUPS"] for entry in group["entries"]
    ]
    assert reader.usages == expected
    assert "&lt;用户名&gt;" in document
    assert "<用户名>" not in document
    assert "sans-serif" in document
    assert "data:font/woff2" not in document
    assert "data:image/png;base64," in document


def test_bundled_help_is_fixed_width_palette_png(help_source):
    with Image.open(ROOT / "rendering/assets/tweet_help.png") as image:
        assert image.format == "PNG"
        assert image.mode == "P"
        assert image.width == help_source["WIDTH"] == 1440
        assert image.height > 0
        assert len(image.getpalette()) == 768
        assert image.getcolors(maxcolors=256) is not None
    with Image.open(ROOT / "rendering/assets/tweet_help.png") as image:
        image.verify()
