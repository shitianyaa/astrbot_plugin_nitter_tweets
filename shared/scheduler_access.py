"""调度器协作入口。仅在旧宿主缺少公开成员时兼容原有名称。"""

from __future__ import annotations

import asyncio


def check_lock(scheduler) -> asyncio.Lock:
    try:
        return scheduler.check_lock
    except AttributeError:
        return scheduler._check_lock


def target_blacklist_lock(scheduler) -> asyncio.Lock:
    try:
        return scheduler.target_blacklist_lock
    except AttributeError:
        return scheduler._target_blacklist_lock


async def ensure_storage_ready(scheduler) -> bool:
    try:
        ensure = scheduler.ensure_storage_ready
    except AttributeError:
        ensure = scheduler._ensure_storage_ready
    return await ensure()
