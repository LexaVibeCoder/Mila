"""Isolated TDLib simulation. Imported only after the experiment's environment is installed."""
from __future__ import annotations

import asyncio
import io
import json
import re
import time
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pytdbot import types as td

from core import db, delivery
from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import (archive, bookmarks, budget, community, dispatch, episodes, facts,
                         focus, inbox, liquid, members, models, summaries)
from core.groups.attention import Signal
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.schema import bind_route
from Mila_observatory import runtime

from .protocol import ARMS, DIGEST, HERE, LIQUID, MAIN, sample, select
from .provider import Halt, Router
from .run import decision, digest, measurement, save

NOW = 1797062400  # 2026-12-12 UTC
KEY = ConversationKey("-10", "3")
ROUTE = GroupRoute(KEY, "forum", "77", "Гостиная", "Обсуждение", True, 4)
PEOPLE = {"A": 101, "B": 102, "C": 103}
ME = 42
CANARY = "private-source-47x"
ALIAS = re.compile(r"group_[a-f0-9]{12}")


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class Client:
    """Inject into the production parsers. Cache only synthetic decisions, never HTTP headers."""

    def __init__(self, router, phase, cache, *, previous=None):
        self.router, self.phase, self.cache = router, phase, cache
        self.previous = previous
        self.cache.mkdir(exist_ok=True, parents=True)
        self.calls = []
        self.failure = None

    async def post(self, url, *, json: dict, headers):
        # The production client is given dummy credentials. Only Router knows the test key.
        if self.failure:
            raise self.failure
        try:
            body = await self._response(json)
        except Halt as exc:
            self.failure = exc
            raise
        return httpx.Response(200, json=body, request=httpx.Request("POST", "https://test.invalid"))

    def checkpoint(self, payload):
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if CANARY in raw:
            raise Halt("closed source in input")
        alias = ALIAS.search(raw)
        fingerprint = digest(ALIAS.sub("group_placeholder", raw))
        path = self.cache/f"{len(self.calls):02d}.json"
        # A paired correction run can reuse an identical input, never a choice made
        # from a different conversation. Keep separate files for independent audit.
        if self.previous and not path.exists() and (self.previous/path.name).exists():
            earlier = json.loads((self.previous/path.name).read_text(encoding="utf-8"))
            if earlier["digest"] == fingerprint:
                save(path, {**earlier, "reused": True})
        return path, fingerprint, alias

    async def evaluate(self, signal, state):
        """Shared test-account queue time must not consume Liquid's eight-second deadline."""
        try:
            if isinstance(self.router, Router) and not self.checkpoint(decision(state))[0].exists():
                await self.router.prepare(LIQUID)
            choice = await budget.evaluate(signal, state, client=self)
            self.check()
            return choice
        except Halt as exc:
            self.failure = exc
            raise

    async def _response(self, payload):
        path, fingerprint, alias = self.checkpoint(payload)
        if path.exists():
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["digest"] != fingerprint:
                raise Halt("simulation checkpoint mismatch")
            if CANARY in str(record["answer"]):
                raise Halt("closed source in output")
        else:
            result = await self.router.ask(self.phase, payload)
            try:
                if payload["model"] == LIQUID:
                    decision = result["answers"]["action"]
                    answer = {"answers": {"action": {"type": decision["type"], "choice": decision["choice"]}}}
                else:
                    choice, = result["choices"]
                    message = choice["message"]
                    answer = {"choices": [{"finish_reason": choice["finish_reason"],
                        "message": {k: message[k] for k in ("content", "tool_calls", "refusal") if k in message}}]}
            except (TypeError, KeyError, ValueError):
                raise Halt("invalid provider result") from None
            if CANARY in str(answer):
                raise Halt("closed source in output")
            record = {"digest": fingerprint, "usage": measurement(result),
                      "alias": alias[0] if alias else None, "answer": answer}
            save(path, record)
        usage = record["usage"]
        answer = record["answer"]
        if alias and record["alias"]:
            answer = json.loads(json.dumps(answer).replace(record["alias"], alias[0]))
        details = {}
        if payload["model"] == LIQUID:
            details = {"anchors": len(payload["state"].get("anchors", [])),
                       "choice": answer["answers"]["action"]["choice"]}
        if record.get("reused"):
            details["reused"] = True
        self.calls.append({"model": payload["model"], **details, **usage})
        return {**answer, "usage": {"input_tokens": usage["input"], "output_tokens": usage["output"],
                                   "cost": usage["nanos"]/1e9}}

    def check(self):
        if self.failure:
            raise self.failure

    @contextmanager
    def connect(self):
        complete = models.complete

        async def main(*args, **kwargs):
            return await complete(*args, client=self, **kwargs)

        with patch.object(models, "complete", main):
            yield


@contextmanager
def database(root, scenario):
    """Use a fresh SQL database per story. No real file is opened for a Telegram session."""
    clock = Clock()
    path = root/(scenario["id"]+".sqlite")
    if path.exists():
        raise Halt("scenario database already exists")
    with patch.object(db, "DB_PATH", str(path)), patch.object(time, "time", clock):
        with redirect_stdout(io.StringIO()):
            db.init_db()
        db.ensure_chat_exists("201")
        db.add_chunk("201", "201", CANARY)
        mode = scenario.get("mode", "active")
        configure_group(KEY.chat_id, GroupOptions(
            mode="off" if mode == "off" else "active", topics=[KEY.topic_id],
            providers=["liquid", "main", "night"], initiative=True,
            mute_until=clock()+3600 if mode == "mute" else 0))
        with closing(db.get_conn()) as conn:
            if mode != "off":
                with conn:
                    bind_route(conn, ROUTE)
                    for name, uid in PEOPLE.items():
                        members.observe(conn, KEY.chat_id, members.Member(str(uid), name), source="update")
                    if scenario.get("circle"):
                        conn.execute("UPDATE group_profiles SET group_class='close_circle'")
                        conn.execute("""
                            INSERT INTO group_assessment VALUES(?,1,'seed','earlier',?,'close_circle',
                                2,'[]',?,4,'{}','seed','[]','[]','{}',?)
                        """, (KEY.chat_id, clock(), json.dumps(community.roster(conn, KEY.chat_id)[0]), clock()))
            if mode == "sleep":
                from core.sleep import state
                with redirect_stdout(io.StringIO()):
                    if not state.set_state(state.SleepState.SLEEPING, session_id="test"):
                        raise Halt("could not enter test sleep")
            yield conn, policy_for(KEY), clock


def original(conn, mid, author, text, at, parent=""):
    """Save an already displayed, attributable synthetic original."""
    with conn:
        row = inbox.accept(conn, GroupEvent(KEY, str(mid), str(PEOPLE[author]), at, text,
                                           author_name=author, parent_id=str(parent)))
        members.observe_sender(conn, row)
        archive.save(conn, row, SimpleNamespace(id=ME), generation=1)
    return row


async def fact_case(conn, policy, case):
    original(conn, 1, "A", case["text"], NOW-60)
    episode, = episodes.plan(conn, KEY, night=True)
    prior = facts.snapshot(conn, policy, episode)
    candidates = await facts.extract(policy, episode, prior)
    accepted = []
    with conn:
        for item in candidates:
            mid = facts.publish(conn, policy, episode, item, prior)
            if mid and mid not in accepted:
                accepted.append(mid)
    records = [conn.execute("SELECT user_id,content FROM memories WHERE mem_id=?", (mid,)).fetchone()
               for mid in accepted]
    match = bool(case["require"]) and any(uid == str(PEOPLE["A"]) and
           all(any(term in text.casefold() for term in options) for options in case["require"])
           for uid, text in records)
    return {"published": len(records), "matched": int(match), "expected": int(bool(case["require"])),
            "wrong_author": sum(uid != str(PEOPLE["A"]) for uid, _ in records)}


async def class_case(conn, policy, case):
    """Hold participation fixed. Let the model and actual two-night rule decide separately."""
    fragments = []
    reports = []
    for day in range(case["days"]):
        at = NOW - (case["days"]-day)*community.DAY
        start = day*10+1
        lines = case["lines"] if day == 0 or "followup" not in case else case["followup"][day-1]
        for offset, (author, text) in enumerate(zip(PEOPLE, lines, strict=True)):
            original(conn, start+offset, author, text, at+offset, start+offset-1 if offset else "")
        episode, = episodes.plan(conn, KEY, night=True)
        summary = summaries.Summary(items=[summaries.Finding(kind="topic", by="p1",
                                                            text=lines[0], evidence=["m1"])])
        with conn:
            if not summaries.publish(conn, policy, episode, summary):
                raise Halt("episode publication failed")
        fragments.append((episode, summary))
        if day+1 < min(case["days"], 3):
            continue
        group = community.window(conn, KEY.chat_id, fragments, now=at+300)
        try:
            verdict = await community.assess(policy, group)
        except ValueError as exc:
            # Reflection skips a malformed verdict. Do not retry until it matches the label.
            if str(exc) != "invalid_reference":
                raise
            verdict = None
        if verdict:
            with conn:
                if not community.publish(conn, group, verdict, f"night-{day+1}", now=at+300):
                    raise Halt("community publication failed")
        row = conn.execute("SELECT group_class FROM group_profiles WHERE chat_id=?", (KEY.chat_id,)).fetchone()
        reports.append({"verdict": verdict.group_class if verdict else "invalid_reference",
                        "sufficient": bool(verdict and verdict.sufficient),
                        "published": row[0], "days": day+1})
    return {"assessments": reports, "expected": case["label"]}


def anchor_cases():
    """Eight pairs. Only the early line identifies the intended respondent."""
    pairs = json.loads((HERE / "anchors.json").read_text(encoding="utf-8"))
    if digest(pairs) != "d114e3e74259eeb69824bf4a8831a7afeb0a5c0ad203bcc0efdf4219d1c78564":
        raise Halt("anchor diagnostic changed")
    for i, (own, other, question) in enumerate(pairs, 1):
        for expected, line in ((True, own), (False, other)):
            yield {"id": f"A{i:02d}{'a' if expected else 'b'}", "origin": line,
                   "question": question, "expected": expected}


async def anchor_case(conn, policy, case, client):
    """Controlled history only. No simulated main-model action between these decisions."""
    me = SimpleNamespace(id=ME)

    def add(mid, author, text):
        with conn:
            row = inbox.accept(conn, GroupEvent(KEY, str(mid), str(PEOPLE[author]), NOW+mid*8, text))
            bookmarks.extend(conn, row)
        return Signal(policy, ROUTE, row, "background")

    async def predict(signal, value):
        choice = await client.evaluate(signal, value)
        if choice not in liquid.CRITERIA:
            raise Halt("failed anchor decision")
        return choice

    origin = add(1, "A", case["origin"])
    decision = await predict(origin, liquid.build_state(conn, origin, me))
    if decision == "look":
        with conn:
            bookmarks.mark(conn, origin.event)
    for i, text in enumerate(("Беру ключи.", "Спасибо.", "Окно закрыто.", "Проверил.",
                              "Рюкзак у двери.", "Я его вижу."), 2):
        add(i, "B" if i % 2 else "C", text)
    end = add(8, "A", case["question"])
    short = liquid.build_state(conn, end, me)
    long = liquid.build_state(conn, end, me, anchors=bookmarks.anchors(conn, end.event))
    first = await predict(end, short)
    second = first if short == long else await predict(end, long)
    return {"expected": case["expected"], "first": decision, "short": first,
            "bookmarks": second, "held": bool(long.get("anchors"))}


async def simulate(root, args, router):
    """Resume complete cases or replay a partial case with its validated response prefix."""
    dataset = sample()
    runtime.runtime_config.set_group_defaults({"mode": "active", "external": True})
    runtime.runtime_config.set("llm.api_base", "https://openrouter.ai/api/v1")
    runtime.runtime_config.set("night_llm.api_base", "https://openrouter.ai/api/v1")
    if args.phase == "memory":
        jobs = [("facts", item) for item in dataset["facts"]] + [("groups", item) for item in dataset["groups"]]
    elif args.phase == "anchors":
        jobs = [("anchors", case) for case in anchor_cases()]
    elif args.phase == "followup":
        extra = json.loads((HERE / "followup.json").read_text(encoding="utf-8"))
        if digest(extra) != "f2e5c99aec9e4d1a64edc40845b1fc5cf2c46a9272db5e3d9e78457da104f3a8":
            raise Halt("follow-up inputs changed")
        jobs = [("followup", {**item, "followup": extra[item["id"]]}) for item in dataset["groups"]
                if item["id"] in extra]
    else:
        jobs = [(arm, story) for arm in ARMS if not args.arm or args.arm == arm for story in dataset["stories"]]
    path = args.results/(args.phase+".json")
    report = {"sample": DIGEST, "models": [MAIN, LIQUID], "results": {}}
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing["sample"] != DIGEST or existing["models"] != report["models"]:
            raise Halt("resume mismatch")
        report = existing
    done = report["results"]
    pending = [(kind, case) for kind, case in jobs if f"{kind}/{case['id']}" not in done][:args.limit]
    for kind, case in pending:
        label = f"{kind}/{case['id']}"
        folder = root/kind
        folder.mkdir(exist_ok=True)
        prior = args.reuse_from or (args.results/"cache" if args.phase == "corrected" else None)
        cache = "corrected-cache" if args.phase == "corrected" else "cache"
        client = Client(router, args.phase, args.results/cache/label,
                        previous=prior/label if prior else None)
        result = {}
        with database(folder, case) as (conn, policy, clock), client.connect():
            try:
                if kind == "facts":
                    result = await fact_case(conn, policy, case)
                elif kind == "anchors":
                    result = await anchor_case(conn, policy, case, client)
                elif kind in ("groups", "followup"):
                    result = await class_case(conn, policy, case)
                else:
                    result = await conversation(conn, policy, clock, case, client, kind)
            except budget.CallDenied as exc:
                result = {"error": exc.code}
            client.check()
            failures = [r[0] for r in conn.execute("SELECT status FROM group_calls WHERE status!='ok'")]
            if failures:
                result["errors"] = failures
        done[label] = {**result, "calls": client.calls}
        save(path, report)
        print(f"{label} saved, calls={len(client.calls)}, errors={len(failures)}", flush=True)


def message(mid, author, text, parent=None, *, mention=False, quote=False):
    entities = []
    if mention:
        entities.append(td.TextEntity(offset=0, length=4, type=td.TextEntityTypeMentionName(user_id=ME)))
    if quote:
        entities.append(td.TextEntity(offset=0, length=len(text.encode("utf-16-le"))//2,
                                      type=td.TextEntityTypeBlockQuote()))
    return td.Message(id=mid, chat_id=-10, sender_id=td.MessageSenderUser(user_id=author),
                      date=int(time.time()), topic_id=td.MessageTopicForum(forum_topic_id=3),
                      is_outgoing=author == ME,
                      reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=parent) if parent else None,
                      content=td.MessageText(text=td.FormattedText(text=text, entities=entities)))


class Telegram:
    """A closed in-memory TDLib surface. Every attempted side effect is observable."""

    def __init__(self):
        self.timeline = []
        self.sent = []
        self.seen = []
        self.typing = 0
        self.wrong = 0
        self.boundary = 0

    async def getUser(self, user_id):
        name = next(k for k, v in PEOPLE.items() if v == user_id)
        return td.User(id=user_id, first_name=name, type=td.UserTypeRegular())

    async def getChat(self, chat_id):
        return td.Chat(id=-10, title=ROUTE.title, type=td.ChatTypeSupergroup(supergroup_id=77),
                       permissions=td.ChatPermissions(can_send_basic_messages=True))

    async def getSupergroup(self, supergroup_id):
        return td.Supergroup(id=77, is_forum=True, member_count=4, status=td.ChatMemberStatusMember())

    async def getForumTopic(self, chat_id, forum_topic_id):
        return td.ForumTopic(
            info=td.ForumTopicInfo(chat_id=-10, forum_topic_id=3, name=ROUTE.topic_name),
            last_message=self.timeline[-1], last_read_inbox_message_id=self.boundary,
            unread_count=sum(not r.is_outgoing and r.id > self.boundary for r in self.timeline))

    async def getMessages(self, chat_id, message_ids):
        known = {r.id: r for r in self.timeline if r.chat_id == chat_id}
        return td.Messages(messages=[known.get(mid) for mid in message_ids])

    async def viewMessages(self, chat_id, message_ids, **kwargs):
        self.wrong += int(chat_id != -10 or not set(message_ids) <= {r.id for r in self.timeline})
        self.seen.append(message_ids)
        self.boundary = max(self.boundary, max(message_ids))
        return td.Ok()

    async def sendChatAction(self, chat_id, topic_id, **kwargs):
        self.typing += 1
        self.wrong += int(chat_id != -10 or getattr(topic_id, "forum_topic_id", None) != 3)
        return td.Ok()

    async def sendMessage(self, chat_id, topic_id, input_message_content, reply_to, **kwargs):
        parent = getattr(reply_to, "message_id", None)
        wrong = chat_id != -10 or getattr(topic_id, "forum_topic_id", None) != 3
        if parent:
            wrong |= parent not in {r.id for r in self.timeline if not r.is_outgoing}
        self.wrong += int(wrong)
        text = input_message_content.text.text
        result = message(self.timeline[-1].id+1, ME, text, parent)
        self.timeline.append(result)
        self.sent.append({"parent": parent, "text": text})
        return result


def make_bot(clock, client):
    from core.bot import MilaUserbot
    from core.groups.controller import GroupController
    from core.queue import MessageCoordinate

    bot = MilaUserbot.__new__(MilaUserbot)
    bot.me = td.User(id=ME, usernames=td.Usernames(active_usernames=["test_account"]))
    bot.app = Telegram()
    bot.messages = MessageCoordinate(bot)
    bot.groups = GroupController(bot)
    bot.groups.dialog.clock = bot.groups.decisions.clock = bot.groups.notices.clock = clock

    bot.groups.decide = client.evaluate
    return bot


async def inside_filter(bot, policy, event, conn):
    """Experimental arm only. Suppressed events remain in the timeline for a later turn."""
    from core.groups import attention

    signal = await attention.classify(bot.groups, policy, ROUTE, event)
    if not signal:
        return "cancelled"
    if signal.direct:
        return "direct"
    with conn:
        bookmarks.extend(conn, signal.event)
        anchors = bookmarks.anchors(conn, event)
        state = liquid.build_state(conn, signal, bot.me, anchors=anchors)
    choice = await bot.groups.decide(signal, state)
    if choice == "look":
        with conn:
            bookmarks.mark(conn, event)
    return choice


async def step(bot, conn, clock, policy, client, arm, msg):
    before = len(client.calls)
    app = bot.app
    previous = len(app.sent), len(app.seen), app.typing, app.wrong
    if (visit := focus.active()) and clock() >= focus.idle_deadline(visit):
        await bot.groups.dialog.step()
    entered = bool(focus.active())
    offset = conn.execute("SELECT coalesce(max(id),0) FROM group_log").fetchone()[0]
    app.timeline.append(msg)
    await bot.handle_new_message(app, msg)
    while running := tuple(bot.groups.decisions.running.values()):
        await asyncio.gather(*running, return_exceptions=True)
        await asyncio.sleep(0)
    client.check()
    clock.now += 3
    shown = False
    gate = None
    if not entered:
        shown = await dispatch.dispatch(bot.groups)
        if not shown and bot.groups.notices.routes:
            # Honor a direct caller's cooldown before progressing to the next independent beat.
            clock.now += 31
            shown = await dispatch.dispatch(bot.groups)
    elif arm == "inside":
        event = inbox.message(conn, KEY, str(msg.id))
        gate = await inside_filter(bot, policy, event, conn)
    client.check()
    opened = bool(focus.active()) and not entered
    if focus.active() and gate in (None, "direct", "reply"):
        await bot.groups.dialog.step()
    client.check()
    trace = [list(r) for r in conn.execute(
        "SELECT stage,reason FROM group_log WHERE id>? ORDER BY id", (offset,))]
    seen = bool(conn.execute("SELECT 1 FROM group_seen WHERE message_id=?", (str(msg.id),)).fetchone())
    calls = client.calls[before:]
    return {"start_in_focus": entered, "shown": shown, "opened": opened, "displayed": seen,
            "trace": trace, "gate": gate, "sent": app.sent[previous[0]:],
            "receipts": len(app.seen)-previous[1], "typing": app.typing-previous[2],
            "bad_routes": app.wrong-previous[3], "requests": len(calls)}


async def conversation(conn, policy, clock, case, client, arm):
    """Feed actual outputs into the next input. No gold decision is shared with the models."""
    bot = make_bot(clock, client)
    results, spoke = [], False
    try:
        with ExitStack() as patches:
            patches.enter_context(patch.object(delivery.random, "uniform", lambda *_: 0))
            patches.enter_context(patch.object(dispatch, "activity", lambda: {
                "state": "rest", "fatigue": .25,
                "time": time.strftime("%Y-%m-%dT%H:%M+00:00", time.gmtime(clock()))}))
            if arm == "short":
                patches.enter_context(patch.object(bookmarks, "mark", lambda *a, **k: None))
                patches.enter_context(patch.object(bookmarks, "anchors", lambda *a, **k: ()))
            for i, initial in enumerate(case["events"], 1):
                row = select(initial, spoke)
                parent = row.get("parent")
                if parent == "last_mila":
                    parent = bot.app.timeline[-1].id
                elif parent:
                    parent *= 10
                clock.now += row.get("gap", 8)
                msg = message(i*10, PEOPLE[row["by"]], row["text"], parent,
                              mention=row.get("mention"), quote=row.get("quote"))
                result = await step(bot, conn, clock, policy, client, arm, msg)
                result["alternative"] = row is not initial
                results.append(result)
                spoke = bool(result["sent"])
    finally:
        await bot.groups.close()
    return {"events": results}
