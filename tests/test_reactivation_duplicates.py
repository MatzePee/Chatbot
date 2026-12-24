import json

import pytest

from app import db, diagnostic_log, poller


@pytest.fixture
def history(monkeypatch):
    db.upsert_chat("fan", handle="handle")
    db.update_chat("fan", last_inbound_at=100, last_inbound_uuid="first")
    messages = [
        {"uuid": "first", "sender": {"uuid": "fan"}, "text": "Private question", "sentAt": 100},
        {"uuid": "reply", "sender": {"uuid": "creator"}, "text": "Private previous answer", "sentAt": 101},
    ]
    monkeypatch.setattr(poller, "_me_uuid", lambda: "creator")
    monkeypatch.setattr(poller, "_effective_mode", lambda chat: "auto")
    monkeypatch.setattr(poller.openrouter, "resolve_model", lambda *args, **kwargs: ("test-model", ""))
    monkeypatch.setattr(poller.fanvue, "list_messages",
                        lambda *args, **kwargs: {"data": list(reversed(messages))})
    monkeypatch.setattr(poller.fanvue, "send_message", lambda *args, **kwargs: pytest.fail("unexpected send"))
    return messages


def test_duplicate_reactivation_retries_once_then_holds_for_edit(history, monkeypatch):
    diagnostic_log.configure(True, 1)
    calls = []

    def generate(*args, **kwargs):
        calls.append(kwargs["final_note"])
        return "  PRIVATE   previous answer "

    monkeypatch.setattr(poller, "_generate", generate)
    poller._create_reactivation_draft(db.get_chat("fan"), "creator", "")
    draft = db.get_open_draft("fan")
    assert len(calls) == 2 and calls[0] != calls[1]
    assert draft["auto_send"] == 0 and draft["scheduled_send_at"] is None
    assert poller.requires_manual_intervention(draft)
    assert not poller.send_draft_now(draft["id"])
    assert db.get_draft(draft["id"])["status"] == "pending"
    entries = [json.loads(line) for line in diagnostic_log.lines()]
    assert [e["action"] for e in entries if e["event"] == "autochat.reactivation.duplicate"] == [
        "retry", "hold"]
    assert "private" not in "".join(diagnostic_log.lines()).lower()
    sent = []
    monkeypatch.setattr(poller.fanvue, "send_message", lambda user, text, **kwargs: sent.append(text) or {})
    assert poller.send_draft_now(draft["id"], "A different greeting")
    assert sent == ["A different greeting"]


def test_retry_can_schedule_fresh_message_and_ignores_fan_text(history, monkeypatch):
    outputs = iter(["Private previous answer", "Private question"])
    monkeypatch.setattr(poller, "_generate", lambda *args, **kwargs: next(outputs))
    poller._create_reactivation_draft(db.get_chat("fan"), "creator", "")
    draft = db.get_open_draft("fan")
    assert draft["edited_text"] == "Private question"
    assert draft["auto_send"] == 1 and draft["scheduled_send_at"]


def test_already_scheduled_duplicate_blocked_against_last_edited_send(history):
    db.create_draft(user_uuid="fan", status="sent", generated_text="Original",
                    edited_text="Actual sent text", sent_at=101, inbound_uuid="first")
    draft_id = db.create_draft(user_uuid="fan", incoming_text=poller._REACTIVATION_MARK,
                               generated_text="Actual sent text", auto_send=1, scheduled_send_at=102)
    assert db.claim_due_auto_draft(draft_id, 103)
    assert not poller._send_draft(draft_id)
    draft = db.get_draft(draft_id)
    assert draft["status"] == "pending" and draft["auto_send"] == 0
    assert poller.requires_manual_intervention(draft)


def test_missing_history_uses_last_sent_text_for_this_fan_only(history, monkeypatch):
    history.clear()
    db.create_draft(user_uuid="fan", status="sent", generated_text="Old reply", sent_at=100)
    db.create_draft(user_uuid="other", status="sent", generated_text="Fresh greeting", sent_at=200)
    outputs = iter(["Old reply", "Fresh greeting"])
    monkeypatch.setattr(poller, "_generate", lambda *args, **kwargs: next(outputs))
    poller._create_reactivation_draft(db.get_chat("fan"), "creator", "")
    draft = db.get_open_draft("fan")
    assert draft["edited_text"] == "Fresh greeting" and draft["auto_send"] == 1


def test_legacy_retry_matches_only_same_inbound(history, monkeypatch):
    db.create_draft(user_uuid="fan", status="sent", generated_text="Same reply",
                    sent_at=101, inbound_uuid="first")
    draft_id = db.create_draft(user_uuid="fan", incoming_text="Question", generated_text="Same reply",
                               inbound_uuid="first", regen_count=1)
    monkeypatch.setattr(poller, "_fetch_history", lambda user: history)
    assert not poller.send_draft_now(draft_id)
    assert poller.requires_manual_intervention(db.get_draft(draft_id))
    different = db.create_draft(user_uuid="fan", incoming_text="Different question",
                                generated_text="Same reply", inbound_uuid="second", regen_count=1)
    assert not poller._duplicate_before_send(db.get_draft(different), "Same reply")


@pytest.mark.parametrize("manual", [True, False])
def test_regeneration_preserves_reactivation_and_schedule(history, monkeypatch, manual):
    prompts = []

    def generate(prompt, *args, **kwargs):
        prompts.append(prompt)
        return "A fresh opener" if len(prompts) == 1 else "Checking in again"

    monkeypatch.setattr(poller, "_generate", generate)
    poller._create_reactivation_draft(db.get_chat("fan"), "creator", "", manual=manual)
    draft = db.get_open_draft("fan")
    assert poller._regenerate_from_history(draft, history, "test")
    result = db.get_draft(draft["id"])
    assert all("RE-ENGAGEMENT" in prompt for prompt in prompts)
    assert poller._is_reactivation(result) and result["inbound_uuid"] == "first"
    assert result["edited_text"] == "Checking in again"
    assert result["auto_send"] == draft["auto_send"] == int(not manual)
    assert result["scheduled_send_at"] == draft["scheduled_send_at"]
    assert result["guardrail_note"] == draft["guardrail_note"]


def test_fan_reply_cancels_reactivation_instead_of_regenerating(history, monkeypatch):
    draft_id = db.create_draft(user_uuid="fan", incoming_text=poller._REACTIVATION_MARK,
                               inbound_uuid="first", generated_text="Hello", auto_send=1)
    history.append({"uuid": "later", "sender": {"uuid": "fan"}, "text": "Hello again"})
    monkeypatch.setattr(poller, "_generate", lambda *args, **kwargs: pytest.fail("unexpected generation"))
    assert not poller._regenerate_from_history(db.get_draft(draft_id), history, "test")
    assert db.get_draft(draft_id)["status"] == "rejected"
    assert db.get_chat("fan")["last_inbound_uuid"] == "first"
