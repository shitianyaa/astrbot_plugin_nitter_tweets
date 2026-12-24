"""Dashboard cross-file sandbox, load-order, and attention navigation contracts."""

import ast
import asyncio
import json
import re
from types import SimpleNamespace

from plugin_api.api import NitterWebAPI
from tests.dashboard_node import DASHBOARD_JS_FILES, ROOT, DashboardScripts, run_node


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
    if (g.key === 'basic') assert.deepEqual(headings(), ['抓取与搜索','链接预览','网络与代理']);
    if (g.key === 'push') assert.deepEqual(headings(), ['订阅管理','消息内容与合并','发送节奏']);
  }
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
  assert.deepEqual(headings(), ['网络与代理']);
  assert.ok(keys().includes('request_timeout'));
  assert.match(root.querySelector('[data-config-group="basic"]').textContent, /1 改/);
  search('发送节奏');
  assert.equal(state.configActive, 'push');
  assert.deepEqual(headings(), ['发送节奏']);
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
  search('send_target_interval');
  assert.equal(state.configActive, 'push');
  assert.deepEqual(keys(), ['send_target_interval']);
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
