"""Dashboard 脚本加载顺序与页面交互。"""

import ast
import asyncio
import json
import re
from types import SimpleNamespace

from plugin_api.api import NitterWebAPI
from tests.dashboard_node import DASHBOARD_JS_FILES, ROOT, DashboardScripts, run_node

# 脚本加载顺序与导航


def _dashboard_js_source() -> str:
    return "\n".join(
        (ROOT / "pages" / "dashboard" / name).read_text(encoding="utf-8")
        for name in DASHBOARD_JS_FILES
    )


def test_dashboard_script_tags_match_load_order():
    """index.html 的 <script src> 顺序必须与 DASHBOARD_JS_FILES 一致。"""
    srcs = [src for src in DashboardScripts().sources if src.startswith("./")]
    assert srcs == [f"./{name}" for name in DASHBOARD_JS_FILES]


def test_dashboard_sandbox_does_not_access_local_storage():
    source = _dashboard_js_source()
    index = (ROOT / "pages/dashboard/index.html").read_text(encoding="utf-8")
    # AstrBot Pages uses an opaque origin; accessing localStorage breaks startup.
    for text in (source, index):
        assert not re.search(
            r"localStorage\s*[.\[]|window\s*\[\s*[\"']localStorage[\"']\s*\]", text
        )
    assert "/api/plugin/page/bridge-sdk.js" in DashboardScripts().sources


def test_attention_nav_covers_every_overview_attention_key():
    """总览「需要关注」的每个非分组条目都必须在 ATTENTION_NAV 中有有效目标。"""
    tree = ast.parse(
        (ROOT / "plugin_api" / "api_overview.py").read_text(encoding="utf-8")
    )
    backend_keys = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name not in {
            "_overview_attention_items",
            "_overview_group_diagnostics",
        }:
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Dict):
                continue
            names = {k.value for k in sub.keys if isinstance(k, ast.Constant)}
            consts = {
                k.value: v.value
                for k, v in zip(sub.keys, sub.values)
                if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)
            }
            if "key" in consts and "group_id" not in names:
                backend_keys.add(consts["key"])

    nav = json.loads(run_node("console.log(JSON.stringify(ATTENTION_NAV))"))
    nav_keys = set(nav)

    assert backend_keys, "没解析到后端 attention key，断言本身失效了"
    assert backend_keys <= nav_keys, f"缺少跳转目标：{sorted(backend_keys - nav_keys)}"

    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    schema_keys = {key for key, item in schema.items() if not item.get("invisible")}
    config_targets = [
        (key, target["group"])
        for key, target in nav.items()
        if target["view"] == "config"
    ]
    assert config_targets, "没解析到 config 类跳转目标，断言本身失效了"
    for key, group in config_targets:
        assert group in schema_keys, f"{key} 指向不存在的配置分组 {group}"


def test_config_sections_search_dirty_save_and_diagnostic_jump():
    schema = asyncio.run(NitterWebAPI(SimpleNamespace(config={})).build_config_schema())
    run_node(
        "const schema = "
        + json.dumps(schema)
        + r""";
const root = els.configView;
const headings = () => root.querySelectorAll('h4').map(n => n.textContent);
const keys = () => root.querySelectorAll('.config-item').map(n => n.dataset.configKey);
const search = value => {
  const box = root.querySelector('.config-nav').querySelector('input');
  box.value = value;
  box.fire('input');
};
const posts = [];
apiGet = async path => path === 'web/config/schema' ? schema : {providers:[]};
apiPost = async (path, payload) => {
  posts.push([path, payload]);
  return {values:payload.changes, reloaded:true};
};
openConfirm = options => options.action();
(async () => {
  state.view = 'config';
  await reloadConfigState();
  assert.deepEqual(schema.groups.map(g => g.key), ['basic', 'push', 'media', 'ai_translation']);
  for (const g of schema.groups) {
    root.querySelector('[data-config-group="' + g.key + '"]').fire('click');
    assert.deepEqual(keys().sort(), g.items.map(i => i.key).sort());
    if (g.key === 'basic') assert.deepEqual(headings(), ['抓取与查询','链接预览','网络与代理']);
    if (g.key === 'push') assert.deepEqual(headings(), ['订阅管理','消息内容与合并']);
  }
  search('fxtwitter_base_url');
  assert.deepEqual(headings(), ['抓取与查询']);
  assert.deepEqual(keys(), ['fxtwitter_base_url']);
  search('链接预览');
  assert.equal(state.configActive, 'basic');
  assert.deepEqual(headings(), ['链接预览']);
  for (const key of ['auto_parse_tweet_links_enabled','link_preview_group_mode','link_preview_groups',
                     'link_preview_preferred_source','link_preview_arbiter_enabled']) assert.ok(keys().includes(key));
  assert.equal(root.querySelector('.config-group-head').children[1].textContent, '匹配 ' + keys().length + ' 项');
  const toggle = root.querySelector('[data-config-key="auto_parse_tweet_links_enabled"]').querySelector('input');
  toggle.checked = true;
  toggle.fire('change');
  assert.equal(configDirtyCount(schema.groups[0]), 1);
  search('代理');
  assert.deepEqual(headings(), ['抓取与查询', '网络与代理']);
  assert.ok(keys().includes('fxtwitter_base_url'));
  assert.ok(keys().includes('http_proxy_scope'));
  assert.match(root.querySelector('[data-config-group="basic"]').textContent, /1 改/);
  search('消息内容与合并');
  assert.equal(state.configActive, 'push');
  assert.deepEqual(headings(), ['消息内容与合并']);
  assert.equal(configDirtyCount(schema.groups[1]), 0);
  root.querySelector('[data-config-discard]').fire('click');
  assert.equal(configDraftDirty(), false);
  assert.deepEqual(state.configDraft, {});
  search('链接预览');
  commitConfigValue('auto_parse_tweet_links_enabled', true);
  await root.querySelector('[data-config-save]').fire('click');
  assert.deepEqual(posts, [['web/config/save', {changes:{auto_parse_tweet_links_enabled:true}}]]);
  assert.equal(configDraftDirty(), false);
  assert.equal(state.configJustSaved, true);
  const row = root.querySelector('[data-config-key="auto_parse_tweet_links_enabled"]');
  assert.equal(row.querySelector('input').checked, true);
  assert.match(row.querySelector('.config-hit-why').textContent, /区块标题/);
  search('merge_tweet_threshold');
  assert.equal(state.configActive, 'push');
  assert.deepEqual(keys(), ['merge_tweet_threshold']);
  state.view = 'overview';
  viewEnteredAt.set('config', Date.now());
  jumpAttention({key:'no_instances'});
  assert.equal(state.view, 'config');
  assert.equal(state.configActive, 'basic');
  assert.equal(state.configSearch, '');
  assert.ok(keys().includes('instances'));
})()
""",
        dom=True,
    )


# 分组编辑


def test_content_dropdown_preserves_draft_and_payload():
    run_node(
        r"""
const group = {group_id:'g', group_type:'blogger', media_only_enabled:true,
  push_targets:['bot:GroupMessage:1'], invalid_push_targets:['broken target'],
  watch_users:['nasa'], invalid_watch_users:['broken author']};
const d = editGroup(group);
assert.equal(sheetKind, 'group');
assert.equal(snapshotGroup({media_only_enabled:false}).media_only_enabled, '完整推文');
assert.equal(d.media_only_enabled, '仅媒体（保留作者）');
assert.equal(isGroupDirty('g'), false);
const select = els.sheetBody.querySelectorAll('.dd').find(n => n.value === '仅媒体（保留作者）');
select.querySelector('.dd-trigger').fire('click');
assert.deepEqual(select.querySelectorAll('.dd-option').map(n => n.textContent),
  ['完整推文', '仅媒体（保留作者）', '仅媒体（不含文字）']);
select.value = '仅媒体（不含文字）';
assert.equal(snapshotGroup(buildGroupPayload(d)).media_only_enabled, select.value);
assert.deepEqual(buildGroupPayload(d, group), {group_id:'g', media_only_enabled:select.value});
assert.deepEqual(buildGroupPayload(d).push_targets, ['bot:GroupMessage:1', 'broken target']);
assert.deepEqual(buildGroupPayload(d).watch_users, ['nasa', 'broken author']);
d.invalid_push_targets = [];
d.invalid_watch_users = [];
assert.deepEqual(buildGroupPayload(d).push_targets, ['bot:GroupMessage:1']);
assert.deepEqual(buildGroupPayload(d).watch_users, ['nasa']);
""",
        dom=True,
    )


def test_group_filter_availability_and_positive_switches():
    run_node(
        r"""
const group = {group_id:'g', group_type:'blogger', filter_sensitive_available:false,
  omit_status_url:true, hide_original_when_translated:false};
const d = editGroup(group);
assert.match(els.sheetBody.textContent, /仅 Nitter 模式下.*不生效/);
assert.match(groupCard(group).textContent, /仅 Nitter.*不生效/);
for (const [label, key, initial] of [['附带推文链接', 'omit_status_url', false],
    ['有译文时显示原文', 'hide_original_when_translated', true], ['过滤敏感推文', 'filter_sensitive_enabled', false]]) {
  assert.equal(toggleInput(label).checked, initial);
  for (const checked of [!initial, initial]) {
    const toggle = toggleInput(label);
    toggle.checked = checked;
    toggle.fire('change');
    const expected = key === 'filter_sensitive_enabled' ? checked : !checked;
    assert.equal(d[key], expected);
    assert.equal(snapshotGroup(buildGroupPayload(d))[key], expected);
    assert.deepEqual(buildGroupPayload(d, group), checked === initial ? {group_id:'g'} : {group_id:'g', [key]:expected});
    openGroupSheet('g');
    assert.equal(toggleInput(label).checked, checked);
  }
}
const available = {...group, filter_sensitive_available:true, filter_sensitive_enabled:true};
const draft = editGroup(available);
assert.match(els.sheetBody.textContent, /只过滤 FxTwitter/);
assert.match(groupCard(available).textContent, /敏感推文过滤:\s+已开启/);
draft.name = 'renamed';
assert.equal(snapshotGroup(buildGroupPayload(draft)).filter_sensitive_enabled, true);
const listGroup = {...group, group_type: 'list'};
editGroup(listGroup);
assert.equal(toggleInput('过滤敏感推文'), undefined);
assert.doesNotMatch(els.sheetBody.textContent, /过滤敏感推文/);
assert.doesNotMatch(groupCard(listGroup).textContent, /敏感推文过滤/);
""",
        dom=True,
    )


def test_group_target_preserves_session_end_and_copies_full_umo():
    run_node(
        r"""
const copied = [];
copyPlainText = async text => copied.push(text);
pushNotice = () => {};
(async () => {
  const targets = ['bot:GroupMessage:123', 'bot:GroupMessage:!room:server.example'];
  const list = renderTargetChips({}, {push_targets:targets});
  for (const chip of list.children) {
    const button = chip.querySelector('.target-umo-copy');
    const suffix = button.querySelector('.target-umo-suffix');
    assert.equal(suffix.dir, 'rtl');
    assert.equal(suffix.querySelector('bdi').dir, 'ltr');
    assert.equal(button.children[0].textContent + suffix.textContent, chip.title);
    await button.fire('click');
  }
  assert.deepEqual(copied, targets);
})()
""",
        dom=True,
    )


def test_target_picker_adds_to_current_draft_across_searches_without_manual_input():
    run_node(
        r"""
const old = 'bot:GroupMessage:123', group = 'other:GroupMessage:123', dm = 'bot:FriendMessage:a:b';
const source = {group_id:'g', name:'A', push_targets:[old], invalid_push_targets:['legacy']};
const pick = () => els.sheetBody.querySelector('.choose-sessions').fire('click');
let dialog;
openConfirm = options => { dialog = options; };
els.confirmActionBtn = new Node('button');
(async () => {
  const draft = editGroup(source);
  assert.equal(document.getElementById('newTargetInput'), null);
  apiGet = async path => {
    assert.equal(path, 'web/targets/sessions');
    return {sessions:[
      {umo:old, alias:'', name:'旧群'},
      {umo:group, alias:'Work', name:'航天群'},
      {umo:dm, alias:'', name:''},
    ]};
  };
  await pick();
  const search = dialog.desc.querySelector('input[type="search"]');
  const boxes = () => dialog.desc.querySelectorAll('input[type="checkbox"]');
  assert.ok(boxes()[0].disabled && boxes()[0].checked);
  const filter = value => { search.value = value; search.fire('input'); };
  for (const q of ['work', 'a:b']) {
    filter(q);
    assert.equal(boxes().length, 1);
    boxes()[0].checked = true;
    boxes()[0].fire('change');
  }
  filter('航天');
  assert.ok(boxes()[0].checked);
  assert.equal(isGroupDirty('g'), false);
  dialog.action();
  assert.deepEqual(draft.push_targets, [old, group, dm]);
  assert.equal(document.getElementById('newTargetInput'), null);
  assert.deepEqual(buildGroupPayload(draft, source), {
    group_id:'g', push_targets:[old, group, dm, 'legacy'],
  });
  assert.deepEqual(source.push_targets, [old]);
  let probe;
  apiPost = async (path, body) => { probe = {path, body}; return {}; };
  await probeTargets('g');
  assert.equal(probe.path, 'web/targets/probe');
  assert.deepEqual(probe.body.target_umos, [...draft.push_targets, 'legacy']);
  dialog = null;
  apiGet = async () => ({sessions:[]});
  await pick();
  assert.match(notices.at(-1).message, /暂无已知群聊或私聊/);
  apiGet = async () => { throw new Error('private error'); };
  await pick();
  assert.match(notices.at(-1).message, /无法读取已知会话/);
  let finish;
  apiGet = () => new Promise(resolve => { finish = resolve; });
  const pending = pick();
  editGroup({group_id:'other', name:'B', group_type:'list'});
  finish({sessions:[{umo:group, alias:'', name:'航天群'}]});
  await pending;
  assert.equal(dialog, null);
  assert.equal(isGroupDirty('other'), false);
})()
""",
        dom=True,
    )


def test_link_preview_groups_uses_searchable_group_only_picker_without_textarea():
    schema = asyncio.run(
        NitterWebAPI(
            SimpleNamespace(config={"basic": {"link_preview_groups": ["12345"]}})
        ).build_config_schema()
    )
    run_node(
        "const schema = "
        + json.dumps(schema)
        + r""";
const groupA = 'bot:GroupMessage:100', groupB = 'other:GroupMessage:200', dm = 'bot:FriendMessage:999';
let dialog;
openConfirm = options => { dialog = options; };
els.confirmActionBtn = new Node('button');
(async () => {
  state.view = 'config';
  apiGet = async path => {
    if (path === 'web/config/schema') return schema;
    if (path === 'web/config/providers') return {providers:[]};
    assert.equal(path, 'web/targets/sessions');
    return {sessions:[
      {umo:groupA, alias:'研发', name:'开发群'},
      {umo:groupB, alias:'', name:'测试群'},
      {umo:dm, alias:'私聊', name:'小明'},
    ]};
  };
  await reloadConfigState();
  const row = () => els.configView.querySelector('[data-config-key="link_preview_groups"]');
  assert.equal(row().querySelector('textarea'), null);
  assert.match(row().textContent, /群聊 12345/);
  await row().querySelector('.choose-sessions').fire('click');
  const search = dialog.desc.querySelector('input[type="search"]');
  const boxes = () => dialog.desc.querySelectorAll('input[type="checkbox"]');
  assert.deepEqual(boxes().map(b => b.value), [groupA, groupB]);
  search.value = '研发';
  search.fire('input');
  assert.equal(boxes().length, 1);
  boxes()[0].checked = true;
  boxes()[0].fire('change');
  dialog.action();
  assert.deepEqual(state.configDraft.link_preview_groups, ['12345', groupA]);
  assert.equal(configDraftDirty(), true);
  row().querySelectorAll('.chip-remove')[0].fire('click');
  assert.deepEqual(state.configDraft.link_preview_groups, [groupA]);
  dialog = null;
  let finish;
  apiGet = () => new Promise(resolve => { finish = resolve; });
  const pending = row().querySelector('.choose-sessions').fire('click');
  state.view = 'groups';
  finish({sessions:[{umo:groupB, alias:'', name:'测试群'}]});
  await pending;
  assert.equal(dialog, null);
})()
""",
        dom=True,
    )


def test_group_editor_locked_only_while_saving():
    run_node(
        r"""
let finish;
apiPost = () => new Promise((resolve, reject) => { finish = {resolve, reject}; });
apiGet = async () => ({});
(async () => {
  for (const fail of [false, true]) {
    editGroup({group_id:'g', name:'old'});
    updateDraft('g', 'name', 'new');
    const editor = els.sheetBody.querySelector('.group-editor');
    const saved = saveGroup('g');
    assert.equal(editor.inert, true);
    if (fail) finish.reject(new Error('save failed'));
    else finish.resolve({group:{group_id:'g', name:'new'}});
    await saved;
    assert.equal(editor.inert, false);
    assert.equal(isGroupDirty('g'), fail);
    if (fail) assert.equal(notices.at(-1).message, 'save failed');
  }
})()
""",
        dom=True,
    )


def test_invalid_subscriptions_and_changed_fields_only():
    run_node(
        r"""
for (const [group_type, field] of [['list','watch_lists'], ['blogger','watch_users']]) {
  const invalid = 'invalid_' + field;
  const group = {group_id:'g', group_type, name:'old', enabled:true, daily_check_times:['stale'],
    [invalid]:['bad source'], invalid_push_targets:['bad target'], attention_items:[{key:invalid}]};
  const d = editGroup(group);
  assert.notEqual(d[invalid], group[invalid]);
  assert.deepEqual(d[invalid], ['bad source']);
  assert.equal(groupHealthInfo(d).count, 2);
  const card = groupCard(group);
  assert.match(card.textContent, /bad source/);
  assert.match(card.textContent, /bad target/);
  assert.doesNotMatch(card.textContent, /暂无订阅源/);
  assert.ok(card.querySelector('.health-dot').matches('.warn'));
  updateDraft('g', 'enabled', false);
  assert.deepEqual(buildGroupPayload(d, group), {group_id:'g', enabled:false});
  updateDraft('g', 'enabled', true);
  updateDraft('g', 'name', 'new');
  assert.deepEqual(buildGroupPayload(d, group), {group_id:'g', name:'new'});
  updateDraft('g', 'name', 'old');
  assert.deepEqual(buildGroupPayload(d, group), {group_id:'g'});
  assert.equal(isGroupDirty('g'), false);
}
const group = state.groups[0];
const d = state.groupDrafts.g;
updateDraft('g', 'watch_users', ['new']);
updateDraft('g', 'push_targets', ['bot:GroupMessage:1']);
assert.deepEqual(buildGroupPayload(d, group), {group_id:'g',
  watch_users:['new','bad source'], push_targets:['bot:GroupMessage:1','bad target']});
const removed = snapshotGroup(group);
removed.invalid_watch_users = [];
removed.invalid_push_targets = [];
assert.deepEqual(buildGroupPayload(removed, group), {group_id:'g', watch_users:[], push_targets:[]});
""",
        dom=True,
    )


def test_daily_times_reject_invalid_edits_and_allow_explicit_clear():
    run_node(
        r"""
const posts = [];
apiPost = async (path, payload) => {
  posts.push(payload);
  return {group:{...state.groups[0], ...payload}};
};
apiGet = async () => ({});
(async () => {
  editGroup({group_id:'g', daily_check_times:['08:00']});
  const input = els.sheetBody.querySelector('[aria-describedby="dailyTimesHint"]');
  const save = els.sheetFooter.querySelector('[data-sheet-save]');
  for (const raw of ['bad 25:00', '08:00，20:60', ',，']) {
    input.value = raw;
    input.fire('input');
    assert.match(document.getElementById('dailyTimesHint').textContent, /HH:MM/);
    assert.equal(save.disabled, false);
    await save.fire('click');
    assert.equal(notices.at(-1).level, 'error');
    assert.match(notices.at(-1).message, /每日检查时间.*HH:MM/);
    assert.deepEqual(posts, []);
    assert.deepEqual(state.groups[0].daily_check_times, ['08:00']);
  }
  for (const raw of ['9：05, 23:59', '']) {
    input.value = raw;
    input.fire('input');
    await save.fire('click');
  }
  assert.deepEqual(posts, [{group_id:'g', daily_check_times:['09:05','23:59']}, {group_id:'g', daily_check_times:[]}]);
})()
""",
        dom=True,
    )


def test_partial_blacklist_save_commits_each_target_before_retry():
    run_node(
        r"""
const a = 'bot:GroupMessage:1', b = 'bot:GroupMessage:2';
const group = {group_id:'g', name:'old', push_targets:[a,b], invalid_watch_lists:['bad'], daily_check_times:['stale']};
const calls = [];
let fail = true;
apiGet = async () => ({});
apiPost = async (path, body) => {
  calls.push([path, body]);
  if (path === 'web/groups/update') return {group:{...group, name:'new'}};
  if (body.target_umo === a) return {blocked_users:['NASA']};
  if (fail) throw new Error('offline');
  return {blocked_users:[]};
};
(async () => {
  state.targetBlacklists = [{target_umo:b, blocked_users:['old']}];
  editGroup(group);
  updateDraft('g', 'name', 'new');
  ensurePendingBlacklist('g', a).adds.push('nasa');
  ensurePendingBlacklist('g', b).removes.push('old');
  const save = els.sheetFooter.querySelector('[data-sheet-save]');
  await save.fire('click');
  const update = 'web/target-blacklists/update';
  assert.deepEqual(calls, [['web/groups/update', {group_id:'g', name:'new'}],
    [update, {target_umo:a, blocked_users:['nasa']}], [update, {target_umo:b, blocked_users:[]}]]);
  assert.deepEqual(Object.keys(state.pendingBlacklists.g), [b]);
  assert.deepEqual(state.targetBlacklists.find(row => row.target_umo === a).blocked_users, ['NASA']);
  assert.equal(state.groups[0].name, 'new');
  assert.deepEqual(state.groupDrafts.g, snapshotGroup(state.groups[0]));
  assert.equal(isGroupDirty('g'), true);
  assert.equal(save.disabled, false);
  assert.equal(save.textContent, '保存黑名单');
  assert.match(els.groupsGrid.textContent, /黑名单未保存/);
  assert.match(notices.at(-1).message, /分组已保存.*已保存 1 个目标.*GroupMessage:2.*失败.*offline/);
  fail = false;
  await save.fire('click');
  assert.deepEqual(calls.slice(3), [[update, {target_umo:b, blocked_users:[]}]]);
  assert.equal(state.pendingBlacklists.g, undefined);
  assert.equal(state.targetBlacklists.length, 1);
  assert.equal(isGroupDirty('g'), false);
  assert.equal(save.disabled, true);
  assert.equal(notices.at(-1).message, '黑名单已保存');
})()
""",
        dom=True,
    )


# 历史记录与主题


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


# 日志轮询


def test_log_channels_ignore_late_success_failure_and_cleanup():
    run_node(
        r"""
const state = { logs: [], logsLevel: "main", logsAfterSeq: 0, logsMax: 0, logsTimer: 0, logsSession: "" };
const pending = [];
const timers = new Map();
let timerId = 0;
function apiGet(path, params) {
  assert.equal(path, "web/logs");
  return new Promise((resolve, reject) => pending.push({ params, resolve, reject }));
}
function markData() {}
function showAlert() { throw new Error("stale failure was shown"); }
function setInterval(fn) { timers.set(++timerId, fn); return timerId; }
function clearInterval(id) { timers.delete(id); }
const response = (level, seq, session = "session") => ({ level, session_id: session, next_seq: seq + 1, max_entries: 2, entries: [{ seq, level: level === "debug" ? "debug" : "info", lines: [level] }] });
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  const main = reloadLogs({ reset: true });
  const debug = setLogsLevel("debug");
  assert.equal(pending[1].params.level, "debug");
  assert.equal(await reloadLogs(), "skipped");
  assert.equal(pending.length, 2, 'incremental polling must wait for the reset');
  pending[0].resolve(response("main", 90));
  assert.equal(await main, "skipped");
  assert.equal(logsResetPending, true);
  assert.deepEqual(state.logs, []);
  pending[1].resolve(response("debug", 2));
  await debug;
  assert.equal(state.logs[0].seq, 2);
  assert.equal(logsResetPending, false);

  const old = reloadLogs();
  const newMain = setLogsLevel("main");
  pending[2].reject(new Error("old network error"));
  assert.equal(await old, "skipped");
  assert.equal(logsResetPending, true);
  pending[3].resolve(response("main", 1));
  await newMain;
  assert.equal(state.logs.length, 1);
  assert.equal(state.logs[0].level, "info");

  const incremental = reloadLogs();
  assert.equal(pending[4].params.after_seq, 1);
  assert.equal(await reloadLogs(), "skipped");
  assert.equal(pending.length, 5, 'one channel must have at most one incremental request');
  pending[4].resolve({ ...response("main", 2), entries: [response("main", 1).entries[0], response("main", 2).entries[0]] });
  await incremental;
  assert.deepEqual(state.logs.map(e => e.seq), [1, 2]);

  const restarted = reloadLogs();
  pending[5].resolve(response("main", 1, "new-session"));
  await tick();
  assert.equal(pending[6].params.after_seq, undefined);
  pending[6].resolve(response("main", 1, "new-session"));
  await restarted;
  assert.equal(state.logsSession, "new-session");
  assert.deepEqual(state.logs.map(e => e.seq), [1]);

  // Legacy server without session_id: lower next_seq triggers reset, and unsorted entries keep max seq
  const resetOnStaleSeq = reloadLogs();
  state.logsAfterSeq = 10;
  pending[7].resolve({ level: "main", next_seq: 5, max_entries: 5, entries: [] });
  await tick();
  assert.equal(pending[8].params.after_seq, undefined);
  pending[8].resolve({
    level: "main",
    next_seq: 16,
    max_entries: 5,
    entries: [response("main", 15, "").entries[0], response("main", 12, "").entries[0]],
  });
  await resetOnStaleSeq;
  assert.deepEqual(state.logs.map(e => e.seq), [12, 15]);
  assert.equal(state.logsAfterSeq, 15);

  startLogPolling();
  const timer = state.logsTimer;
  timers.get(timer)();
  const changing = setLogsLevel("debug");
  pending[9].reject(new Error("old poll error"));
  await tick();
  assert.equal(logPollFailures, 0);
  pending[10].resolve(response("debug", 8, "new-session"));
  await changing;
  stopLogPolling();
  assert.equal(state.logsTimer, 0);
  startLogPolling();
  assert.notEqual(state.logsTimer, timer);
  stopLogPolling();
})()
""",
        ("ui.js",),
    )


def test_toggle_refreshes_draft_and_blogger_save_reports_sync_warning():
    run_node(
        r"""
const calls = [];
apiGet = async () => ({});
apiPost = async (path, payload) => {
  calls.push([path, payload]);
  const group = { ...state.groups[0], ...payload };
  if ('enabled' in payload) {
    group.push_targets = ['bot:GroupMessage:999'];
    group.watch_users = ['bob'];
  }
  return payload.watch_users ? { group, sync_error: 'database busy' } : { group };
};
(async () => {
  editGroup({group_id:'g', group_type:'blogger', name:'old', enabled:true,
    push_targets:['bot:GroupMessage:1'], watch_users:['alice']});
  await toggleGroupEnabled('g', false, null);
  assert.deepEqual(state.groupDrafts.g.push_targets, ['bot:GroupMessage:999']);
  assert.deepEqual(state.groupDrafts.g.watch_users, ['bob']);
  updateDraft('g', 'name', 'new');
  await saveGroup('g');
  assert.deepEqual(calls, [
    ['web/groups/update', {group_id:'g', enabled:false}],
    ['web/groups/update', {group_id:'g', name:'new'}],
  ]);

  editGroup({group_id:'t', group_type:'blogger', name:'updates',
    watch_users:['alice'], invalid_watch_users:['bad user']});
  document.getElementById('newEntityInput').value = 'carol';
  els.sheetBody.querySelector('.input-action-row').querySelector('button').fire('click');
  const users = ['alice','carol'];
  assert.deepEqual(state.groupDrafts.t.watch_users, users);
  await saveGroup('t');
  assert.deepEqual(calls.slice(2), [['web/groups/update', {group_id:'t', watch_users:[...users, 'bad user']}]])
  assert.equal(notices.at(-1).level, 'warn');
  assert.match(notices.at(-1).message, /数据库同步失败.*database busy/);
  assert.equal(isGroupDirty('t'), false);

  let confirmation;
  openConfirm = options => { confirmation = options; };
  refreshViewData = async () => true;
  apiPost = async () => ({runtime_error:'cleanup failed'});
  els.detailSheet.classList.remove = () => {};
  confirmDeleteGroup('t');
  await confirmation.action();
  assert.equal(notices.at(-1).level, 'warn', notices.at(-1).message);
  assert.match(notices.at(-1).message, /cleanup failed/);
})()
""",
        dom=True,
    )
