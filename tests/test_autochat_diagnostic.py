import json

from app import db, diagnostic_log, poller


def test_autochat_logs_message_roles_and_draft_without_chat_content(monkeypatch):
    diagnostic_log.configure(True, 1)
    db.upsert_chat('fan', handle='private-handle')
    monkeypatch.setattr(poller.memory, 'maybe_auto_backfill', lambda *args: None)
    monkeypatch.setattr(poller, '_generate', lambda *args, **kwargs: 'private-reply')
    monkeypatch.setattr(poller.openrouter, 'resolve_model', lambda *args, **kwargs: ('test-model', ''))
    history = [{
        'uuid': 'welcome-1', 'sender': {'uuid': 'creator'}, 'type': 'MESSAGE',
        'text': 'private-welcome', 'sentAt': 123, 'isAutomated': True,
    }]
    monkeypatch.setattr(poller.fanvue, 'list_messages', lambda *args, **kwargs: {'data': history})

    poller._process_chat('fan', 'private-handle', '', 'creator')
    assert db.get_open_draft('fan') is None
    history[0]['sender'] = {'uuid': 'automation'}
    poller._process_chat('fan', 'private-handle', '', 'creator')

    draft = db.get_open_draft('fan')
    entries = [json.loads(line) for line in diagnostic_log.lines()]
    observations = [entry for entry in entries if entry['event'] == 'autochat.history']
    assert [entry['decision'] for entry in observations] == ['own_message', 'new_inbound']
    assert observations[0]['messages'][0]['assigned_role'] == 'assistant'
    observed = observations[1]['messages'][0]
    assert observed['assigned_role'] == 'user'
    assert not observed['sender_is_fan'] and not observed['sender_is_creator']
    assert observed['automation_flags'] == {'isAutomated': True}
    assert observed['sent_at'] == 123
    created = next(entry for entry in entries if entry['event'] == 'autochat.draft.created')
    assert created['draft_id'] == draft['id'] and created['inbound_uuid'] == 'welcome-1'
    assert created['source'] == 'reply'
    assert 'private-' not in ''.join(diagnostic_log.lines())


def test_autochat_logs_reactivation_creation_and_send(monkeypatch):
    diagnostic_log.configure(True, 1)
    db.upsert_chat('fan', handle='private-handle')
    db.update_chat('fan', last_inbound_at=123, last_inbound_uuid='old-message')
    monkeypatch.setattr(poller, '_generate', lambda *args, **kwargs: 'private-reactivation')
    monkeypatch.setattr(poller.openrouter, 'resolve_model', lambda *args, **kwargs: ('test-model', ''))
    monkeypatch.setattr(poller.fanvue, 'list_messages', lambda *args, **kwargs: {'data': [{
        'uuid': 'old-message', 'sender': {'uuid': 'fan'}, 'text': 'private-chat', 'sentAt': 123,
    }]})
    monkeypatch.setattr(poller.fanvue, 'send_message', lambda *args, **kwargs: {'messageUuid': 'sent-1'})

    poller._create_reactivation_draft(db.get_chat('fan'), 'creator', '', manual=True)
    draft = db.get_open_draft('fan')
    assert poller.send_draft_now(draft['id'])

    entries = [json.loads(line) for line in diagnostic_log.lines()]
    history = next(entry for entry in entries if entry['event'] == 'autochat.history')
    assert history['source'] == 'reactivation' and history['last_inbound_at'] == 123
    created = next(entry for entry in entries if entry['event'] == 'autochat.draft.created')
    assert created['source'] == 'reactivation' and created['manual']
    claimed = next(entry for entry in entries if entry['event'] == 'autochat.send.claimed')
    assert claimed['source'] == 'manual'
    sent = next(entry for entry in entries if entry['event'] == 'autochat.send.confirmed')
    assert sent['draft_id'] == draft['id'] and sent['sent_message_uuid'] == 'sent-1'
    assert 'private-' not in ''.join(diagnostic_log.lines())
