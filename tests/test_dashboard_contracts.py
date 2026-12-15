"""Dashboard cross-file sandbox, load-order, and attention navigation contracts."""

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DASHBOARD_JS_FILES = (
    "core.js",
    "ui.js",
    "data.js",
    "groups.js",
    "views.js",
    "config.js",
    "boot.js",
)


def _dashboard_js_source() -> str:
    return "\n".join(
        (ROOT / "pages" / "dashboard" / name).read_text(encoding="utf-8")
        for name in DASHBOARD_JS_FILES
    )


def test_dashboard_script_tags_match_load_order():
    """index.html 的 <script src> 顺序必须与 DASHBOARD_JS_FILES 一致。"""
    index = (ROOT / "pages" / "dashboard" / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script src="\./([\w-]+\.js)"></script>', index)
    assert srcs == list(DASHBOARD_JS_FILES)


def test_dashboard_sandbox_does_not_access_local_storage():
    source = _dashboard_js_source()
    index = (ROOT / "pages/dashboard/index.html").read_text(encoding="utf-8")
    # AstrBot Pages uses an opaque origin; accessing localStorage breaks startup.
    for text in (source, index):
        assert not re.search(
            r"localStorage\s*[.\[]|window\s*\[\s*[\"']localStorage[\"']\s*\]", text
        )
    assert '<script src="/api/plugin/page/bridge-sdk.js"></script>' in index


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

    nav_block = re.search(
        r"const ATTENTION_NAV = \{(.*?)\n\};", _dashboard_js_source(), re.S
    ).group(1)
    nav_keys = set(re.findall(r"^\s*(\w+):\s*\{", nav_block, re.M))

    assert backend_keys, "没解析到后端 attention key，断言本身失效了"
    assert backend_keys <= nav_keys, f"缺少跳转目标：{sorted(backend_keys - nav_keys)}"

    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    schema_keys = {key for key, item in schema.items() if not item.get("invisible")}
    config_targets = re.findall(
        r'^\s*(\w+):\s*\{ view: "config", group: "(\w+)" \}', nav_block, re.M
    )
    assert config_targets, "没解析到 config 类跳转目标，断言本身失效了"
    for key, group in config_targets:
        assert group in schema_keys, f"{key} 指向不存在的配置分组 {group}"
