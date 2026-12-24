"""Shared factories for configuration, commands and delivery tests."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

if TYPE_CHECKING:
    from delivery import TweetSender


def make_sender(config: dict | None = None, **overrides) -> TweetSender:
    """先应用配置构造完整 sender，再替换测试指定的协作者或实例属性。"""
    from config import CONFIG_GROUP_BY_KEY, config_set
    from delivery import TweetSender

    settings = deepcopy(config or {})
    for key in CONFIG_GROUP_BY_KEY.keys() & overrides.keys():
        config_set(settings, key, overrides.pop(key))
    sender = TweetSender(settings)
    for name, value in overrides.items():
        if not hasattr(sender, name):
            raise AttributeError(f"Unknown TweetSender attribute: {name}")
        setattr(sender, name, value)
    return sender


@pytest.fixture(name="make_sender")
def _make_sender_fixture():
    return make_sender


class FakeConfig(dict):
    def __init__(self, *args, save_error: Exception | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.save_error = save_error
        self.save_calls = 0
        self.saved = 0

    def save_config(self) -> None:
        self.save_calls += 1
        if self.save_error is not None:
            raise self.save_error
        self.saved += 1


@pytest.fixture
def make_config():
    return FakeConfig


@pytest.fixture
def command_event():
    return SimpleNamespace(stop_event=Mock(), plain_result=str, send=AsyncMock())


@pytest.fixture
def make_subscription_plugin():
    from main import NitterTweetsPlugin
    from scheduler.config import SchedulerConfigReader

    def build(config):
        plugin = object.__new__(NitterTweetsPlugin)
        plugin.config = config
        plugin.scheduler = SimpleNamespace(
            config_reader=SchedulerConfigReader(config, context=None),
            _check_lock=asyncio.Lock(),
            _target_blacklist_lock=asyncio.Lock(),
            _ensure_storage_ready=AsyncMock(return_value=True),
            storage=SimpleNamespace(migrate_and_sync=AsyncMock()),
        )
        return plugin

    return build
