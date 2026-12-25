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

def test_upgrade_resets_old_caps_once_without_changing_permissions_or_other_options(database):
    """Previous finite values (including custom zero) reset by explicit upgrade decision."""
    import json
    from core.groups.policy import read_options
    from core.groups.schema import init_groups

    legacy = dict(topics=["3"], initiative=False, providers=["main"], mute_until=123,
                  journal_details=False, diagnostic_days=2, archive_days=24,
                  sends_per_minute=1, limits={"main": 0, "media": 3, "usd": 0.02})
    database.execute("DELETE FROM group_policy_migrations WHERE name='optional_caps_v1'")
    database.execute("INSERT INTO group_access(chat_id,mode,options,version) VALUES(?,?,?,?)",
                     ("-13", "shadow", json.dumps(legacy), 7))
    database.commit()
    with database:
        init_groups(database)
    row = database.execute("SELECT * FROM group_access WHERE chat_id='-13'").fetchone()
    options = read_options(row)
    assert row["version"] == 7 and options.mode == "shadow" and not options.initiative
    assert options.providers == ["main"] and options.topics == ["3"] and options.mute_until == 123
    assert options.diagnostic_days == 2 and options.archive_days == 24
    assert options.sends_per_minute is None and set(options.limits.model_dump().values()) == {None}
    options.limits.main = 0
    options.sends_per_minute = 2
    configure_group("-13", options)
    with database:
        init_groups(database)
    again = read_options(database.execute("SELECT * FROM group_access WHERE chat_id='-13'").fetchone())
    assert again.limits.main == 0 and again.sends_per_minute == 2


@pytest.mark.parametrize("bad", [
    {"limits": {"main": -1}}, {"limits": {"main": None}}, {"sends_per_minute": None},
    {"sends_per_minute": "1"}, {"topics": ["-1"]}, {"limits": {"unknown": 1}},
])
def test_migration_malformed_legacy_permissions_stay_off(database, runtime, bad):
    import json
    from core.groups.schema import init_groups

    raw = json.dumps(dict({"topics": ["3"], "providers": ["main"]}, **bad))
    database.execute("DELETE FROM group_policy_migrations WHERE name='optional_caps_v1'")
    database.execute("INSERT INTO group_access(chat_id,mode,options) VALUES('-13','active',?)", (raw,))
    database.commit()
    with database:
        init_groups(database)
    runtime.set_group_defaults({"mode": "active", "external": True})
    assert policy_for(ConversationKey("-13", "3")) is None
    assert tuple(database.execute("SELECT mode,options FROM group_access WHERE chat_id='-13'").fetchone()) == (
        "off", raw)
