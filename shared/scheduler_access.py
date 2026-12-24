"""调度器协作入口。仅在旧宿主缺少公开成员时兼容原有名称。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


def check_lock(scheduler) -> asyncio.Lock:
    try:
        return scheduler.check_lock
    except AttributeError:
        return scheduler._check_lock


@asynccontextmanager
async def try_acquire_check_lock(scheduler) -> AsyncIterator[bool]:
    """只接受立即获锁，避免排在已有检查或等待交接的任务之后。"""
    try:
        lock = check_lock(scheduler)
    except AttributeError:
        yield True
        return
    try:
        async with asyncio.timeout(0):
            await lock.acquire()
    except TimeoutError:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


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
