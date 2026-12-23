"""Opt-in helpers for configuration write tests."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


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
