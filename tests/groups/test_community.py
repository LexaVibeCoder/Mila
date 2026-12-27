"""Differentiate observed activity from a repeated, evidenced assessment over multiple nights."""
import time

import pytest

from core.events import GroupEvent
from core.groups import community, episodes, focus, members, summaries
from core.groups.policy import configure_group, policy_for

NOW = 1776000000


def fragment(originals, database, policy, num, day, *, base=NOW):
    mid = num * 10
    at = base - day * community.DAY - num * 120
    author = "103" if num % 2 else "102"
    originals(mid, "alpha", at=at)
    originals(mid + 1, "beta", parent_id=str(mid), author=author, at=at+1)
    episode = episodes.plan(database, policy.key, night=True)[0]
    summary = summaries.Summary(items=[summaries.Finding(kind="topic", by="p1", evidence=["m1"], text="alpha")])
    with database:
        assert summaries.publish(database, policy, episode, summary)
    return episode, summary


def verdict(**changes):
    return community.Verdict(**{"group_class": "close_circle", "sufficient": True, "reason": "stable",
                                "evidence": ["e1", "e2", "e3"], "contradictions": [], "norms": [], **changes})


@pytest.fixture
def allowed(enabled):
    configure_group("-10", enabled.options.model_copy(update={"initiative": True}))
    return policy_for(enabled.key)


def assess(database, fragments, night, **options):
    group = community.window(database, "-10", fragments, now=NOW)
    with database:
        assert community.publish(database, group, verdict(**options), night, now=NOW)
        assert not community.publish(database, group, verdict(**options), night, now=NOW)
    return group


def test_one_evening_and_replay_are_not_promotion(allowed, originals, database):
    fragments = [fragment(originals, database, allowed, i, 0) for i in range(1, 4)]
    group = assess(database, fragments, "n1")
    assert group["data"]["metrics"]["active_days"] == 1
    assert group["data"]["metrics"]["read_person_days"] == 3
    assert database.execute("SELECT streak FROM group_assessment").fetchone()[0] == 0
    assert not community.window(database, "-10", fragments, now=NOW)
    assert community.effective(database, allowed, now=NOW) == ("ordinary", True)


def promote(originals, database, allowed):
    fragments = [fragment(originals, database, allowed, i, 6-i) for i in range(1, 4)]
    assess(database, fragments, "n1")
    fragments.append(fragment(originals, database, allowed, 4, 2))
    assess(database, fragments, "n1")
    assert community.effective(database, allowed, now=NOW) == ("ordinary", True)
    fragments.append(fragment(originals, database, allowed, 5, 1))
    assess(database, fragments, "n2")
    assert community.effective(database, allowed, now=NOW) == ("close_circle", True)
    return fragments


def test_boundaries_and_roster_override_class(originals, database, allowed):
    promote(originals, database, allowed)
    assert community.effective(database, allowed, now=NOW+community.STALE) == ("ordinary", True)
    with database:
        for i in range(3):
            members.observe(database, "-10", members.Member(f"guest-{i}", "other"), source="update")
    assert community.effective(database, allowed, now=NOW) == ("ordinary", True)


def test_hysteresis_and_restricted_topic(originals, database, allowed):
    fragments = promote(originals, database, allowed)
    fragments.append(fragment(originals, database, allowed, 6, 0))
    assess(database, fragments, "n3", group_class="ordinary",
           norms=[{"topic": "t1", "description": "work", "restrict": True}])
    assert database.execute("SELECT group_class FROM group_profiles").fetchone()[0] == "close_circle"
    assert community.effective(database, allowed, now=NOW) == ("ordinary", False)
    fragments.append(fragment(originals, database, allowed, 7, 0))
    assess(database, fragments, "n4", group_class="ordinary")
    assert database.execute("SELECT group_class FROM group_profiles").fetchone()[0] == "ordinary"


def test_revoke_initiative_and_reject_bad_evidence(originals, database, allowed):
    fragments = promote(originals, database, allowed)
    configure_group("-10", allowed.options.model_copy(update={"initiative": False}))
    assert community.effective(database, policy_for(allowed.key), now=NOW) == ("ordinary", False)
    group = community.window(database, "-10", fragments, now=NOW)
    with pytest.raises(ValueError):
        community.check(group, verdict(evidence=["ghost"]))
    with database:
        database.execute("UPDATE group_message_meta SET version=2 WHERE message_id='10'")
    assert not community.valid(database, group)


@pytest.mark.parametrize("phrase", ["Мила, не вмешивайся", "Мила, пожалуйста, не надо вмешиваться"])
async def test_unquoted_addressed_stop_revokes_current_topic(invitation, enabled, database, bot, telegram, forum, phrase):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    event = GroupEvent(enabled.key, "9", "101", int(time.time()), "Мила, не вмешивайся", quoted=True)
    with database:
        assert not community.observe(database, event, bot.me)
    assert visit.current()
    msg = telegram(10)
    msg.content.text.text = phrase
    await bot.groups.resolve(forum, msg)
    assert not visit.current()
    assert not enabled.current()
    assert policy_for(enabled.key).muted
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "boundary"


def test_ordinary_initiative_without_nightly_assessment(database, allowed, enabled):
    assert community.effective(database, allowed) == ("ordinary", True)
    configure_group("-10", enabled.options.model_copy(update={"initiative": False}))
    assert community.effective(database, policy_for(allowed.key)) == ("ordinary", False)
