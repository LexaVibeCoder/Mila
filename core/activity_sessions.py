"""Render the real action warehouse as bounded, first-person state intervals.

No raw conversation is read by this projection. An optional closed-visit
summary is rendered only with the caller's permitted destination. Only an
actual focus transition or canonical group visit creates an interval. Delivery
receipts retain their initiating state generation; older uncertain provenance
is not fabricated. This is a read-only projection of the existing warehouse.
"""
from datetime import datetime
import json
from core.local_time import local_zone


_STATE={'dialog','rest','working','sleep'}
# Rendering is synchronous on the prompt path. Bound metadata work even
# for a very old currently active state, without truncating durable storage.
_EVENT_LIMIT=4096


def _meta(row):
    try:
        value=json.loads(row.get('meta') or '{}')
        return value if isinstance(value,dict) else {}
    except (ValueError,TypeError):
        return {}


def _identity(row):
    return row.get('chat_id'),row.get('topic_id')


def _matches_prev(point,nxt):
    if nxt.get('prev_state')!=point.get('state'):
        return False
    if (nxt.get('prev_chat_id'),nxt.get('prev_topic_id'))!=_identity(point):
        return False
    if point.get('generation') is not None and nxt.get('generation') is not None:
        return nxt['generation']==point['generation']+1
    return True


def _intervals(conn,since,now,cap,j):
    """Use actual endpoints, independent of message/display caps."""
    cols='id,created_at,kind,state,prev_state,chat_id,topic_id,prev_chat_id,prev_topic_id,generation,meta'
    rows=conn.execute(f"""SELECT {cols} FROM action_journal WHERE kind IN ('state','wake')
                          AND created_at>=? AND created_at<=? ORDER BY created_at DESC,id DESC LIMIT ?""",(since.isoformat(),now.isoformat(),max(256,cap*12))).fetchall()
    predecessor=conn.execute(f"SELECT {cols} FROM action_journal WHERE kind IN ('state','wake') AND created_at<? ORDER BY created_at DESC,id DESC LIMIT 1",(since.isoformat(),)).fetchone()
    if predecessor:
        rows.append(predecessor)
    points=[dict(r,at=j._parse_utc(r['created_at'])) for r in rows if r['state'] in _STATE]
    points=[p for p in points if p['at'] is not None]
    by_gen={p['generation']:p for p in points if p['generation'] is not None}
    tables=j._tables(conn)
    if 'group_visits' in tables:
        groups=conn.execute("""SELECT generation,chat_id,topic_id,started,ended FROM group_visits
                    WHERE started<=? AND (ended IS NULL OR ended>=?) ORDER BY started DESC LIMIT ?""",(now.timestamp(),since.timestamp(),max(256,cap*12))).fetchall()
        for g in groups:
            start,end=j._epoch(g['started']),j._epoch(g['ended'])
            if start is None:
                continue
            point=by_gen.get(g['generation'])
            if point is None:
                point=dict(g,id=0,kind='state',state='dialog',prev_state=None,meta='{}',at=start)
                points.append(point); by_gen[g['generation']]=point
            point['at']=start
            point['canonical_group']=True
            point['canonical_end']=end
    # New transition records contain the actual prior persisted start. Recover
    # a missing initial/predecessor state, never infer from a later timestamp.
    for point in list(points):
        meta=_meta(point); prev_gen=meta.get('prev_generation')
        at=j._parse_utc(meta.get('prev_started')); prev_state=point.get('prev_state')
        if (type(prev_gen) is not int or prev_gen in by_gen or at is not None and at>point['at'] or
                prev_state not in _STATE or prev_state=='dialog' and not point.get('prev_chat_id')):
            continue
        prev=dict(id=0,kind='state',state=prev_state,chat_id=point.get('prev_chat_id'),topic_id=point.get('prev_topic_id'),
                  generation=prev_gen,meta='{}',at=at or min(since,point['at']),start_unknown=at is None,witnessed_end=point['at'])
        by_gen[prev_gen]=prev; points.append(prev)
    presence=None
    if 'presence_state' in tables:
        row=conn.execute('SELECT state,focus_chat_id,focus_topic_id,generation,updated_at FROM presence_state WHERE id=1').fetchone()
        if row:
            at=j._parse_utc(row['updated_at'])
            if (at is not None and at<=now or at is None and abs((j._as_utc()-now).total_seconds())<5) and row['state'] in _STATE:
                presence=dict(row,at=at or since,start_unknown=at is None,chat_id=row['focus_chat_id'],topic_id=row['focus_topic_id'])
                point=by_gen.get(row['generation'])
                if point is None:
                    # A previously deployed/initial state has a real persisted start,
                    # but no new tracking witness. Never claim complete older actions.
                    point=dict(presence,id=0,kind='state',prev_state=None,meta='{}')
                    points.append(point); by_gen[row['generation']]=point
    points.sort(key=lambda p:(p['at'],p.get('id',0)))
    intervals=[]
    for i,point in enumerate(points):
        nxt=points[i+1] if i+1<len(points) else None
        end=point.get('canonical_end') or point.get('witnessed_end')
        active=False
        if end is None and not point.get('canonical_group') and nxt and _matches_prev(point,nxt):
            end=nxt['at']
        if end is None and presence and point.get('generation')==presence['generation'] and point['state']==presence['state'] and _identity(point)==_identity(presence):
            active=True
        if end is not None and end>now:
            end=None
        if end is not None and end<point['at']:
            end=None  # clock corrections or incomplete legacy records never fake time
        tracked=_meta(point).get('tracked') is True
        if tracked and point.get('topic_id') is not None:
            from core.groups.policy import policy_for
            from core.events import ConversationKey
            policy=policy_for(ConversationKey(*_identity(point)),conn=conn)
            if not policy or (now-point['at']).total_seconds()>policy.options.diagnostic_days*86400:
                tracked=False
        point.update(end=end,active=active,tracked=tracked,events=[])
        intervals.append(point)
    return intervals


def _events(conn,intervals,since,now,j):
    """Only metadata, for all chosen interval generations (including late ACKs)."""
    gens=list({v['generation'] for v in intervals if v.get('generation') is not None})
    keys=json.dumps(gens)
    cols={r[1] for r in conn.execute('PRAGMA table_info(action_journal)')}
    causal='activity_generation' if 'activity_generation' in cols else 'NULL'
    result=[]
    tables=j._tables(conn)
    private_deleted=("EXISTS(SELECT 1 FROM private_original_state p WHERE p.chat_id=a.chat_id AND p.telegram_message_id=a.message_id AND p.deleted)"
                     if 'private_original_state' in tables else '0')
    group_deleted=("EXISTS(SELECT 1 FROM group_receipts r WHERE r.chat_id=a.chat_id AND r.message_id=a.message_id AND r.deleted)"
                   if 'group_receipts' in tables else '0')
    rows=conn.execute(f"""SELECT id,created_at,kind,chat_id,topic_id,message_id,meta,{causal} AS origin,
      CASE WHEN topic_id IS NULL THEN {private_deleted} ELSE {group_deleted} END AS deleted
      FROM action_journal a WHERE kind NOT IN ('state','wake') AND created_at<=?
      AND (created_at>=? OR {causal} IN (SELECT value FROM json_each(?))) ORDER BY created_at DESC,id DESC LIMIT ?""",(now.isoformat(),since.isoformat(),keys,_EVENT_LIMIT+1)).fetchall()
    partial=len(rows)>_EVENT_LIMIT
    for raw in rows[:_EVENT_LIMIT]:
        e=dict(raw); e['at']=j._parse_utc(e['created_at']); e['meta']=_meta(e)
        if e['at'] is None:
            continue
        if e['kind'] in ('send_message','read'):
            if not j._valid_message_id(e['message_id']):
                continue
            if e['deleted']:
                if e['kind']=='send_message':
                    e['kind']='suppressed_send'  # do not assert no reply when erased
                else:
                    continue
        result.append(e)
    if 'group_sends' in tables:
        columns={r[1] for r in conn.execute('PRAGMA table_info(group_sends)')}
        origin="coalesce(s.activity_generation,s.generation)" if 'activity_generation' in columns else 's.generation'
        revoked='s.activity_revoked' if 'activity_revoked' in columns else '0'
        query=f"""SELECT s.chat_id,s.topic_id,s.updated,s.created,s.via,s.confirmed_id AS message_id,s.status,
              {origin} AS origin,{revoked} AS revoked,
              EXISTS(SELECT 1 FROM group_receipts r WHERE r.chat_id=s.chat_id AND r.message_id=s.confirmed_id AND r.deleted) AS deleted
              FROM group_sends s WHERE s.created<=? AND (s.updated>=? OR {origin} IN (SELECT value FROM json_each(?)))
              ORDER BY s.updated DESC LIMIT ?"""
        rows=conn.execute(query,(now.timestamp(),since.timestamp(),keys,_EVENT_LIMIT+1)).fetchall()
        partial=partial or len(rows)>_EVENT_LIMIT
        for raw in rows[:_EVENT_LIMIT]:
            e=dict(raw); e['id']=0
            e['at']=j._epoch(e['updated']) if e['status']=='confirmed' else j._epoch(e['created'])
            e['initiated']=j._epoch(e['created'])
            if e['at'] is None or e['at']>now:
                continue
            e['meta']={'speech':'note' if e['via']=='send_message_brush_off' else 'reply','status':e['status']}
            if e['status']=='confirmed' and j._valid_message_id(e['message_id']):
                e['kind']='suppressed_send' if e['revoked'] or e['deleted'] else 'send_message'
            else:
                e['kind']='send_attempt'
            result.append(e)
    # Private confirmations can be late, but the original attempt's timestamp
    # is the time to show for a one-shot initiation in its containing interval.
    attempted={e['id']:e['at'] for e in result if e['kind']=='send_attempt' and e['id']}
    for e in result:
        if e['kind']=='send_message' and e['meta'].get('attempt_id') in attempted:
            e['initiated']=attempted[e['meta']['attempt_id']]
    return sorted(result,key=lambda e:(e['at'],e['id'])),partial


def _plural(n,forms):
    return forms[2] if 11<=n%100<=14 else forms[0] if n%10==1 else forms[1] if 2<=n%10<=4 else forms[2]


def _when(at,start=None):
    zone=local_zone(); t=at.astimezone(zone)
    fmt='%H:%M' if start is not None and start.astimezone(zone).date()==t.date() else '%d.%m %H:%M'
    return '['+t.strftime(fmt)+']'


def _range(visit):
    start,end=visit['at'],visit['end']; zone=local_zone(); first=start.astimezone(zone)
    if end is not None:
        t=end.astimezone(zone)
        last=t.strftime(('%H:%M' if first.date()==t.date() else '%d.%m %H:%M')+(' %z' if first.utcoffset()!=t.utcoffset() else ''))
    else:
        last='сейчас' if visit['active'] else '?'
    if visit.get('start_unknown'):
        return '[?–'+(end.astimezone(zone).strftime('%d.%m %H:%M') if end is not None else last)+']'
    return '['+first.strftime('%d.%m %H:%M'+(' %z' if end is not None and first.utcoffset()!=end.astimezone(zone).utcoffset() else ''))+'–'+last+']'


def _label(conn,event,j,cache):
    chat,topic=_identity(event)
    if not chat:
        return ''
    key=chat,topic
    if key not in cache:
        cache[key]=j._place(conn,chat,topic)
    alias=cache[key]
    kind='группа' if topic is not None else 'личка'
    return kind+'='+json.dumps(alias,ensure_ascii=False) if alias else ('группа' if topic is not None else 'личный чат')


def _detail(conn,e,j,cache,visit=None):
    kind=e['kind']; meta=e['meta']
    if kind=='empty_check':
        return None
    if kind=='send_attempt':
        if meta.get('status')=='confirmed':
            return None
        text='не удалось отправить сообщение' if meta.get('status')=='failed' else 'попыталась отправить сообщение, отправка не подтверждена'
    elif kind=='suppressed_send':
        text='подтверждение отправки недоступно'
    elif kind=='send_message':
        text='отправила короткое сообщение по уведомлению' if meta.get('speech')=='note' else 'подтверждена отправка сообщения'
    elif kind=='read':
        text='отметила сообщение прочитанным' if meta.get('read_exact') else 'отметила сообщения прочитанными, число не сохранено'
    elif kind in j._TOOL_ACTIVITY:
        text=j._TOOL_ACTIVITY[kind].removeprefix('Я ').rstrip('.')
        if kind=='mute_chat' and e.get('topic_id') is not None:
            text='заглушила уведомления группы'
        if kind=='open_failed':
            text='не удалось открыть чат'
    else:
        return None
    # Cross-target actions are expressly not new visits. Never expose a raw
    # name or a hidden/deleted chat's old alias.
    if e.get('chat_id') and (visit is None or _identity(e)!=_identity(visit) or kind in ('open_failed','send_message','send_attempt')):
        label=_label(conn,e,j,cache)
        if label:
            text+=' ('+label+')'
    at=e.get('initiated') or e['at']
    if visit is not None:
        when=_when(at,None if visit.get('start_unknown') else visit['at']); outside=not visit.get('start_unknown') and at<visit['at'] or visit['end'] is not None and at>visit['end']
        return 'В '+when+' '+text+(' (результат вне интервала)' if outside else '')+'.'
    return _when(at)+' | '+text[:1].upper()+text[1:]+'.'


def _visit_text(conn,visit,j,cache,summary=""):
    events=sorted(visit['events'],key=lambda e:(e.get('initiated') or e['at'],e['id'])); state=visit['state']; matching=[]; detail=[]
    for e in events:
        if state=='dialog' and _identity(e)==_identity(visit) and e['kind'] in ('read','empty_check','send_attempt','send_message','suppressed_send') and e['meta'].get('speech')!='note':
            matching.append(e)
        else:
            rendered=_detail(conn,e,j,cache,visit)
            if rendered:
                detail.append(rendered)
    if state=='dialog':
        reads=sum(e['kind']=='read' and e['meta'].get('read_exact') is True for e in matching)
        unknown=any(e['kind']=='read' and e['meta'].get('read_exact') is not True for e in matching)
        empty={e['meta'].get('empty') for e in matching if e['kind']=='empty_check'}
        if reads:
            suffix=_plural(reads,('новое сообщение','новых сообщения','новых сообщений'))
            body='Отметила прочитанными '+('как минимум ' if unknown or visit.get('partial') else '')+str(reads)+' '+suffix+'.'
        elif unknown:
            body='Отметила сообщения прочитанными, число не сохранено.'
        elif 'telegram' in empty and not visit.get('partial'):
            body='При проверке новых сообщений не было.'
        elif 'available' in empty and not visit.get('partial'):
            body='В доступном контексте новых реплик не было.'
        else:
            body='Открыла чат, сведения о новых сообщениях не сохранены.'
        sends=sum(e['kind']=='send_message' for e in matching)
        uncertain=any(e['kind']=='send_attempt' and e['meta'].get('status')!='confirmed' for e in matching)
        suppressed=any(e['kind']=='suppressed_send' for e in matching)
        confirmed_attempts=sum(e['kind']=='send_attempt' and e['meta'].get('status')=='confirmed' for e in matching)
        note_same=any(e['kind'] in ('send_message','send_attempt','suppressed_send') and e['meta'].get('speech')=='note' and _identity(e)==_identity(visit) for e in events)
        if sends:
            body+=' Отправила '+('как минимум ' if visit.get('partial') else '')+str(sends)+' '+_plural(sends,('сообщение','сообщения','сообщений'))+'.'
        if uncertain:
            body+=' Отправка не подтверждена.'
        elif not sends and not note_same:
            if not visit['tracked'] or suppressed or confirmed_attempts or visit.get('uncertain_legacy') or visit.get('partial'):
                body+=' Нет доступных подтверждений ответа.'
            else:
                body+=' '+('Пока не ' if visit['active'] else 'Не ')+('отвечала.' if reads or unknown else 'писала.')
        if summary:
            # One content summary, not another parallel technical line. Keep
            # uncertain/late receipts explicit instead of asserting success.
            body=summary
            if uncertain:
                body+=" Отправка другого сообщения не подтверждена."
        label=_label(conn,visit,j,cache)
    else:
        active=visit['active']
        body={'rest':'Отдыхаю.' if active else 'Отдыхала.', 'working':'Занимаюсь своими делами.' if active else 'Занималась своими делами.', 'sleep':'Сплю.' if active else 'Спала.'}[state]
        if visit.get('kind')=='wake':
            body='Проснулась. '+body
        label=''
    # A particularly busy interval remains a single complete token-budgetable
    # line. All individual actions remain in durable storage, no semantic summary.
    if len(detail)>16:
        detail=detail[-16:]+['Ещё '+str(len(detail)-16)+' действий сохранены.']
    if detail:
        body+=' '+' '.join(detail)
    if visit.get('partial'):
        body+=' Показана часть сохранённых действий.'
    if visit['end'] is None and not visit['active']:
        body+=' Конец не сохранён.'
    return _range(visit)+(' '+label if label else '')+' | '+body


def project(conn, since, midnight, now, cap, j, *, target_chat=None,target_topic=None,
            include_dialogue=False,owner=False,grants=None,allowed_group=None):
    intervals=_intervals(conn,since,now,cap,j)
    # Use exact causal linkage where available. Prior events with only a
    # timestamp are associated only with an unambiguous proven interval.
    by_gen={v['generation']:v for v in intervals if v.get('generation') is not None}
    table=[]; labels={}; scope_cache={}
    def visible(e):
        chat,topic=_identity(e); allow=e.get('kind')=='mute_chat'; key=(chat,topic,allow)
        if key not in scope_cache:
            scope_cache[key]=j._visible_scope(conn,chat,topic,allow_muted=allow)
        return scope_cache[key]
    events,partial=_events(conn,intervals,since,now,j)
    for e in events:
        if not visible(e):
            continue
        v=by_gen.get(e.get('origin')) if e.get('origin') is not None else None
        if v is None and e.get('origin') is None:
            # Old private outgoing rows cannot prove which re-entry originated
            # a late confirmation. Keep that real fact standalone, not guessed.
            historical_send=e['kind'] in ('send_message','suppressed_send','send_attempt','read')
            if historical_send:
                for p in intervals:
                    if (p['state']=='dialog' and _identity(p)==_identity(e) and p['at']<=e['at'] and
                            ((p['end'] is not None and e['at']<p['end']) or p['active'] and e['at']<=now)):
                        # Show the unlinked receipt separately, but never say we
                        # didn't write in a potentially related actual session.
                        p['uncertain_legacy']=True
            else:
                candidates=[p for p in intervals if p['at']<=e['at'] and ((p['end'] is not None and e['at']<p['end']) or p['active'] and e['at']<=now)
                            and (e['kind']!='read' or _identity(p)==_identity(e))]
                if len(candidates)==1:
                    v=candidates[0]
        if v is not None and visible(v):
            v['events'].append(e)
        elif e['at']>=midnight:
            rendered=_detail(conn,e,j,labels)
            if rendered:
                table.append((e['at'],rendered,False))
    for v in intervals:
        v['partial']=partial
        if not visible(v):
            continue
        if v['at']>=midnight or v['end'] is not None and v['end']>=midnight or v['active'] or any(e['at']>=midnight for e in v['events']):
            summary=""
            if include_dialogue and 'private_session_summaries' in j._tables(conn):
                from core.memory.session_memory import dialogue_summary
                summary=dialogue_summary(conn,v,target_chat=target_chat,target_topic=target_topic,
                       owner=owner,grants=grants,allowed_group=allowed_group)
            table.append((v['at'],_visit_text(conn,v,j,labels,summary),True))
    table.sort(key=lambda x:x[0])
    chosen=set([i for i,row in enumerate(table) if row[2]][-max(1,cap//2):])
    for i in reversed(range(len(table))):
        if len(chosen)>=cap: break
        chosen.add(i)
    return '\n'.join(table[i][1] for i in sorted(chosen))
