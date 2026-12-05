"""Run the real dashboard content selector and payload functions in Node."""

from pathlib import Path
import shutil
import subprocess

import pytest


def test_content_dropdown_preserves_draft_and_payload():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for dashboard behavior checks")
    source = (
        Path(__file__).resolve().parents[1] / "pages/dashboard/groups.js"
    ).read_text(encoding="utf-8")
    snapshot = source[
        source.index("const EDITABLE_FIELDS") : source.index("/* 输入校验")
    ]
    payload = source[
        source.index("function buildGroupPayload") : source.index(
            "function syncGroupDrafts"
        )
    ]
    selector = source[
        source.index("  const contentSelect = createSelect") : source.index(
            '  const body = h("div"'
        )
    ]
    editor = source[
        source.index("function openGroupSheet(") : source.index(
            "function sheetHasDraftChanges("
        )
    ]
    harness = r"""
const assert = require("node:assert/strict");
let callback;
let options;
let initialValue;
function createSelect(params) { options = params.options; initialValue = params.value; return { onChange(fn) { callback = fn; } }; }
let writes = 0;
function updateDraft(groupId, key, value) { assert.equal(groupId, "group"); writes++; d[key] = value; }
const gid = "group";
"""
    scenarios = r"""
const d = snapshotGroup({ group_id: gid, media_only_enabled: true,
  push_targets: ['bot:GroupMessage:1'], invalid_push_targets: ['broken target'],
  watch_users: ['nasa'], invalid_watch_users: ['broken author'],
});
assert.equal(d.media_only_enabled, "仅媒体（保留作者）");
assert.equal(snapshotGroup({ media_only_enabled: false }).media_only_enabled, "完整推文");
assert.equal(d.filter_sensitive_enabled, false);
for (const enabled of [true, false]) {
  const draft = snapshotGroup({ group_id: gid, filter_sensitive_enabled: enabled });
  assert.equal(draft.filter_sensitive_enabled, enabled);
  draft.name = "renamed";
  assert.equal(snapshotGroup(buildGroupPayload(draft)).filter_sensitive_enabled, enabled);
}
SELECTOR
assert.equal(writes, 0);
assert.equal(initialValue, "仅媒体（保留作者）");
assert.deepEqual(options.map(o => o.value), ["完整推文", "仅媒体（保留作者）", "仅媒体（不含文字）"]);
callback("仅媒体（不含文字）");
assert.equal(writes, 1);
assert.equal(buildGroupPayload(d).media_only_enabled, "仅媒体（不含文字）");
assert.equal(snapshotGroup(buildGroupPayload(d)).media_only_enabled, "仅媒体（不含文字）");
assert.deepEqual(buildGroupPayload(d).push_targets, ['bot:GroupMessage:1', 'broken target']);
assert.deepEqual(buildGroupPayload(d).watch_users, ['nasa', 'broken author']);
d.invalid_push_targets = [];
d.invalid_watch_users = [];
assert.deepEqual(buildGroupPayload(d).push_targets, ['bot:GroupMessage:1']);
assert.deepEqual(buildGroupPayload(d).watch_users, ['nasa']);

const state = { groups: [d], groupDrafts: { [gid]: d } };
const toggles = new Map();
let sheet;
function h(tag, props, children) { return { tag, props, children }; }
function toggleRow(value, label, onChange) { toggles.set(label, { value, onChange }); return {}; }
function renderEntities() { return []; }
function renderTargets() { return []; }
function openSheet(value) { sheet = value; }
function refreshSheetSaveState() {}
openGroupSheet(gid);
assert.equal(sheet.kind, "group");
const sensitive = toggles.get("过滤敏感推文");
assert.equal(sensitive.value, false);
for (const enabled of [true, false]) {
  sensitive.onChange(enabled);
  assert.equal(d.filter_sensitive_enabled, enabled);
  assert.equal(snapshotGroup(buildGroupPayload(d)).filter_sensitive_enabled, enabled);
}
""".replace("SELECTOR", selector)
    result = subprocess.run(
        [node],
        input=harness + snapshot + payload + editor + scenarios,
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
