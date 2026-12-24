"""Dashboard history presentation and host/preview theme behavior."""

import json

from tests.dashboard_node import DashboardScripts, run_node


def test_history_labels_and_statuses():
    run_node(
        r"""
const state = { historySelection: new Set() };
function h(tag, props = {}, children = []) { return { tag, props, children: children.filter(Boolean) }; }
function relativeTime() { return '刚刚'; }
function formatDateTime() { return '2026-11-06 00:30:26'; }
function svgIcon() { return ''; }
function find(node, predicate) {
  if (predicate(node)) return node;
  for (const child of node.children || []) { const match = find(child, predicate); if (match) return match; }
}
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
""",
        ("views.js",),
    )


def test_history_header_and_filtered_page_numbering():
    run_node(
        r"""
const state = { historySelection: new Set(), groups: [] };
const els = { historyView: {}, historyContent: { replaceChildren(node) { this.tree = node; } } };
function h(tag, props = {}, children = []) { return { tag, props, children: children.filter(Boolean) }; }
function relativeTime() { return '刚刚'; }
function formatDateTime() { return '2026-11-06 00:30:26'; }
function svgIcon() { return ''; }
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
""",
        ("views.js",),
    )


def test_host_theme_updates_cannot_be_pinned_by_plugin():
    run_node(
        r"""
const classes = new Set(['dark-theme']);
const document = { documentElement: { classList: {
  contains: name => classes.has(name),
  toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
} } };
const window = { parent: {} };
let context = {}, callback;
const bridge = { getContext: () => context, onContext: fn => { callback = fn; } };
const els = { themeToggleBtn: {}, themeLabel: {} };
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
""",
        ("ui.js",),
    )


def test_first_frame_uses_host_url_before_system_preference():
    inline = "\n".join(DashboardScripts().inline)
    run_node(
        "const inline = "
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
""",
        (),
    )


def test_cache_feedback_survives_timeout_late_response_and_refresh_failure():
    run_node(
        r"""
state.view = 'storage';
const notices = [];
let confirm, resolvePost;
const timers = new Map();
let timerId = 0;
function setTimeout(callback, delay) { timers.set(++timerId, {callback, delay}); return timerId; }
function clearTimeout(id) { timers.delete(id); }
function setBusy() {}
function hideAlert() {}
function showAlert(...args) { notices.push(args); }
function openConfirm(value) { confirm = value; }
function markData() {}
apiPost = () => new Promise(resolve => { resolvePost = resolve; });
apiGet = () => Promise.reject(new Error('refresh failed'));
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
})()
"""
    )


def test_recent_pushes_redaction_and_action_drain():
    run_node(
        r"""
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
})()
""",
        ("data.js", "views.js"),
    )
