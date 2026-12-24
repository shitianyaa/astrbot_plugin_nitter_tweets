"""抓取模式与宿主提供的 FxTwitter 客户端。"""

from types import SimpleNamespace

import pytest

import media_support
from command_handlers.maintenance import MaintenanceCommandMixin
from command_handlers.manual import ManualCommandMixin
from media_support import FxTwitterClient, NitterClient, routing
from scheduler.runner_fetch import SchedulerFetchMixin


@pytest.mark.parametrize(
    "raw, mode, fx, nitter",
    [
        (None, "mix", True, True),
        ("", "mix", True, True),
        ("  ", "mix", True, True),
        ("  MiX ", "mix", True, True),
        ("  FX ", "fx", True, False),
        (" NiTTeR ", "nitter", False, True),
    ],
)
def test_backend_modes(raw, mode, fx, nitter):
    config = {"basic": {"fetch_backend": raw}, "fetch_backend": "fx"}
    assert routing.resolve_fetch_backend(config) == mode
    assert routing.backend_uses_fx(raw) is fx
    assert routing.backend_uses_nitter(raw) is nitter
    assert routing.backend_supports_sensitive_filter(raw) is fx
    for host in (
        ManualCommandMixin(),
        MaintenanceCommandMixin(),
        SchedulerFetchMixin(),
    ):
        host.config = config
        assert host.fetch_backend == mode


def test_routing_exports():
    for name in (
        "resolve_fetch_backend",
        "backend_uses_fx",
        "backend_uses_nitter",
        "backend_supports_sensitive_filter",
        "resolve_fxtwitter_client",
    ):
        assert getattr(media_support, name) is getattr(routing, name)


def test_existing_clients_take_precedence_without_caching():
    direct, owner, nested = FxTwitterClient(), FxTwitterClient(), FxTwitterClient()
    host = SimpleNamespace(
        fxtwitter=direct,
        owner=SimpleNamespace(fxtwitter=owner),
        nitter=SimpleNamespace(fxtwitter=nested),
    )
    assert routing.resolve_fxtwitter_client(host, create_if_missing=False) is direct
    host.fxtwitter = None
    assert routing.resolve_fxtwitter_client(host, create_if_missing=False) is owner
    assert (
        routing.resolve_fxtwitter_client(host, source="manual", cache_on_host=True)
        is nested
    )
    assert host.fxtwitter is None
    host.owner = None
    assert routing.resolve_fxtwitter_client(host) is nested


def test_lazy_creation_needs_an_explicit_backend_or_real_client():
    host = SimpleNamespace(config={}, nitter=SimpleNamespace())
    assert routing.resolve_fetch_backend(host.config) == "mix"
    assert routing.resolve_fxtwitter_client(host) is None
    host.config["fetch_backend"] = "nitter"
    assert routing.resolve_fxtwitter_client(host) is None
    host.config["fetch_backend"] = "  MIX "
    assert routing.resolve_fxtwitter_client(host, create_if_missing=False) is None
    assert isinstance(routing.resolve_fxtwitter_client(host), FxTwitterClient)
    assert not hasattr(host, "fxtwitter")


@pytest.mark.parametrize(
    "backend, expected_timeout", [(None, 23), ("mix", 23), ("fx", 15)]
)
def test_client_timeout_proxy_and_cache(backend, expected_timeout):
    config = {
        "basic": {
            "fetch_backend": backend,
            "http_proxy_scope": "api",
            "http_proxy_url": "http://proxy.example:8080",
        }
    }
    nitter = NitterClient({"request_timeout": 23})
    nitter.fxtwitter = None
    runner = SchedulerFetchMixin()
    runner.config, runner.nitter = config, nitter
    scheduled = runner._get_fxtwitter_client()
    assert scheduled.timeout == expected_timeout
    assert scheduled.proxy_url == config["basic"]["http_proxy_url"]
    assert runner._get_fxtwitter_client() is not scheduled

    manual = ManualCommandMixin()
    manual.config, manual.nitter = config, nitter
    client = manual._get_fxtwitter_client()
    assert client.timeout == 15
    assert client.proxy_url == scheduled.proxy_url
    assert client is manual.fxtwitter is manual.fxtwitter_client


def test_trends_still_gets_a_client_without_timeline_fx():
    host = ManualCommandMixin()
    host.config = {"fetch_backend": "nitter"}
    assert host._get_fxtwitter_client() is None
    assert isinstance(host.fxtwitter_client, FxTwitterClient)
    assert host.fxtwitter is host.fxtwitter_client
