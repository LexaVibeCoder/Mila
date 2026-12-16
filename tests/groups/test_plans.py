"""Current decisions and individual commitments, without replaying expired summaries."""
import pytest

from core.groups import audience, episodes, facts, inbox, plans, summaries

DUE = "2090-10-10"


def outcome(kind, text, by="p1", evidence="m1", **fields):
    return summaries.Finding(kind=kind, text=text, by=by, evidence=[evidence], **fields)


def commit(database, policy, *items):
    episode = episodes.plan(database, policy.key, night=True)[0]
    summary = summaries.Summary(items=list(items))
    with database:
        assert summaries.publish(database, policy, episode, summary)
        assert plans.publish(database, policy, episode, summary)
        assert plans.publish(database, policy, episode, summary)
    return episode


def test_replacement_and_cancellation(originals, enabled, database):
    originals(1, "Решили в 20 часов")
    commit(database, enabled, outcome("decision", "Сеанс в 20"))
    first = plans.current(database, enabled)[0]["item_id"]
    originals(2, "Лучше в 18", parent_id="1")
    commit(database, enabled, outcome("decision", "Сеанс в 18"))
    current, = plans.current(database, enabled)
    assert current["replaces"] == first
    grants = []
    assert plans.brief(database, enabled, grants) == ["Решение: Сеанс в 18"]
    assert grants == [("agreement", current["item_id"])]
    originals(3, "Сеанс отменяется", author="102", parent_id="2")
    commit(database, enabled, outcome("cancelled", "Отмена сеанса"))
    assert not plans.brief(database, enabled, [])
    assert not audience.allowed(database, audience.Audience(enabled), *grants[0])
    assert len(plans.originals(database, enabled, first)) == 1
    assert database.execute("SELECT count(*) FROM group_agenda").fetchone()[0] == 3
    with database:
        inbox.remove(database, "-10", "1")
    assert not plans.originals(database, enabled, first)


def test_promise_per_actor_and_expiry(originals, enabled, database):
    originals(1, "Принесу штатив")
    originals(2, "Сделано", author="102", parent_id="1")
    commit(database, enabled, outcome("promise", "Принести штатив", date=DUE),
           outcome("completed", "Завершено", by="p2", evidence="m2"))
    plan, = plans.current(database, enabled)
    assert plan["actor"] == "101" and plan["due"] == DUE
    card = audience.card(database, audience.Audience(enabled), "101")
    assert "Принести штатив" in str(card)
    assert not plans.current(database, enabled, now=facts._expiry(DUE))
    assert not audience.private_continuation(database, "101")
    originals(3, "Принёс", parent_id="1")
    commit(database, enabled, outcome("completed", "Принёс штатив"))
    assert not plans.current(database, enabled)


def test_only_milas_direct_task_available_to_recipient(originals, enabled, database):
    originals(1, "Поможешь?")
    originals(2, "Принесу штатив", author="42", parent_id="1")
    commit(database, enabled, outcome("promise", "Принести штатив", by="p2", evidence="m2", date=DUE))
    originals(3, "Другой участник", author="103")
    assert "Принести штатив" in str(audience.private_continuation(database, "101"))
    assert not audience.private_continuation(database, "103")
    assert "Мила" in str(plans.brief(database, enabled, []))
    with database:
        database.execute("UPDATE chat_members SET member_status='left' WHERE user_id='101'")
    assert not audience.private_continuation(database, "101")
    with database:
        inbox.remove(database, "-10", "1")
        database.execute("UPDATE chat_members SET member_status='member' WHERE user_id='101'")
    assert not audience.private_continuation(database, "101")


def test_no_guessing_and_no_replay(originals, enabled, database):
    originals(1, "Как-нибудь приду")
    commit(database, enabled, outcome("promise", "Прийти"))
    assert not plans.current(database, enabled)
    originals(2, "Сегодня был показ")
    fragment = commit(database, enabled, outcome("topic", "Обсуждение показа"))
    assert plans.brief(database, enabled, []) == ["Обсуждение показа"]
    with pytest.raises(ValueError):
        summaries.check(fragment, summaries.Summary(items=[outcome("decision", "Другое", updates="m9")]))
    with database:
        inbox.remove(database, "-10", "2")
    assert not plans.brief(database, enabled, [])
