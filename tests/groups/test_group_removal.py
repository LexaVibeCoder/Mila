"""Removing a registry entry is not clearing history or leaving Telegram."""
import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from core import db
from core.groups import focus, inbox, selection
from core.groups.policy import policy_for, visible_group_aliases
from Mila_observatory.api.group_pipeline import group_turns


async def page(api):
    return (await api.get(str(api.base_url).rstrip('/'))).json()


async def test_remove_preserves_history_revokes_focus_and_blocks_auto_add(api, bot, database, invitation, originals, runtime, telegram):
    visit=focus.enter(bot.groups,bot.groups.notices.take())
    originals('8',text='synthetic archived group original')
    db.ensure_chat_exists('201','private')
    db.add_chunk('201','201','synthetic private')
    before=(await page(api))['groups'][0]
    counts={t:database.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
            for t in ('chunks','group_message_meta','group_profiles','group_topics','chat_aliases')}
    response=await api.delete('-10',params={'expected_version':before['version']})
    assert response.status_code==200
    removed_version=response.json()['version']
    assert removed_version==before['version']+1
    assert not visit.current() and not invitation.valid(bot.groups)
    assert not database.execute('SELECT 1 FROM group_holds').fetchone()
    assert not database.execute('SELECT 1 FROM group_notices').fetchone()
    assert {t:database.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in counts}==counts
    data=await page(api)
    assert not data['groups'] and data['removed_groups'][0]['id']=='-10'
    assert policy_for(invitation.policy.key) is None
    assert not visible_group_aliases() and not selection.selectable()
    # Automatic add is enabled after deletion; incoming updates still cannot re-enroll this tombstone.
    runtime.set_group_defaults({'mode':'active','external':True,'auto_add':True})
    bot.groups.on_candidate=AsyncMock()
    await bot.handle_new_message(bot.app, telegram(11,date=int(time.time())+1))
    assert not inbox.message(database,invitation.policy.key,'11')
    assert not (await page(api))['groups']
    bot.groups.on_candidate.assert_not_awaited()
    assert not group_turns(chat_id='201')


async def test_restore_requires_explicit_current_version_and_keeps_settings(api,enabled,database):
    before=(await page(api))['groups'][0]
    with database:
        database.execute("INSERT INTO group_boundaries VALUES('-10','3',5678)")
    removed=(await api.delete('-10',params={'expected_version':before['version']})).json()['version']
    # Neither stale editing nor ordinary add nor a topic-level resume can undo removal.
    for version in (before['version'],0,removed):
        assert (await api.put('-10',json={'expected_version':version,'options':before['options']})).status_code==409
    assert (await api.post('-10/topics/3/resume',json={'expected_version':removed})).status_code==409
    assert (await api.post('-10/restore',json={'expected_version':before['version']})).status_code==409
    assert not (await page(api))['groups']
    restored=await api.post('-10/restore',json={'expected_version':removed})
    assert restored.status_code==200 and restored.json()['version']==removed+1
    after=(await page(api))['groups'][0]
    assert after['options']==before['options']
    assert after['topics'][0]['boundary']==5678
    assert policy_for(enabled.key).muted
    assert not (await page(api))['removed_groups']
    assert (await api.delete('-10',params={'expected_version':before['version']})).status_code==409
    assert (await page(api))['groups'][0]['version']==removed+1


async def test_remove_stale_and_private_targets_are_rejected(api,enabled,database):
    version=(await page(api))['groups'][0]['version']
    assert (await api.delete('-10',params={'expected_version':version+1})).status_code==409
    assert policy_for(enabled.key).active
    db.ensure_chat_exists('201','private')
    assert (await api.delete('201',params={'expected_version':0})).status_code==404
    assert (await api.delete('-999',params={'expected_version':0})).status_code==404
    assert (await api.delete('-10')).status_code==422
    assert (await api.post('-999/restore',json={'expected_version':0})).status_code==404


@pytest.mark.parametrize('mode',['active','shadow'])
async def test_remove_during_liquid_cancels_pending(api, bot, database, enabled, mode, runtime, telegram):
    runtime.set_group_defaults({'mode':mode,'external':True})
    gate=asyncio.Event()
    async def delayed(*_):
        gate.set();await asyncio.Event().wait()
    bot.groups.decide=delayed
    await bot.groups.resolve(bot.app,telegram())
    await asyncio.wait_for(gate.wait(),2)
    task=bot.groups.decisions.running[enabled.key]
    before=(await page(api))['groups'][0]
    assert (await api.delete('-10',params={'expected_version':before['version']})).status_code==200
    bot.groups.reconcile()
    await asyncio.gather(task,return_exceptions=True)
    assert task.cancelled() and not bot.groups.decisions.queues and not bot.groups.notices.routes
    assert not bot.groups.stores.shadow
    await bot.groups.close()


async def test_group_remove_and_restore_obey_observatory_auth(enabled,database,monkeypatch):
    from config import settings
    from Mila_observatory.server import create_app
    monkeypatch.setattr(settings,'OBSERVATORY_USERNAME','test-admin')
    monkeypatch.setattr(settings,'OBSERVATORY_PASSWORD','synthetic-password')
    transport=httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport,base_url='http://test') as client:
        assert (await client.delete('/api/groups/-10',params={'expected_version':1})).status_code==401
        assert (await client.post('/api/groups/-10/restore',json={'expected_version':1})).status_code==401
        removed=await client.delete('/api/groups/-10',params={'expected_version':1},auth=('test-admin','synthetic-password'))
        assert removed.status_code==200
        version=removed.json()['version']
        restored=await client.post('/api/groups/-10/restore',json={'expected_version':version},auth=('test-admin','synthetic-password'))
        assert restored.status_code==200


async def test_old_discovery_cannot_survive_manual_remove_restore(api,runtime,database,bot,telegram):
    runtime.set_group_defaults({'mode':'active','external':True,'auto_add':True})
    started,finish=asyncio.Event(),asyncio.Event()
    async def lookup(**kwargs):
        started.set();await finish.wait();return bot.app.getSupergroup.return_value
    bot.app.getSupergroup.side_effect=lookup
    bot.groups.on_candidate=AsyncMock()
    task=asyncio.create_task(bot.groups.resolve(bot.app,telegram(7,date=int(time.time())+1)))
    await asyncio.wait_for(started.wait(),2)
    opts=dict((await page(api))['template'],topics=['3'])
    assert (await api.put('-10',json={'options':opts,'expected_version':0})).is_success
    removed=await api.delete('-10',params={'expected_version':1})
    assert removed.is_success
    assert (await api.post('-10/restore',json={'expected_version':removed.json()['version']})).is_success
    finish.set();await task
    assert not database.execute('SELECT 1 FROM group_inbox').fetchone()
    bot.groups.on_candidate.assert_not_awaited()
    # A genuinely new update still reaches the restored normal route.
    await bot.groups.resolve(bot.app,telegram(8,date=int(time.time())+2))
    assert database.execute('SELECT count(*) FROM group_inbox').fetchone()[0]==1
    bot.groups.on_candidate.assert_awaited_once()


async def test_preexisting_disabled_group_stays_disabled_after_restore(api,database):
    from core.groups.policy import GroupOptions,configure_group
    configure_group('-20',GroupOptions(mode='off',topics=['0'],initiative=False))
    before=(await page(api))['groups'][0]
    removed=await api.delete('-20',params={'expected_version':before['version']})
    restored=await api.post('-20/restore',json={'expected_version':removed.json()['version']})
    assert restored.is_success
    after=(await page(api))['groups'][0]
    assert after['options']==before['options'] and after['options']['mode']=='off'


def test_removal_fields_migrate_legacy_rows_without_resetting_them(database):
    from core.groups.policy import GroupOptions,configure_group,read_options
    from core.groups.schema import init_groups
    options=GroupOptions(mode='off',topics=['0'],initiative=False)
    configure_group('-20',options)
    # Synthetic legacy schema: the previous release had neither removal column.
    with database:
        database.execute('ALTER TABLE group_access DROP COLUMN removed_mode')
        database.execute('ALTER TABLE group_access DROP COLUMN removed_at')
    init_groups(database)
    row=database.execute("SELECT * FROM group_access WHERE chat_id='-20'").fetchone()
    assert row['removed_at'] is None and row['removed_mode'] is None and row['version']==1
    assert read_options(row)==options
    # Repeat initialization and verify old records are not marked as removed.
    init_groups(database)
    row=database.execute("SELECT * FROM group_access WHERE chat_id='-20'").fetchone()
    assert row['removed_at'] is None and read_options(row)==options
