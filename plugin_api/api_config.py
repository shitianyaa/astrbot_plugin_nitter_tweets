"""插件配置面板:schema 驱动的配置查看与单键更新。

`NitterWebAPI` 的 mixin：只通过 `self` 协作，不 import 宿主类。
"""

from __future__ import annotations

import asyncio
import json
import math
from copy import deepcopy
from pathlib import Path
from typing import Any

try:
    from ..config.compat import config_get, normalize_fxtwitter_base_url
except ImportError:
    from config.compat import config_get, normalize_fxtwitter_base_url

try:
    from ..shared.observability import (
        safe_block_log,
        safe_log,
        sanitize_diagnostic,
    )
except ImportError:
    from shared.observability import safe_block_log, safe_log, sanitize_diagnostic

_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"
_WRITABLE_TYPES = frozenset({"bool", "int", "float", "list", "string", "text"})
_DEDICATED_KEYS = frozenset({"tweet_groups", "target_blocked_users"})
_NUMERIC_BOUNDS = {
    "default_limit": (1, None),
    "cooldown_seconds": (0, 3600),
    "request_timeout": (3, 60),
    "html_max_pages": (1, 10),
    "merge_tweet_threshold": (0, 20),
    "send_target_interval": (0, 60),
    "send_user_interval": (0, 60),
    "manual_send_interval": (0, 60),
    "max_video_duration_minutes": (1, 8),
    "max_media_per_tweet": (0, 12),
    "media_timeout": (5, 120),
    "media_max_size_mb": (1, 200),
    "translate_batch_size": (1, 100),
}


def _load_schema() -> dict[str, Any]:
    with _SCHEMA_PATH.open("r", encoding="utf-8") as file:
        return json.load(file)


def _visible_config_groups(schema: dict[str, Any]):
    for group_key, group_schema in schema.items():
        if (
            not isinstance(group_schema, dict)
            or group_schema.get("invisible")
            or group_schema.get("type") != "object"
        ):
            continue
        items = {
            key: item
            for key, item in group_schema.get("items", {}).items()
            if isinstance(item, dict) and not item.get("invisible")
        }
        yield group_key, group_schema, items


def _find_config_item(
    schema: dict[str, Any], key: str
) -> tuple[str, dict[str, Any]] | None:
    for group_key, _, items in _visible_config_groups(schema):
        if (item_schema := items.get(key)) is not None:
            return group_key, item_schema
    return None


def _is_writable_config_item(key: str, item_schema: dict[str, Any]) -> bool:
    return (
        not item_schema.get("invisible")
        and key not in _DEDICATED_KEYS
        and item_schema.get("type") in _WRITABLE_TYPES
    )


class WebAPIConfigMixin:
    """schema 驱动的插件配置读取与单键更新。"""

    async def build_config_schema(self) -> dict[str, Any]:
        schema = await asyncio.to_thread(_load_schema)
        config = self.config
        groups: list[dict[str, Any]] = []
        editable_count = 0
        for group_key, group_schema, visible_items in _visible_config_groups(schema):
            items: list[dict[str, Any]] = []
            for item_key, item_schema in visible_items.items():
                item_type = str(item_schema.get("type", "string"))
                editable = _is_writable_config_item(item_key, item_schema)
                if editable:
                    editable_count += 1
                items.append(
                    {
                        "key": item_key,
                        "type": item_type,
                        "description": str(item_schema.get("description", item_key)),
                        "hint": str(item_schema.get("hint", "")),
                        "default": item_schema.get("default"),
                        "options": [str(o) for o in item_schema.get("options", [])]
                        or None,
                        "value": config_get(
                            config, item_key, item_schema.get("default")
                        ),
                        "editable": editable,
                    }
                )
            groups.append(
                {
                    "key": group_key,
                    "name": str(group_schema.get("description", group_key)),
                    "items": items,
                }
            )
        return self._ok(groups=groups, total=editable_count)

    async def update_config_item(self, data: dict[str, Any]) -> dict[str, Any]:
        key = self._data_text(data, "key")
        result = await self.update_config_items({"changes": {key: data.get("value")}})
        if not result.get("success"):
            return result
        return self._ok(key=key, value=result["values"][key])

    async def update_config_items(self, data: dict[str, Any]) -> dict[str, Any]:
        changes = data.get("changes")
        if not isinstance(changes, dict) or not changes:
            return self._error("没有需要保存的配置修改")
        schema = await asyncio.to_thread(_load_schema)
        validated: list[tuple[str, str, Any]] = []
        for raw_key, raw_value in changes.items():
            key = str(raw_key).strip()
            found = _find_config_item(schema, key)
            if found is None:
                return self._error(f"未知配置项：{key}")
            group_key, item_schema = found
            if not _is_writable_config_item(key, item_schema):
                if key == "tweet_groups":
                    return self._error("该配置项在「分组订阅管理」维护，不支持此处修改")
                return self._error(f"该配置项不支持此处修改：{key}")
            try:
                value = _coerce_config_value(
                    item_schema["type"], raw_value, item_schema, key=key
                )
            except (TypeError, ValueError) as exc:
                return self._error(f"{key}：{str(exc) or '取值不合法'}")
            validated.append((group_key, key, value))

        config = self.config
        save_config = getattr(config, "save_config", None)
        if not callable(save_config):
            return self._error("当前配置对象不支持 save_config()，配置未改动")
        grouped_updates: dict[str, dict[str, Any]] = {}
        values: dict[str, Any] = {}
        for group_key, key, value in validated:
            if group_key not in grouped_updates:
                current_group = config.get(group_key)
                grouped_updates[group_key] = (
                    deepcopy(current_group) if isinstance(current_group, dict) else {}
                )
            grouped_updates[group_key][key] = value
            values[key] = value
        original_groups = {
            group_key: (group_key in config, config.get(group_key))
            for group_key in grouped_updates
        }
        for group_key, group in grouped_updates.items():
            config[group_key] = group
        try:
            save_config()
        except Exception:
            for group_key, (existed, original_group) in original_groups.items():
                if existed:
                    config[group_key] = original_group
                else:
                    config.pop(group_key, None)
            raise
        return self._ok(values=values, count=len(values))

    async def save_config_and_reload(self, data: dict[str, Any]) -> dict[str, Any]:
        result = await self.update_config_items(data)
        if not result.get("success"):
            return result
        try:
            await self._reload_current_plugin()
        except Exception as exc:
            safe_log(
                "warning",
                "config_reload_failed",
                status="saved",
                error=f"{type(exc).__name__}: {exc}",
            )
            return {
                **result,
                "saved": True,
                "reloaded": False,
                "warning": "配置已保存，但插件热重载失败，请查看 AstrBot 日志",
            }
        return {**result, "saved": True, "reloaded": True}

    async def _reload_current_plugin(self) -> None:
        plugin = getattr(self, "plugin", None)
        context = getattr(plugin, "context", None)
        manager = getattr(context, "_star_manager", None)
        reload_plugin = getattr(manager, "reload", None)
        get_all_stars = getattr(context, "get_all_stars", None)
        if plugin is None or not callable(reload_plugin) or not callable(get_all_stars):
            raise RuntimeError("AstrBot 插件管理器不可用")
        metadata = next(
            (
                star
                for star in get_all_stars()
                if getattr(star, "star_cls", None) is plugin
            ),
            None,
        )
        plugin_name = str(getattr(metadata, "name", "") or "").strip()
        if not plugin_name:
            raise RuntimeError("无法确认当前插件的重载目标")
        reload_result = await reload_plugin(plugin_name)
        if isinstance(reload_result, tuple):
            success = bool(reload_result[0])
            error = reload_result[1] if len(reload_result) > 1 else None
            if not success:
                raise RuntimeError(str(error or "AstrBot 返回重载失败"))

    async def list_providers(self) -> dict[str, Any]:
        """枚举 AstrBot 已装配的 LLM Provider,供配置面板下拉选择。"""
        providers: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            plugin = getattr(self, "plugin", None)
            context = getattr(plugin, "context", None)
            manager = getattr(context, "provider_manager", None)
            raw = None
            if callable(getattr(context, "get_all_providers", None)):
                raw = context.get_all_providers()
            elif manager is not None:
                raw = manager.get_all_providers()
            if isinstance(raw, dict):
                iterable = list(raw.values())
            elif isinstance(raw, (list, tuple)):
                iterable = list(raw)
            else:
                iterable = []
            for provider in iterable:
                entry = _provider_entry(provider)
                if entry and entry["id"] not in seen:
                    seen.add(entry["id"])
                    providers.append(entry)
        except Exception as exc:
            safe_block_log(
                "warning",
                "[NitterTweets] 枚举 Provider 列表失败: "
                f"{sanitize_diagnostic(exc) or type(exc).__name__}",
            )
        return self._ok(providers=providers)


def _provider_entry(provider: Any) -> dict[str, Any] | None:
    meta = provider.meta() if callable(getattr(provider, "meta", None)) else None
    pid = str(
        getattr(meta, "id", None)
        or getattr(provider, "id", None)
        or getattr(provider, "provider_id", None)
        or ""
    ).strip()
    if not pid:
        return None
    name = str(
        getattr(meta, "name", None)
        or getattr(meta, "model", None)
        or getattr(provider, "name", None)
        or pid
    ).strip()
    ptype = getattr(meta, "provider_type", "") or ""
    ptype = getattr(ptype, "value", ptype)
    ptype = str(ptype)
    label = f"{name} [{pid}]" if name != pid else pid
    return {"id": pid, "name": name, "type": ptype, "label": label}


def _coerce_config_value(
    item_type: str, raw: Any, item_schema: dict[str, Any], *, key: str = ""
) -> Any:
    if key == "fxtwitter_base_url":
        return normalize_fxtwitter_base_url(raw)
    if item_type == "bool":
        if isinstance(raw, bool):
            return raw
        raise ValueError("该配置项需要布尔值")
    if item_type in {"int", "float"}:
        if isinstance(raw, bool):
            raise ValueError("该配置项需要数字，不能使用布尔值")
        try:
            number = float(raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("该配置项需要数字")
        if not math.isfinite(number):
            raise ValueError("该配置项需要有限数字")
        if item_type == "int" and not number.is_integer():
            raise ValueError("该配置项需要整数")
        if key in _NUMERIC_BOUNDS:
            minimum, maximum = _NUMERIC_BOUNDS[key]
            if maximum is None and number < minimum:
                raise ValueError(f"取值不能小于 {minimum}")
            if maximum is not None and not minimum <= number <= maximum:
                raise ValueError(f"取值范围为 {minimum}–{maximum}")
        return int(number) if item_type == "int" else number
    if item_type == "list":
        if isinstance(raw, str):
            raw = raw.splitlines()
        if isinstance(raw, list) and all(isinstance(line, str) for line in raw):
            return [line.strip() for line in raw if line.strip()]
        raise ValueError("该配置项需要字符串列表")
    if isinstance(raw, (dict, list)):
        raise ValueError("该配置项需要文本")
    text = "" if raw is None else str(raw)
    options = item_schema.get("options")
    if options and text not in {str(o) for o in options}:
        raise ValueError(f"取值必须是 {list(options)} 之一")
    return text
