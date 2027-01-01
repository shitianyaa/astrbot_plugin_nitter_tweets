"""Shared factories for configuration, commands and delivery tests."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

import pytest

if TYPE_CHECKING:
    from delivery import TweetSender
    from scheduler import NitterTweetScheduler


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


def make_scheduler(config: dict | None = None, **overrides) -> NitterTweetScheduler:
    """完整初始化调度器，保留传入配置对象的身份，默认不访问本机数据库。"""
    from scheduler import NitterTweetScheduler
    from tests import scheduler_test_helpers as fakes

    storage = overrides.pop("storage", None)
    if storage is None:
        storage = SimpleNamespace(
            migrate_and_sync=AsyncMock(),
            recover_schedule_deliveries=AsyncMock(return_value={}),
            get_push_pauses=AsyncMock(return_value=(False, set())),
            get_pending_baselines=AsyncMock(return_value=set()),
            get_schedule_sources=AsyncMock(return_value={}),
            reset_push_baselines=AsyncMock(),
            close=Mock(),
        )
    with patch("scheduler.runner.StorageAdapter", return_value=storage):
        scheduler = NitterTweetScheduler(
            owner=overrides.pop("owner", fakes._Owner()),
            context=overrides.pop("context", SimpleNamespace(send_message=AsyncMock())),
            config=FakeConfig() if config is None else config,
            nitter=overrides.pop("nitter", fakes._Nitter()),
            media=overrides.pop("media", fakes._Media()),
            sender=overrides.pop("sender", fakes._Sender()),
            translator=overrides.pop("translator", fakes._Translator()),
            plugin_reenabled=overrides.pop("plugin_reenabled", False),
            config_upgrade_pending=overrides.pop("config_upgrade_pending", False),
        )
    for name, value in overrides.items():
        setattr(scheduler, name, value)
    return scheduler


@pytest.fixture(name="make_scheduler")
def _make_scheduler_fixture():
    return make_scheduler


@pytest.fixture
def no_scheduler_intervals(monkeypatch):
    """仅跳过调度固定间隔，保留重试、限流和取消等待。"""
    monkeypatch.setattr("scheduler.config.SEND_TARGET_INTERVAL", 0.0)
    monkeypatch.setattr("scheduler.config.SEND_USER_INTERVAL", 0.0)


@pytest.fixture
def command_event():
    return SimpleNamespace(stop_event=Mock(), plain_result=str, send=AsyncMock())


@pytest.fixture
def make_subscription_plugin():
    from main import NitterTweetsPlugin

    def build(config):
        plugin = object.__new__(NitterTweetsPlugin)
        plugin.config = config
        plugin.scheduler = make_scheduler(
            config=config,
            context=None,
            _ensure_storage_ready=AsyncMock(return_value=True),
        )
        return plugin

    return build
