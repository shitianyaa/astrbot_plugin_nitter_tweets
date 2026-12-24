"""Type resolution on stored groups before any migration can change their data."""

from copy import deepcopy

import pytest

import config.groups as groups
from config import resolve_tweet_group_type
from scheduler.config import SchedulerConfigReader


def _scheduler_type(group: dict) -> str:
    return SchedulerConfigReader.parse_group_type(
        group.get("group_type"),
        group.get("watch_users"),
        group.get("watch_queries"),
        group.get("watch_lists"),
        group.get("__template_key"),
    )


@pytest.mark.parametrize(
    ("raw_type", "explicit"),
    [
        ("blogger", "blogger"),
        ("user", "blogger"),
        (" USERS ", "blogger"),
        ("tag", "tag"),
        (" Search ", "tag"),
        ("query", "tag"),
        ("keyword", "tag"),
        ("list", "list"),
        (" LISTS ", "list"),
        (None, None),
        (" ", None),
        ("unknown", None),
    ],
)
@pytest.mark.parametrize(
    ("subscriptions", "single_type"),
    [
        ({}, None),
        ({"watch_users": ["alice"]}, "blogger"),
        ({"watch_queries": ["#space"]}, "tag"),
        ({"watch_lists": ["123"]}, "list"),
        ({"watch_users": ["alice"], "watch_queries": ["#space"]}, None),
        ({"watch_users": ["alice"], "watch_lists": ["123"]}, None),
        ({"watch_queries": ["#space"], "watch_lists": ["123"]}, None),
        (
            {
                "watch_users": ["alice"],
                "watch_queries": ["#space"],
                "watch_lists": ["123"],
            },
            None,
        ),
    ],
)
def test_group_type_before_migration(raw_type, explicit, subscriptions, single_type):
    for template, fallback in (
        ("blogger", "blogger"),
        (" TAG ", "tag"),
        ("list", "list"),
        ("group", "blogger"),
        ("unknown", "blogger"),
        (None, "blogger"),
    ):
        group = {"group_type": raw_type, "__template_key": template, **subscriptions}
        before = deepcopy(group)
        expected = single_type or explicit or fallback
        mixed = len(subscriptions) > 1
        assert groups._resolve_tweet_group_type(group) == (expected, mixed)
        assert resolve_tweet_group_type(group) == expected
        assert groups.resolve_tweet_group_template_key(group) == expected
        assert _scheduler_type(group) == expected
        assert group == before

        groups._ensure_tweet_group_template_key(group)
        assert group["group_type"] == group["__template_key"] == expected
        for key in subscriptions:
            assert group[key] == before[key]


@pytest.mark.parametrize("empty", [None, "", "  ", [], ["  "], [None, "", " \t"]])
@pytest.mark.parametrize(
    ("explicit", "field", "value", "expected", "account"),
    [
        ("tag", "watch_users", "alice", "blogger", "alice"),
        (
            "list",
            "watch_queries",
            [{"query": "Space", "type": "tag"}],
            "tag",
            "q:#space",
        ),
        ("blogger", "watch_lists", [None, " ", "123"], "list", "list:123"),
    ],
)
def test_group_type_ignores_empty_entries(
    empty, explicit, field, value, expected, account
):
    group = {
        "group_type": explicit,
        "__template_key": "blogger",
        "watch_users": empty,
        "watch_queries": empty,
        "watch_lists": empty,
    }
    assert groups._resolve_tweet_group_type(group) == (explicit, False)
    assert _scheduler_type(group) == explicit
    group[field] = value
    assert groups._resolve_tweet_group_type(group) == (expected, False)
    assert _scheduler_type(group) == expected
    # Pass the raw group directly so the reader constructor cannot repair it.
    parsed = SchedulerConfigReader({}, None).parse_schedule_group(group, 1)
    assert parsed.group_type == expected
    assert parsed.account_keys == [account]
    assert group["group_type"] == explicit
