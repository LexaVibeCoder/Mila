"""One autonomous entry from a private turn or proactive rest.

Only metadata enters the chooser; ordinary private tools never resolve a group.
A selected route is revalidated by GroupController and focus before opening its
own topic context. No fake incoming event or notification capability is created.
"""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import time

from core import db
from core.events import ConversationKey
from core.groups import budget, community, inbox, outbox
from core.groups.policy import Policy, policy_for, known_group_topics
from core.local_time import now_local
from core.groups.tokens import encoded, shorten

REENTRY_COOLDOWN = 300


@dataclass(frozen=True)
class Choice:
    alias: str
    topic: str
    policy: Policy
    kind: str
    telegram_group_id: str
    through: int
    title: str = ""


def pending_notice(conn, key):
    """A real invitation wins over choosing the same topic or a new direct call."""
    return bool(conn.execute("""
        SELECT 1 FROM group_notices WHERE expires>? AND NOT granted
        AND ((chat_id=? AND topic_id=?) OR reason IN ('mention','reply_to_self')) LIMIT 1
    """, (time.time(), *key.ids)).fetchone())


def allowed(conn, policy):
    return bool(policy and policy.active and policy.permits('main')
                and community.effective(conn, policy)[1]
                and policy.options.sends_per_minute != 0 and not outbox.paused(conn,policy.key.chat_id)
                and not budget.availability(conn, policy.key.chat_id, policy.options.limits,
                                            'main', now_local().date().isoformat(), time.time())['reason'])


def fresh_human_source(conn, policy):
    """Only new human originals bypass the unchanged-topic cooldown."""
    key=policy.key
    seq=conn.execute("""
        SELECT coalesce(max(i.seq),0) FROM group_inbox i JOIN group_profiles p USING(chat_id)
        WHERE i.chat_id=? AND i.topic_id=? AND CAST(i.message_id AS INTEGER)>=?
        AND i.version=0
        AND i.author_id!='' AND json_extract(i.payload,'$.author_kind')='user'
        AND NOT coalesce(json_extract(i.payload,'$.outgoing'),0)
        AND NOT coalesce(json_extract(i.payload,'$.automatic'),0)
        AND NOT coalesce(json_extract(i.payload,'$.forwarded'),0)
        AND NOT coalesce(json_extract(i.payload,'$.quoted'),0)
        AND coalesce(json_extract(i.payload,'$.service'),'')=''
        AND (coalesce(length(i.body),0)>0 OR json_extract(i.payload,'$.kind')!='text'
             OR EXISTS (SELECT 1 FROM chunks c WHERE c.chunk_id=i.chunk_id AND length(c.content)>0))
        AND coalesce(json_extract(i.payload,'$.audience_version'),0)=p.audience_version
        AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id=i.author_id AND u.relationship_type='blocked')
    """,(*key.ids,policy.first_message)).fetchone()[0]
    seen=conn.execute("""
        SELECT coalesce(max(max(entry_seq,seen_seq)),0) FROM group_visits WHERE chat_id=? AND topic_id=?
    """,key.ids).fetchone()[0]
    # This query matches the current original and audience version, without
    # loading message bodies into a private turn. At focus transition it is
    # repeated inside the same write transaction as the policy recheck.
    return seq if seq > seen else 0


def entry_available(conn, policy, *, now=None):
    """Entry doesn't require new messages. Avoid repeated unchanged autonomous visits."""
    if pending_notice(conn, policy.key):
        return False
    if fresh_human_source(conn, policy):
        return True
    if now is None:
        now = time.time()
    last = conn.execute("""
        SELECT max(coalesce(ended, started)) FROM group_visits
        WHERE chat_id=? AND topic_id=?
    """, policy.key.ids).fetchone()[0]
    return last is None or now - last >= REENTRY_COOLDOWN


def selectable():
    """Metadata only. No private/group message bodies are read at selection time."""
    groups = defaultdict(list)
    with closing(db.get_conn()) as conn:
        for row in known_group_topics(conn):
            key = ConversationKey(row['chat_id'], row['topic_id'])
            policy = policy_for(key, conn=conn)
            if not allowed(conn, policy):
                continue
            through = inbox.boundary(conn, key)
            if not entry_available(conn, policy):
                continue
            groups[row['alias']].append((row, policy, through))
    result = {}
    for alias, rows in groups.items():
        names = set()
        for row, policy, through in rows:
            base = (db.normalize_chat_alias(row['name'])[:32].strip('-') or 'тема') if row['chat_kind']=='forum' else ''
            topic, suffix = base, 2
            while topic in names:
                topic = f'{base}-{suffix}'
                suffix += 1
            names.add(topic)
            result.setdefault(alias, []).append(Choice(alias, topic, policy, row['chat_kind'], row['telegram_group_id'], through, row['chat_name'] or ''))
    return result


def choose(offered, alias, topic=None):
    candidates = offered.get(alias, ())
    if topic is None:
        return candidates[0] if len(candidates)==1 else None
    return next((c for c in candidates if c.topic == topic), None)


def tools(offered):
    from Mila_observatory.runtime import runtime_config
    from core.tools.executor import group_entry_note, group_speech_allowed
    if not group_speech_allowed() or not offered or runtime_config.get('tools', {}).get('presence', True) is not True:
        return []
    topics = sorted({c.topic for rows in offered.values() for c in rows if c.topic})
    props = {'chat_alias': {'type': 'string', 'enum': sorted(offered)}, 'note': group_entry_note()}
    if topics:
        props['topic_alias'] = {'type':'string', 'enum':topics,
                                'description':'Выбери тему этой группы; обязательно, если тем несколько.'}
    return [{'type':'function','function':{
        'name':'enter_group', 'description':'Самой открыть одну разрешённую группу из отдыха или личного диалога. '
        'Укажи точный chat_alias из списка, не название. Вход завершает текущий личный диалог, '
        'не отправляет сообщение и открывает отдельный контекст группы.',
        'parameters':{'type':'object','additionalProperties':False,'properties':props,'required':['chat_alias','note']}}}]


def describe(offered):
    return '\n'.join(f'- Группа · {alias}' + '; chat_alias: '+encoded(alias)
                     + ('; название: '+encoded(shorten(rows[0].title, 100)) if rows[0].title else '')
                     + ('; topic_alias: '+', '.join(encoded(c.topic) for c in rows) if rows[0].topic else '')
                     for alias, rows in offered.items())
