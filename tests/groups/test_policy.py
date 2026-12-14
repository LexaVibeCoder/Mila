"""Local allow lists and runtime defaults are independent gates."""
import pytest

from core.events import ConversationKey
from core.groups.policy import GroupOptions, configure_group, policy_for


def test_off_and_unlisted_fail_closed(database, runtime):
    key = ConversationKey("-10")
    assert policy_for(key) is None
    runtime.update({"groups.mode": "active", "groups.external": True})
    assert runtime.group_defaults()[0]["mode"] == "off"
    runtime.set_group_defaults({"mode": "active"})
    assert policy_for(key) is None
    configure_group(key.chat_id, GroupOptions())
    assert policy_for(key) is None
    assert not database.execute("SELECT 1 FROM chats").fetchone()
    assert not database.execute("SELECT 1 FROM group_profiles").fetchone()
    assert not database.execute("SELECT 1 FROM users").fetchone()


def test_runtime_change_does_not_restore_stale_grants(enabled, runtime):
    assert enabled.active and enabled.permits("main")
    assert policy_for(ConversationKey("-10", "4")) is None
    runtime.set_group_defaults({"mode": "shadow", "external": True})
    policy = policy_for(enabled.key)
    assert policy.mode == "shadow" and not policy.active
    assert policy.permits("liquid") and not policy.permits("night")
    assert not enabled.current()
    runtime.set_group_defaults({"mode": "off"})
    assert not policy.current()
    runtime.set_group_defaults({"mode": "active", "external": True})
    assert not enabled.current()
    assert policy_for(enabled.key).active
    runtime.set_group_defaults({"mode": "active"})
    assert not policy_for(enabled.key).permits("liquid")


def test_mute_and_group_version(enabled):
    options = GroupOptions(mode="active", providers=["main"], topics=["3"], mute_until=100)
    version = configure_group("-10", options, expected_version=1)
    assert version == 2 and not enabled.current()
    with pytest.raises(ValueError):
        configure_group("-10", GroupOptions(), expected_version=1)
    muted = policy_for(enabled.key, now=99)
    assert muted.muted and not muted.permits("main") and not muted.active
    assert not muted.current(now=100)
    assert policy_for(enabled.key, now=100).active


def test_unreadable_or_removed_configuration_closes_access(enabled, runtime, tmp_path):
    path = tmp_path / "test-config.json"
    path.write_text("{")
    assert not enabled.current()
    path.write_text("{}")
    assert policy_for(enabled.key) is None
    path.unlink()
    assert policy_for(enabled.key) is None


@pytest.mark.parametrize("data", [
    {"mode": "all"}, {"providers": ["other"]}, {"topics": ["-1"]}, {"topics": ["01"]},
    {"topics": [0]}, {"mute_until": float("nan")}, {"limits": {"main": -1}},
])
def test_bad_policy_is_rejected(data):
    with pytest.raises(ValueError):
        GroupOptions(**data)
