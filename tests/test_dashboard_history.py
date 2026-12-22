"""Dashboard history presentation and host/preview theme behavior."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for dashboard behavior checks")
    result = subprocess.run(
        [node],
        input=script,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_history_labels_and_statuses():
    source = (ROOT / "pages/dashboard/views.js").read_text(encoding="utf-8")
    run_node(
        r"""
const assert = require('node:assert/strict');
const state = { historySelection: new Set() };
function h(tag, props = {}, children = []) { return { tag, props, children: children.filter(Boolean) }; }
function relativeTime() { return '刚刚'; }
function formatDateTime() { return '2026-11-06 00:30:26'; }
function svgIcon() { return ''; }
function find(node, predicate) {
  if (predicate(node)) return node;
  for (const child of node.children || []) { const match = find(child, predicate); if (match) return match; }
}
"""
        + source
        + r"""
assert.equal(historySourceLabel('scheduled'), '定时轮询');
assert.equal(historySourceLabel('scheduled', true), '定时轮询 (scheduled)');
assert.equal(historySourceLabel('replay'), '历史重推');
assert.equal(historySourceLabel('replay', true), '历史重推 (replay)');
for (const unknown of ['future_source', '__proto__', 'constructor']) {
  assert.equal(historySourceLabel(unknown), unknown);
}
assert.equal(historySourceLabel(''), '-');
assert.deepEqual(HISTORY_STATUS_OPTIONS, [
  { value: '', text: '全部状态' }, { value: 'success', text: '已送达' },
  { value: 'partial_failed', text: '部分失败' }, { value: 'failed', text: '发送失败' },
  { value: 'uncertain', text: '投递待核实' },
]);
for (const [delivery_status, label, color] of [
  ['success', '已送达', 'ready'], ['partial_failed', '部分失败', 'warn'], ['failed', '发送失败', 'error'],
  ['uncertain', '投递待核实', 'warn'],
]) {
  const row = historyRow({ id: 7, username: 'author', source: 'scheduled', delivery_status });
  const status = find(row, n => n.props?.text === label);
  assert.ok(status.props.class.split(/\s+/).includes(color));
  assert.ok(find(row, n => n.props?.text === '定时轮询'));
}
"""
    )


def test_history_header_and_filtered_page_numbering():
    source = (ROOT / "pages/dashboard/views.js").read_text(encoding="utf-8")
    run_node(
        r"""
const assert = require('node:assert/strict');
const state = { historySelection: new Set(), groups: [] };
const els = { historyView: {}, historyContent: { replaceChildren(node) { this.tree = node; } } };
function h(tag, props = {}, children = []) { return { tag, props, children: children.filter(Boolean) }; }
function relativeTime() { return '刚刚'; }
function formatDateTime() { return '2026-11-06 00:30:26'; }
function svgIcon() { return ''; }
"""
        + source
        + r"""
for (const offset of [0, 20, 50, 150]) {
  state.history = { offset, records: [1, 2].map(id => ({ id, delivery_status: 'success' })) };
  renderHistory();
  const table = els.historyContent.tree;
  assert.equal(table.props.role, 'table');
  assert.deepEqual(table.children[0].children.map(n => n.props.text), [
    '选择', '序号', '推文内容', '状态', '投递信息', '来源', '操作',
  ]);
  assert.ok(table.children[0].children.every(n => n.props.role === 'columnheader'));
  assert.equal(table.children[0].children[3].props.class, 'history-status');
  const rows = table.children[1].children;
  assert.ok(rows.every(r => r.children[3].props.class === 'history-status'));
  assert.deepEqual(rows.map(r => r.children[1].props.text), [offset + 1, offset + 2]);
  assert.ok(rows.every(r => r.children.length === 7 && r.children.every(c => c.props.role === 'cell')));
}
state.history = { offset: 0, records: [] };
renderHistory();
assert.equal(els.historyContent.tree.children[1].children[0].children[0].props.text, '暂无推送历史记录');
"""
    )


def test_host_theme_updates_cannot_be_pinned_by_plugin():
    source = (ROOT / "pages/dashboard/ui.js").read_text(encoding="utf-8")
    theme = source[source.index("function initTheme()") :]
    run_node(
        r"""
const assert = require('node:assert/strict');
const classes = new Set(['dark-theme']);
const document = { documentElement: { classList: {
  contains: name => classes.has(name),
  toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
} } };
const window = { parent: {} };
let context = {}, callback;
const bridge = { getContext: () => context, onContext: fn => { callback = fn; } };
const els = { themeToggleBtn: {}, themeLabel: {} };
"""
        + theme
        + r"""
initTheme();
assert.ok(classes.has('dark-theme'), 'preserve URL-selected theme before host arrives');
assert.equal(els.themeToggleBtn.hidden, true);
callback({ isDark: false });
assert.ok(classes.has('light-theme'));
toggleTheme();
assert.ok(classes.has('light-theme'), 'embedded theme must follow host');
callback({ isDark: true });
assert.ok(classes.has('dark-theme'));
callback({ locale: 'zh-CN' });
assert.ok(classes.has('dark-theme'), 'unrelated context must not reset theme');
context = { isDark: false };
window.parent = window;
initTheme();
assert.equal(els.themeToggleBtn.hidden, false);
toggleTheme();
assert.ok(classes.has('dark-theme'), 'standalone preview still switches');
callback({ isDark: false });
assert.ok(classes.has('light-theme'), 'preview switching must not block future host updates');
"""
    )


def test_first_frame_uses_host_url_before_system_preference():
    source = (ROOT / "pages/dashboard/index.html").read_text(encoding="utf-8")
    inline = source.split("<script>", 1)[1].split("</script>", 1)[0]
    run_node(
        r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
"""
        + "const inline = "
        + json.dumps(inline)
        + r""";
for (const [search, systemDark, expected] of [
  ['?theme=dark', false, true], ['?theme=light', true, false], ['', true, true], ['', false, false],
]) {
  const classes = new Set();
  vm.runInNewContext(inline, {
    URLSearchParams,
    window: { location: { search }, matchMedia: () => ({ matches: systemDark }) },
    document: { documentElement: { classList: { toggle: (name, on) => on ? classes.add(name) : classes.delete(name) } } },
  });
  assert.equal(classes.has('dark-theme'), expected);
  assert.equal(classes.has('light-theme'), !expected);
}
"""
    )


def test_cache_feedback_survives_timeout_late_response_and_refresh_failure():
    source = (ROOT / "pages/dashboard/data.js").read_text(encoding="utf-8")
    boot = (ROOT / "pages/dashboard/boot.js").read_text(encoding="utf-8")
    boot = boot[: boot.index("/* 存储运维")]
    run_node(
        r"""
const assert = require('node:assert/strict');
const state = {view:'storage'};
const notices = [];
let confirm, resolvePost;
const timers = new Map();
let timerId = 0;
let cacheChecksComplete = false;
process.on('beforeExit', () => assert.ok(cacheChecksComplete, 'cache checks must finish every awaited scenario'));
function setTimeout(callback, delay) { timers.set(++timerId, {callback, delay}); return timerId; }
function clearTimeout(id) { timers.delete(id); }
function setBusy() {}
function hideAlert() {}
function showAlert(...args) { notices.push(args); }
function openConfirm(value) { confirm = value; }
function markData() {}
let apiPost = () => new Promise(resolve => { resolvePost = resolve; });
let apiGet = () => Promise.reject(new Error('refresh failed'));
"""
        + source
        + boot
        + r"""
(async () => {
  confirmClearCache();
  const pending = confirm.action();
  assert.equal(state.actionBusy, true);
  const firstPost = resolvePost;
  const duplicate = confirm.action();
  assert.equal(resolvePost, firstPost, 'duplicate confirmation must share the active operation');
  assert.equal(timers.size, 1);
  await duplicate;
  const timeout = [...timers.values()].find(timer => timer.delay === 30000);
  assert.ok(timeout);
  timeout.callback();
  await pending;
  assert.equal(state.actionBusy, false);
  assert.equal(notices.length, 1);
  assert.equal(notices[0][1], 'error');
  assert.match(notices[0][0], /尚未返回/);
  const count = notices.length;
  resolvePost({result:{removed:100}});
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(notices.length, count);
  apiPost = async () => ({result:{removed:2, failed:1, skipped_active:3}});
  confirmClearCache();
  await confirm.action();
  assert.equal(state.actionBusy, false);
  assert.equal(notices.at(-2)[1], 'warn');
  assert.ok(notices.at(-2)[0].includes('2'));
  assert.ok(notices.at(-2)[0].includes('3'));
  assert.equal(notices.at(-1)[1], 'warn');
  assert.ok(notices.at(-1)[0].includes('refresh failed'));
  assert.equal(timers.size, 0);
  cacheChecksComplete = true;
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )


def test_recent_pushes_redaction_and_action_drain():
    data_source = (ROOT / "pages/dashboard/data.js").read_text(encoding="utf-8")
    views_source = (ROOT / "pages/dashboard/views.js").read_text(encoding="utf-8")
    run_node(
        r"""
const assert = require('node:assert/strict');
const requests = [];
let opened = null;
let drained = 0;
const state = {
  view: 'overview',
  groups: [],
  recentPushes: [],
  history: { records: [{ id: 1, delivery_status: 'success', instance: 'https://a.test/secret?t=1' }] },
  historySelection: new Set(),
  pendingHistoryApply: false,
  actionBusy: false,
  busyLabel: '',
};
function h(tag, props = {}, children = []) { return { tag, props, children: children.filter(Boolean) }; }
function relativeTime() { return '刚刚'; }
function formatDateTime() { return '2026-11-06 00:30:26'; }
function svgIcon() { return ''; }
function setBusy() {}
function hideAlert() {}
function showAlert() {}
function markData() {}
function openSheet(payload) { opened = payload; }
function closeSheet() { opened = null; }
function reloadOverviewData() { return Promise.resolve({}); }
function applyHistoryFilters() { drained++; }
function apiGet(path, params) {
  requests.push({ path, params });
  return Promise.resolve({
    records: [{
      id: 99,
      group_id: 'g1',
      username: 'list:123',
      group_type: 'list',
      author_username: 'Sky_Lab',
      subscription_source: 'List 123',
      delivery_status: 'success',
      instance: 'https://nitter.internal:8443/private-path?token=xyz#hash',
      target_umo: 'telegram:GroupMessage:1',
      source: 'scheduled',
    }],
  });
}
"""
        + views_source
        + data_source
        + r"""
assert.equal(redactInstanceLabel('https://nitter.internal:8443/private-path?token=xyz#hash'), 'https://nitter.internal:8443');
assert.equal(redactInstanceLabel('http://127.0.0.1:8080/foo'), 'http://127.0.0.1:8080');
assert.equal(redactInstanceLabel(''), '');

(async () => {
  await refreshRecentPushes();
  assert.deepEqual(requests, [{ path: 'web/history', params: { limit: RECENT_PUSH_LIMIT, offset: 0 } }]);
  assert.equal(state.recentPushes.length, 1);

  const record = state.recentPushes[0];
  for (const row of [deployRow(record), historyRow(record, 1)]) {
    const rendered = JSON.stringify(row);
    assert.ok(rendered.includes('@Sky_Lab'));
    assert.ok(!rendered.includes('@list:'));
  }
  assert.equal(historyAuthor({ ...record, author_username: '' }), 'List 123');
  const tagRow = historyRow({ ...record, group_type: 'tag', username: 'q:#space', subscription_source: '搜索「#space」' }, 1);
  assert.ok(JSON.stringify(tagRow).includes('"text":"#space"'));
  openHistoryDetail(99);
  const allText = JSON.stringify(opened.body);
  assert.ok(allText.includes('@Sky_Lab'));
  assert.ok(allText.includes('List 123'));
  assert.ok(allText.includes('https://nitter.internal:8443'));
  assert.ok(!allText.includes('private-path'));
  assert.ok(!allText.includes('token=xyz'));

  state.pendingHistoryApply = true;
  await withAction(async () => ({ message: 'ok' }), 'ok', { reload: false });
  assert.equal(drained, 1);
  assert.equal(state.pendingHistoryApply, false);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )


def test_content_dropdown_preserves_draft_and_payload():
    source = (ROOT / "pages/dashboard/groups.js").read_text(encoding="utf-8")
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
    card = source[
        source.index("function groupCard(") : source.index(
            "function groupPushControls("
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
const d = snapshotGroup({ group_id: gid, group_type: "blogger", media_only_enabled: true,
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
function nodeText(node) {
  return [node?.props?.text, ...(node?.children || []).map(nodeText)].filter(Boolean).join(" ");
}
function isGroupDirty() { return false; }
function groupHealthInfo() { return { count: 0 }; }
function replayTargetShortLabel(umo) { return umo; }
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

const blogger = state.groups[0];
blogger.group_type = "blogger";
blogger.filter_sensitive_available = false;
d.filter_sensitive_enabled = true;
openGroupSheet(gid);
assert.match(nodeText(sheet.body), /仅 Nitter 模式下.*不生效/);
assert.match(nodeText(groupCard(blogger, new Set())), /仅 Nitter.*不生效/);
assert.equal(buildGroupPayload(d).filter_sensitive_enabled, true);

blogger.filter_sensitive_available = true;
openGroupSheet(gid);
assert.match(nodeText(sheet.body), /只过滤 FxTwitter/);
assert.match(nodeText(groupCard(blogger, new Set())), /敏感推文过滤:\s+已开启/);

for (const groupType of ["tag", "list"]) {
  const group = { ...d, group_type: groupType, filter_sensitive_available: false };
  state.groups = [group];
  state.groupDrafts[gid] = snapshotGroup(group);
  toggles.clear();
  openGroupSheet(gid);
  assert.equal(toggles.has("过滤敏感推文"), false);
  assert.doesNotMatch(nodeText(sheet.body), /过滤敏感推文/);
  assert.doesNotMatch(nodeText(groupCard(group, new Set())), /敏感推文过滤/);
}
""".replace("SELECTOR", selector)
    run_node(harness + snapshot + payload + editor + card + scenarios)


def test_group_target_preserves_session_end_and_copies_full_umo():
    source = (ROOT / "pages/dashboard/groups.js").read_text(encoding="utf-8")
    run_node(
        """
const assert = require("node:assert/strict");
const h = (tag, attrs, children) => ({ tag, attrs, children });
const copied = [];
const copyPlainText = async text => copied.push(text);
const pushNotice = () => {};
const svgIcon = () => "";
"""
        + source[
            source.index("function renderTargetChips(") : source.index(
                "function renderTargets("
            )
        ]
        + """
(async () => {
  const targets = ["bot:GroupMessage:123", "bot:GroupMessage:!room:server.example"];
  const list = renderTargetChips({}, { push_targets: targets });
  for (const chip of list.children) {
    const button = chip.children[0];
    const suffix = button.children[1];
    assert.equal(suffix.attrs.dir, "rtl");
    assert.equal(suffix.children[0].attrs.dir, "ltr");
    assert.equal(button.children[0].attrs.text + suffix.children[0].attrs.text, chip.attrs.title);
    await button.attrs.onClick();
  }
  assert.deepEqual(copied, targets);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )


def test_group_editor_locked_only_while_saving():
    source = (ROOT / "pages/dashboard/groups.js").read_text(encoding="utf-8")
    run_node(
        """
const assert = require("node:assert/strict");
const editor = { inert: false };
const els = { sheetBody: { querySelector: sel => sel === ".group-editor" ? editor : null } };
const state = { groupDrafts: { g: {} } };
async function withAction(action) { await action(); }
let finish;
function persistGroupDraft() { return new Promise((resolve,reject) => { finish = {resolve,reject}; }); }
"""
        + source[
            source.index("async function saveGroup(") : source.index(
                "async function persistGroupDraft("
            )
        ]
        + """
(async () => {
  for (const fail of [false,true]) {
    const saved = saveGroup("g");
    assert.equal(editor.inert, true);
    if (fail) {
      finish.reject(new Error("save failed"));
      await assert.rejects(saved, /save failed/);
    } else {
      finish.resolve();
      await saved;
    }
    assert.equal(editor.inert, false);
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    )
