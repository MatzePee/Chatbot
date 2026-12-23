import time

import pytest

from app import db, guardrails, openrouter, poller


@pytest.mark.parametrize("text", [
    "## Journal\n- Jetzt: Donnerstag\n- Fan: schreibt Englisch",
    "# Journal\n\n## Core Facts\n- Name: Sally",
    "**Core Facts**\n- Name: Sally",
    "<msg id=\"20\"/>",
    "<msg id=\"11\"/>\n<msg id=\"12\"/>",
    "<<<MODE_COMMAND>>>\n<<<CHAT_SUMMARY>>>\n- Fan: example\n<<<END_CHAT_SUMMARY>>>",
    "```",
    "index.tsx**:\n```tsx\nimport React from 'react';\n```",
    "/* Renders a document. */\nfunction renderDocument(document) {\nreturn document;\n}",
    "export default App;",
    "<View><Text>Hello!</Text></View>",
    "<answers><answer>Hey there!</answer></answers>",
    "<analysis>Internal reasoning</analysis>",
    "# DO NOT IGNORE\n- You are Sally.",
    "</｜DSML｜ invoke>",
    "Was du ueber diesen Fan weisst:\n- Sprache: Englisch",
    '{"response": "Hello"}',
])
def test_model_artifacts_are_blocked_before_queueing(text):
    assert guardrails.finds_model_artifacts(text)
    cleaned, note = guardrails.check_outgoing(text)
    assert cleaned == text
    assert "Rohausgabe des Modells" in note


@pytest.mark.parametrize("text", [
    "Ich denk gerade an dich <3",
    "That sounds lovely! 😍",
    "I bought a journal yesterday, do you have one too?",
    "React sounds interesting, tell me more!",
    "Was meinst du?\nIch bin neugierig. 😘",
])
def test_normal_chat_is_allowed(text):
    assert not guardrails.finds_model_artifacts(text)
    assert guardrails.check_outgoing(text) == (text, None)


@pytest.mark.parametrize("manual", [False, True])
def test_existing_bad_draft_blocked_at_send(monkeypatch, manual):
    db.upsert_chat("fan", handle="fan")
    db.set_setting("draft_recheck_enabled", False)
    draft_id = db.create_draft(
        user_uuid="fan", generated_text="<msg id=\"20\"/>",
        edited_text="<msg id=\"20\"/>", status="pending",
        auto_send=1, scheduled_send_at=time.time() - 1,
    )
    monkeypatch.setattr(poller.fanvue, "send_message",
                        lambda *args, **kwargs: pytest.fail("Unsafe text reached Fanvue"))
    if manual:
        assert not poller.send_draft_now(draft_id)
    else:
        monkeypatch.setattr(poller.fanvue, "is_connected", lambda: True)
        monkeypatch.setattr(poller, "_within_active_hours", lambda: True)
        monkeypatch.setattr(poller.time, "sleep", lambda seconds: None)
        poller.send_due_cycle()
    draft = db.get_draft(draft_id)
    assert draft["status"] == "pending"
    assert draft["auto_send"] == 0
    assert draft["scheduled_send_at"] is None
    assert poller._is_broken(draft)


def test_bad_own_history_is_not_reused_in_prompt():
    history = [
        {"sender": {"uuid": "fan"}, "text": "Can you tell me what <msg id=\"20\"/> means?"},
        {"sender": {"uuid": "creator"}, "text": "<msg id=\"20\"/>"},
        {"sender": {"uuid": "creator"}, "text": "Hey there <3"},
    ]
    messages = openrouter.build_messages("Persona", history, "creator")
    assert messages[1:] == [
        {"role": "user", "content": history[0]["text"]},
        {"role": "assistant", "content": history[2]["text"]},
    ]
