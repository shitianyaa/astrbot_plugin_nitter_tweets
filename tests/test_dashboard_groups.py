"""Group editor behavior in the complete Dashboard."""

from tests.dashboard_node import run_node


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
for (const group_type of ['tag', 'list']) {
  const other = {...group, group_type};
  editGroup(other);
  assert.equal(toggleInput('过滤敏感推文'), undefined);
  assert.doesNotMatch(els.sheetBody.textContent, /过滤敏感推文/);
  assert.doesNotMatch(groupCard(other).textContent, /敏感推文过滤/);
}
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
for (const [group_type, field] of [['tag','watch_queries'], ['list','watch_lists'], ['blogger','watch_users']]) {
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
const group = {group_id:'g', name:'old', push_targets:[a,b], invalid_watch_queries:['bad'], daily_check_times:['stale']};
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
