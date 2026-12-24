"""Hintergrund-Worker.

Zwei Aufgaben in einem Thread-Loop:
1. poll_cycle(): neue eingehende Nachrichten finden und Antwort-Entwuerfe erzeugen.
2. send_due_cycle(): faellige Auto-Drafts senden (mit menschenaehnlicher Verzoegerung).

Der Loop laeuft immer; ob tatsaechlich gearbeitet wird, haengt am Master-Schalter
(setting 'bot_running') und den aktiven Zeiten.
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
from datetime import datetime
from typing import Any

from . import (db, diagnostic_log, fanvue, fanvue_comments, guardrails, memory, namefilter, notify, openrouter,
               ppv_engine, updater)

from dataclasses import dataclass, field
from .character_state import CharacterLocal, CharacterDict
from .character_tasks import CharacterThread


@dataclass
class WorkerState:
    thread: threading.Thread | None = None
    watchdog: threading.Thread | None = None
    comments: threading.Thread | None = None
    stop: threading.Event = field(default_factory=threading.Event)
    lock: Any = field(default_factory=threading.RLock)


_workers = CharacterLocal(WorkerState)
_worker_state = _workers.get
_status = CharacterDict({"last_poll": None, "last_error": None, "cycles": 0})


# ---------------------------------------------------------------- Hilfsfunktionen
def status() -> dict[str, Any]:
    st = dict(_status)
    st["alive"] = bool(_worker_state().thread and _worker_state().thread.is_alive())
    last = st.get("last_poll")
    st["stale_seconds"] = (time.time() - last) if last else None
    return st


def _within_active_hours() -> bool:
    if not db.get_setting("active_hours_enabled", False):
        return True
    start = int(db.get_setting("active_hour_start", 8))
    end = int(db.get_setting("active_hour_end", 23))
    hour = datetime.now().hour
    if start <= end:
        return start <= hour < end
    # ueber Mitternacht (z.B. 22 -> 6)
    return hour >= start or hour < end


def _effective_mode(chat: Any) -> str:
    from . import preview
    if preview.enabled():
        return "approval"
    if chat and chat["mode_override"] in ("approval", "auto"):
        return chat["mode_override"]
    return db.get_setting("mode", "approval")


def _me_uuid() -> str:
    """Eigene Konto-Kennung. Holt sie nach, falls sie fehlt - ohne sie kann der
    Bot eigene Nachrichten nicht von Fan-Nachrichten unterscheiden."""
    try:
        return fanvue.account_uuid()
    except Exception:  # noqa: BLE001
        tokens = db.get_tokens()
        return (tokens["account_uuid"] if tokens else "") or ""


_UNSET = object()


def _record_chat_history(user_uuid: str, me_uuid: str, messages: list,
                         source: str, **details: Any) -> None:
    """Record message metadata and the roles AutoChat actually assigns."""
    entries = []
    for msg in messages:
        sender = msg.get("sender") or {}
        sender_uuid = sender.get("uuid", "")
        message_type = msg.get("type")
        try:
            sent_at = memory._msg_epoch(msg)
        except (ValueError, TypeError, OverflowError, OSError):
            sent_at = None
        entries.append({
            "message_uuid": msg.get("uuid"),
            "sender_uuid": sender_uuid,
            "sender_is_fan": bool(sender_uuid and sender_uuid == user_uuid),
            "sender_is_creator": bool(sender_uuid and sender_uuid == me_uuid),
            "assigned_role": "assistant" if sender_uuid == me_uuid else "user",
            "type": message_type if isinstance(message_type, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,60}", message_type) else None,
            "sent_at": sent_at,
            "sender_fields": sorted(sender),
            "message_fields": sorted(msg),
            "has_text": bool((msg.get("text") or "").strip()),
            "has_media": bool(msg.get("hasMedia")),
            "automation_flags": {key: value for key, value in msg.items()
                                 if isinstance(value, bool) and any(
                                     part in key.lower() for part in
                                     ("automat", "welcome", "mass", "broadcast", "system", "creator"))},
        })
    diagnostic_log.record("autochat.history", source=source, user_uuid=user_uuid,
                          account_uuid=me_uuid or None, messages=entries, **details)


# ------------------------------------------------------------------ Kernlogik
def poll_cycle(custom_list_id=_UNSET) -> None:
    """Ein Durchlauf: unbeantwortete Chats einer Gruppe holen und Drafts erzeugen.
    custom_list_id=_UNSET -> Prio-1-Liste aus den Einstellungen; sonst die uebergebene."""
    if not fanvue.is_connected():
        return
    from . import preview
    filter_ = "" if preview.enabled() else db.get_setting("chat_filter", "unread")
    if custom_list_id is _UNSET:
        custom_list_id = db.get_setting("chat_custom_list_id", "")
    max_chats = int(db.get_setting("max_chats_per_cycle", 10))
    me_uuid = _me_uuid()

    result = fanvue.list_chats(filter_=filter_, size=min(max_chats, 50),
                               custom_list_id=custom_list_id)
    chats = result.get("data", [])
    for entry in chats[:max_chats]:
        user = entry.get("user", {})
        user_uuid = user.get("uuid")
        if not user_uuid:
            continue
        handle = user.get("handle", "")
        display_name = user.get("displayName", "")
        db.upsert_chat(user_uuid, handle, display_name)
        try:
            _process_chat(user_uuid, handle, display_name, me_uuid)
        except fanvue.FanvueError as exc:
            db.log("error", "poll", f"Chat {handle or user_uuid} fehlgeschlagen", str(exc))
        # kleine Pause zwischen Chats, freundlich zur API
        time.sleep(0.4)


def _check_alert_keywords(user_uuid: str, handle: str, display_name: str,
                          last_msg: dict, chat) -> None:
    """Meldet eine eingehende Fan-Nachricht per Telegram, wenn sie eines der
    frei konfigurierten Stichwoerter enthaelt (AI, KI, Fake, Scam, Betrug ...).

    Reine Information - der Bot antwortet ganz normal weiter.

    Gemeldet wird jede Nachricht genau einmal: last_alert_uuid haelt fest, bis
    wohin gemeldet wurde. Ein eigener Merker, weil last_inbound_uuid schon
    gesetzt sein kann, bevor wir hier ankommen.
    """
    from . import preview
    if preview.enabled():
        return
    if not db.get_setting("alert_keywords_enabled", True):
        return
    msg_uuid = last_msg.get("uuid") or ""
    if chat is not None and (chat["last_alert_uuid"] or "") == msg_uuid:
        return
    text = (last_msg.get("text") or "").strip()
    try:
        treffer = guardrails.find_alert_keywords(text)
        if treffer:
            notify.notify_keyword_hit(
                handle, display_name or handle or user_uuid, treffer, text)
    except Exception as exc:  # noqa: BLE001
        # Ein Fehler beim Melden darf die Antwort des Bots niemals verhindern
        db.log("warn", "notify", f"Stichwort-Pruefung fehlgeschlagen: {exc}", text[:200])
    if msg_uuid:
        db.update_chat(user_uuid, last_alert_uuid=msg_uuid)


def _process_chat(user_uuid: str, handle: str, display_name: str, me_uuid: str) -> None:
    chat = db.get_chat(user_uuid)
    if chat and not chat["bot_enabled"]:
        # Bot aus: trotzdem auf Stichwoerter schauen. Gerade Chats, die man
        # abgeschaltet hat, sind die, in denen ein Betrugsvorwurf faellt.
        if db.get_setting("alert_keywords_enabled", True):
            try:
                res = fanvue.list_messages(user_uuid, size=5, mark_as_read=False)
                msgs = res.get("data", [])
                if msgs and (msgs[0].get("sender") or {}).get("uuid", "") != me_uuid:
                    _check_alert_keywords(user_uuid, handle, display_name, msgs[0], chat)
            except Exception:  # noqa: BLE001
                pass
        return
    # Offener Draft? Normalerweise nicht doppelt generieren. Ausnahme: eine noch nicht
    # gesendete, geplante REAKTIVIERUNG wird verworfen, sobald der Fan selbst schreibt
    # (dann antworten wir stattdessen normal auf seine neue Nachricht).
    open_draft = db.get_open_draft(user_uuid)
    reactivation_to_cancel = None
    if open_draft is not None:
        if _is_reactivation(open_draft):
            reactivation_to_cancel = open_draft
        else:
            return

    # Cooldown gegen zu haeufiges Antworten
    cooldown = int(db.get_setting("reply_cooldown_seconds", 120))
    last = db.last_sent_at(user_uuid)
    if last and (time.time() - last) < cooldown:
        return

    history_n = int(db.get_setting("history_messages", 15))
    msg_result = fanvue.list_messages(user_uuid, size=max(history_n, 5), mark_as_read=False)
    messages = msg_result.get("data", [])
    if not messages:
        _record_chat_history(user_uuid, me_uuid, [], "poll", decision="empty_history")
        return

    # API liefert neueste zuerst -> chronologisch drehen
    messages_chrono = list(reversed(messages))
    # Verlauf lokal mitschreiben (Grundlage fuer das Gedaechtnis). Passiert VOR
    # allen Abbruchbedingungen: auch ein Chat, in dem gerade nicht geantwortet
    # wird, soll spaeter verdichtet werden koennen.
    memory.store_history(user_uuid, messages_chrono, me_uuid)
    last_msg = messages_chrono[-1]
    last_sender = (last_msg.get("sender") or {}).get("uuid", "")

    # Nur antworten, wenn die letzte Nachricht vom Fan kam
    if last_sender == me_uuid:
        _record_chat_history(user_uuid, me_uuid, messages_chrono, "poll", decision="own_message")
        return
    last_uuid = last_msg.get("uuid")
    # Stichwort-Alarm VOR dem Verarbeitet-Abbruch: die Meldung soll auch dann
    # rausgehen, wenn zu dieser Nachricht schon geantwortet wurde.
    _check_alert_keywords(user_uuid, handle, display_name, last_msg, chat)
    if chat and chat["last_inbound_uuid"] == last_uuid:
        _record_chat_history(user_uuid, me_uuid, messages_chrono, "poll", decision="already_processed")
        return  # schon verarbeitet

    _record_chat_history(user_uuid, me_uuid, messages_chrono, "poll", decision="new_inbound",
                         previous_inbound_uuid=chat["last_inbound_uuid"] if chat else None,
                         pending_reactivation_id=reactivation_to_cancel["id"] if reactivation_to_cancel else None)
    # Ab hier steht fest: eine noch nicht verarbeitete Fan-Nachricht liegt vor.
    # Genau das ist der Zaehler, an dem die Verdichtung faellig wird.
    memory.mark_dirty(user_uuid)

    # Fehlt der alte Verlauf dieses Fans noch im Gedaechtnis? Dann jetzt
    # einreihen - genau einmal je Fan. Der Aufruf kehrt sofort zurueck (er
    # schaut nur in ein Feld der ohnehin geladenen Chat-Zeile), das Einlesen
    # selbst laeuft im Hintergrund. Die Antwort auf DIESE Nachricht wartet also
    # nicht darauf; der Verlauf wirkt ab der uebernaechsten.
    from . import preview
    if not preview.enabled():
        memory.maybe_auto_backfill(user_uuid, display_name or handle or "")

    # Neue Fan-Nachricht liegt vor -> eine noch eingeplante Reaktivierung verwerfen,
    # damit nicht kurz danach doch noch ein "wo bist du?" rausgeht.
    if reactivation_to_cancel is not None:
        db.update_draft(reactivation_to_cancel["id"], status="rejected",
                        error="Fan hat zwischenzeitlich geantwortet")
        diagnostic_log.record("autochat.reactivation.cancelled", user_uuid=user_uuid,
                              draft_id=reactivation_to_cancel["id"], inbound_uuid=last_uuid,
                              source="poll")
        db.log("info", "generate",
               f"Reaktivierung verworfen (Fan wieder aktiv) für {handle or user_uuid}", "")

    incoming_text = (last_msg.get("text") or "").strip()
    has_photo = (bool(last_msg.get("hasMedia")) and last_msg.get("mediaType") == "image"
                 and last_sender != me_uuid)
    # Trinkgeld? Fanvue markiert Tips mit type == "TIP" (Betrag in pricing.USD.price, Cent).
    # ALLE seit der letzten Verarbeitung neu hinzugekommenen Fan-Nachrichten
    # ansehen, nicht nur die letzte: wer erst ein Trinkgeld schickt und dann noch
    # etwas schreibt, bekam bisher gar keinen Dank - der Tip war dann nicht mehr
    # die letzte Nachricht. Genau das ist der Grund, warum der Dank "manchmal
    # ausbleibt". Mehrere Tips in einem Schwung werden zusammengezaehlt.
    neue_nachrichten = messages_chrono
    if chat and chat["last_inbound_uuid"]:
        for i, m in enumerate(messages_chrono):
            if m.get("uuid") == chat["last_inbound_uuid"]:
                neue_nachrichten = messages_chrono[i + 1:]
                break
    tips = [m for m in neue_nachrichten
            if str(m.get("type") or "").upper() == "TIP"
            and (m.get("sender") or {}).get("uuid", "") != me_uuid]
    is_tip = bool(tips)
    tip_cents = 0
    for m in tips:
        try:
            tip_cents += int(((m.get("pricing") or {}).get("USD") or {}).get("price") or 0)
        except (TypeError, ValueError):
            pass
    # Zeitstempel der letzten Fan-Nachricht (fuer die proaktive Reaktivierung)
    db.update_chat(user_uuid, last_inbound_at=time.time())
    # Der Fan ist wieder da: die Serie unbeantworteter Anschreiben ist beendet.
    # Ohne dieses Zuruecksetzen bliebe er nach drei Versuchen fuer immer gesperrt.
    db.reset_reactivation_streak(user_uuid)

    # Eskalations-Check auf die eingehende Nachricht
    escalation = guardrails.incoming_needs_escalation(incoming_text)

    # Persona bestimmen (globaler oder Chat-spezifischer System-Prompt)
    system_prompt = db.get_setting("system_prompt", "")
    fan_notes = ""
    if chat:
        if chat["persona_override"]:
            system_prompt = chat["persona_override"]
        fan_notes = chat["notes"] or ""
    # Verdichtetes Gespraechsgedaechtnis. Getrennt von den Handnotizen oben:
    # `chats.notes` gehoert dem Creator, hier steht, was die Automatik gelernt hat.
    fan_memory = _fan_memory(user_uuid)

    # Anti-AI: verbotene Woerter aus der letzten eigenen Nachricht bestimmen
    banned: list[str] = []
    if db.get_setting("anti_ai_enabled", True):
        last_out = ""
        for m in reversed(messages_chrono):
            if (m.get("sender") or {}).get("uuid", "") == me_uuid:
                last_out = m.get("text") or ""
                break
        banned = namefilter.extract_banned(last_out, display_name or handle)

    # --- Eingehendes Fan-Bild analysieren (einmal) ---
    # Ergebnis fliesst sowohl in die PPV-Entscheidung (explizites Bild = Kaufsignal)
    # als auch in die normale Chat-Antwort (Bild beschreiben / vorsichtig bei Frau).
    img_analysis: dict[str, Any] | None = None
    if has_photo and db.get_setting("incoming_image_enabled", True):
        img_analysis = openrouter.analyze_incoming_image(fanvue.message_image_url(last_msg))
    explicit_image = bool(img_analysis and (img_analysis.get("nude") or img_analysis.get("penis")))

    # --- Trinkgeld: sich bedanken (kein PPV, kein Verkauf) ---
    tip_media: list[str] = []
    tip_note = ""          # kommt ganz ans Ende des System-Prompts, siehe _generate
    if is_tip and db.get_setting("tip_thanks_enabled", True):
        thanks = db.get_setting("tip_thanks_prompt", "")
        amount = f" von ${tip_cents/100:.2f}" if tip_cents else ""
        # Optionales Dankeschoen-Bild. GRATIS-Anhang, kein PPV - wer gerade
        # Trinkgeld gegeben hat, bekommt kein Angebot zurueck.
        ordner = (db.get_setting("tip_thanks_folder", "") or "").strip()
        if ordner:
            tip_media = _reactivation_media(ordner, user_uuid, zweck="Trinkgeld-Dank")
        mehrfach = (f" ({len(tips)} Trinkgelder auf einmal)" if len(tips) > 1 else "")
        system_prompt = system_prompt + (
            f"\n\nWICHTIG: Der Fan hat dir gerade ein TRINKGELD{amount}{mehrfach} geschickt. "
            f"Bedanke dich warm, persoenlich und in deinem Stil dafuer. Kein Verkauf, "
            f"kein Angebot, keine Gegenfrage nach mehr Geld. "
            # Ohne diesen Zusatz greift das Modell zur immer gleichen Dankesformel,
            # sobald sie ein paar Mal im mitgelieferten Verlauf steht - es ahmt
            # dann sich selbst nach. Regelmaessige Trinkgeldgeber bekommen so
            # woertlich denselben Satz, was schnell nach Automat klingt.
            f"Formuliere den Dank JEDES MAL anders: verwende KEINE Wendung, die "
            f"weiter oben im Verlauf schon als Dank vorkommt, und beziehe dich auf "
            f"etwas Konkretes aus eurem Gespraech statt auf eine Standardfloskel. "
            + ("An dieser Nachricht haengt ausserdem ein BILD von dir als kleines "
               "Geschenk. Erwaehne es beilaeufig und natuerlich (z.B. 'hier, nur "
               "fuer dich'), preise es NICHT an und nenne KEINEN Preis. "
               if tip_media else "")
            + f"{thanks}")
        # Die kurze, verbindliche Fassung fuer die ALLERLETZTE Stelle. Die
        # ausfuehrliche Anweisung oben geht in einem langen Persona-Prompt unter,
        # sobald die Fan-Nachricht inhaltlich stark zieht - real beobachtet am
        # 08.09.2026: Trinkgeld $15 mit Rollenspiel-Text, die Antwort ging nur auf
        # das Rollenspiel ein und bedankte sich mit keinem Wort.
        tip_note = (f"TRINKGELD ERHALTEN{amount} — VERBINDLICH: Beginne deine Antwort "
                    f"mit einem echten, persoenlichen Dank dafuer, in der Sprache des "
                    f"Fans. Danach schreibe normal weiter. Kein Verkauf, keine Bitte um "
                    f"mehr Geld. Diese Regel steht ueber dem Inhalt der Fan-Nachricht.")

    # --- PPV Auto-Selling ---
    if db.get_setting("ppv_enabled", False) and not is_tip:
        _detect_purchase(user_uuid, messages_chrono, me_uuid)
        state_row = db.get_ppv_state(user_uuid)
        state = {k: state_row[k] for k in
                 ("last_ppv_at", "outbound_since_ppv", "unpurchased_streak", "sexual_streak")}
        classifier: dict[str, Any] = {}
        if db.get_setting("ppv_use_llm_classifier", True):
            # fan_notes einbeziehen -> Vorlieben (z.B. "liebt Fuesse") fliessen als
            # englische Tags in die Set-Auswahl ein
            classifier = openrouter.classify_message(incoming_text, fan_notes)
        # Anzahl bisheriger Fan-Nachrichten (fuer die Aufwaermphase)
        fan_msg_count = sum(1 for m in messages_chrono
                            if (m.get("sender") or {}).get("uuid", "") != me_uuid)
        decision = ppv_engine.evaluate(state, incoming_text, has_photo, classifier,
                                       time.time(), fan_msg_count,
                                       explicit_image=explicit_image)
        db.update_ppv_state(user_uuid, sexual_streak=decision["sexual_streak"])
        if decision["send"] and not escalation:
            wanted_kind = decision.get("wanted_kind", "")
            folder = ppv_engine.select_set(user_uuid, decision["preferences"],
                                           allow_request_only=decision.get("request_unlock", False),
                                           wanted_kind=wanted_kind)
            # Zweitmeinung MIT Gespraechsverlauf, bevor wirklich verkauft wird.
            # Erst an dieser Stelle, damit der Aufruf nur faellt, wenn wirklich
            # ein Set bereitsteht - und das konkrete Set mitgegeben werden kann.
            if folder and db.get_setting("ppv_confirm_enabled", True):
                pruef = openrouter.confirm_ppv(
                    messages_chrono, me_uuid, decision.get("reason", ""),
                    set_name=folder["name"], price_cents=folder.get("price_cents", 0))
                # Bei einer Stoerung bewusst KEIN Verkauf: ein Set kann jedem Fan
                # nur einmal angeboten werden, ein verbranntes ist dauerhaft weg.
                if not pruef["ok"] and not (
                        not pruef["geprueft"] and db.get_setting("ppv_confirm_fail_open", False)):
                    db.log("info", "generate",
                           f"PPV abgelehnt durch Zweitmeinung ({handle or user_uuid})",
                           f"{decision.get('reason', '')} → {pruef['grund']}"
                           + ("" if pruef["geprueft"] else " (Prüfung war nicht möglich)"))
                    folder = None          # normal weiterchatten, Set bleibt erhalten

            if folder:
                payload = ppv_engine.build_payload(folder)
                if payload:
                    # Nur als erledigt markieren, wenn wirklich ein Entwurf entstand.
                    # Sonst geht die Nachricht bei einem Timeout dauerhaft verloren.
                    if _create_ppv_draft(user_uuid, handle, display_name, incoming_text,
                                         messages_chrono, me_uuid, system_prompt, fan_notes,
                                         payload, decision, chat, banned, fan_memory):
                        db.update_chat(user_uuid, last_inbound_uuid=last_uuid)
                    else:
                        db.log("warn", "generate",
                               f"PPV-Entwurf für {handle} fehlgeschlagen – "
                               f"nächster Durchlauf versucht es erneut", "")
                    return
                db.log("warn", "generate", f"PPV-Set '{folder['name']}' hat keine Medien", "")
            else:
                db.log("info", "generate",
                       f"PPV getriggert, aber kein Set mehr uebrig fuer {handle or user_uuid}"
                       + (f" (gewuenscht: {wanted_kind})" if wanted_kind else ""),
                       decision["reason"])
                # Ausdruecklicher Wunsch, aber nichts Passendes da: NICHTS anderes
                # anbieten, sondern im Chat ehrlich vertroesten. Sonst bekaeme der
                # Fan auf "schick mir ein Video" ein Bild-Set - genau das soll nicht
                # passieren.
                if wanted_kind:
                    wunsch = "ein Video" if wanted_kind == "video" else "Fotos"
                    hinweis = db.get_setting("ppv_no_match_prompt", "")
                    if hinweis:
                        system_prompt = system_prompt + "\n\n" + hinweis.replace("{wunsch}", wunsch)
        elif decision.get("free_request"):
            # Gratis-Anfrage -> normaler Chat, aber mit Umleit-Instruktion
            system_prompt = system_prompt + "\n\n" + db.get_setting("ppv_freecontent_prompt", "")

    # --- Eingehendes Fan-Bild: im Chat darauf eingehen ---
    # Ein explizites Bild (nackte Frau/Penis) wurde bereits als PPV-Signal behandelt;
    # kam kein PPV zustande, wird hier normal darauf reagiert.
    if img_analysis is not None:
        desc = img_analysis.get("description", "") or "ein Bild"
        if img_analysis.get("woman") and not explicit_image:
            # Angezogene/erkennbare Frau: Bot kann nicht wissen, ob das die Creatorin
            # selbst ist -> vorsichtig/ausweichend antworten.
            system_prompt = system_prompt + "\n\n" + \
                db.get_setting("incoming_image_woman_prompt", "")
            db.log("info", "image",
                   f"Fan-Bild mit Person erkannt ({handle or user_uuid}) -> vorsichtige Antwort",
                   desc)
        else:
            react = db.get_setting("incoming_image_react_prompt", "")
            system_prompt = system_prompt + "\n\n" + react.replace("{beschreibung}", desc)
            db.log("info", "image", f"Fan-Bild analysiert ({handle or user_uuid})", desc)

    # Generieren (mit Anti-AI-Regeln + Namens-Filter)
    try:
        generated = _generate(system_prompt, messages_chrono, me_uuid, fan_notes, banned,
                              fan_memory=fan_memory, final_note=tip_note)
        # Der Dank ist der einzige Teil dieser Antwort, der nicht verhandelbar ist -
        # der Fan hat gerade Geld geschickt. Bitten allein reicht nicht, also wird
        # nachgeprueft und genau EINMAL nachgefasst. Bleibt der Dank auch dann aus,
        # geht die Antwort trotzdem raus: eine Antwort ohne Dank ist besser als gar
        # keine, und der Vorgang steht im Protokoll.
        if is_tip and tip_note and generated and not guardrails.mentions_thanks(generated):
            zweit = _generate(
                system_prompt, messages_chrono, me_uuid, fan_notes, banned,
                fan_memory=fan_memory,
                final_note=tip_note + " Dein vorheriger Versuch hat den Dank vergessen. "
                                      "Der Dank MUSS im ersten Satz stehen.")
            geklappt = bool(zweit and guardrails.mentions_thanks(zweit))
            if geklappt:
                generated = zweit
            db.log("info" if geklappt else "warn", "generate",
                   f"Trinkgeld-Dank fehlte, einmal nachgefasst ({handle or user_uuid})",
                   "zweiter Versuch enthielt den Dank" if geklappt
                   else "auch im zweiten Versuch kein Dank – Antwort geht trotzdem raus")
    except Exception as exc:  # noqa: BLE001 – nie den ganzen Poll-Zyklus abbrechen
        # BEWUSST OHNE last_inbound_uuid: Die Nachricht darf NICHT als erledigt
        # gelten. Ein Netzwerk-Timeout ist voruebergehend - wird hier markiert,
        # bekommt der Fan nie eine Antwort, weil der naechste Durchlauf die
        # Nachricht fuer bereits verarbeitet haelt.
        db.log("error", "generate",
               f"Generierung fehlgeschlagen ({handle}) – wird beim nächsten Durchlauf erneut versucht",
               str(exc))
        return

    clean_text, note = guardrails.check_outgoing(generated, has_media=bool(tip_media))
    mode = _effective_mode(chat)

    # Entscheiden: Auto-Send oder manuelle Freigabe?
    # -> Eskalation oder Guardrail-Note erzwingen immer manuelle Freigabe.
    auto = (mode == "auto") and not escalation and not note
    status_val = "pending"
    scheduled = None
    guardrail_note = note
    if escalation:
        guardrail_note = (guardrail_note + " | " if guardrail_note else "") + \
            f"Eskalations-Stichwort '{escalation}' -> bitte manuell pruefen"

    if auto:
        delay_min = int(db.get_setting("send_delay_min_seconds", 20))
        delay_max = int(db.get_setting("send_delay_max_seconds", 90))
        delay = random.randint(min(delay_min, delay_max), max(delay_min, delay_max))
        scheduled = time.time() + delay

    draft_id = db.create_draft(
        user_uuid=user_uuid,
        handle=handle,
        display_name=display_name,
        incoming_text=incoming_text,
        generated_text=generated,
        edited_text=clean_text,
        status=status_val,
        auto_send=1 if auto else 0,
        scheduled_send_at=scheduled,
        guardrail_note=guardrail_note,
        model=openrouter.resolve_model("chat")[0],
        inbound_uuid=last_uuid,
        # is_ppv bleibt 0 -> das Bild geht gratis mit raus.
        ppv_media_uuids=json.dumps(tip_media) if tip_media else None,
    )
    db.update_chat(user_uuid, last_inbound_uuid=last_uuid)
    diagnostic_log.record("autochat.draft.created", draft_id=draft_id, user_uuid=user_uuid,
                          source="tip" if is_tip else "reply", inbound_uuid=last_uuid,
                          auto_send=auto, scheduled_send_at=scheduled)
    db.log("info", "generate",
           f"Draft #{draft_id} fuer {handle or user_uuid} erstellt "
           f"({'auto' if auto else 'freigabe'})",
           incoming_text[:200])


# Sprach-Erkennung (leichtgewichtige Heuristik): Deutsch vs. Englisch
_DE_WORDS = {
    "ich", "und", "nicht", "ist", "das", "dass", "dir", "dich", "mein", "meine", "wie",
    "was", "schon", "aber", "auch", "noch", "immer", "engel", "schatz", "kuss", "wenn",
    "hab", "habe", "bist", "sehr", "mich", "weil", "danke", "gerne", "du", "wir", "ein",
    "eine", "der", "die", "den", "mit", "für", "auf", "so", "nur", "mal", "heute", "morgen",
}
_EN_WORDS = {
    "the", "you", "and", "your", "love", "would", "have", "that", "this", "with", "what",
    "know", "feel", "i", "me", "my", "we", "are", "was", "for", "how", "when", "so",
    "just", "want", "like", "much", "she", "her", "night", "here", "there", "always",
}
_FR_WORDS = {
    "je", "tu", "il", "elle", "nous", "vous", "ils", "le", "la", "les", "un", "une", "des",
    "du", "et", "est", "ne", "pas", "que", "qui", "pour", "avec", "mais", "sur", "dans",
    "tout", "bien", "comme", "aussi", "très", "moi", "toi", "ton", "ta", "tes", "mon", "ma",
    "mes", "salut", "bonjour", "coucou", "ça", "oui", "merci", "aime", "veux", "suis",
    "fais", "quoi", "plus", "toujours", "beaucoup", "chérie", "bisous", "envie", "es", "ai",
}


def _fan_language(messages_chrono: list, me_uuid: str) -> str:
    """Grobe Erkennung der Fan-Sprache aus den letzten Fan-Nachrichten: 'de', 'en' oder 'fr'."""
    texts = [(m.get("text") or "") for m in messages_chrono
             if (m.get("sender") or {}).get("uuid", "") != me_uuid]
    sample = " ".join(texts[-5:]).lower()
    if not sample.strip():
        return "en"
    words = re.findall(r"[^\W\d_]+", sample, re.UNICODE)
    de = sum(1 for w in words if w in _DE_WORDS)
    en = sum(1 for w in words if w in _EN_WORDS)
    fr = sum(1 for w in words if w in _FR_WORDS)
    # Starke Schrift-Marker: deutsche Umlaute -> Deutsch; franzoesische Akzente -> Franzoesisch
    if re.search(r"[äöüß]", sample):
        de += 3
    if re.search(r"[éèêàçùâîïôûœ]", sample):
        fr += 2
    scores = {"de": de, "en": en, "fr": fr}
    best = max(scores, key=lambda k: scores[k])
    return best if scores[best] > 0 else "en"


def _fan_memory(user_uuid: str) -> str:
    """Gedaechtnisblock fuer den Prompt - oder leer, wenn abgeschaltet.

    Der Schalter je Fan (`chats.memory_mode`) sticht den globalen: so laesst sich
    das Gedaechtnis an einer Handvoll Fans erproben, bevor es fuer alle laeuft.

    Bewusst fehlertolerant: ein Problem im Gedaechtnis darf niemals dazu fuehren,
    dass eine Fan-Nachricht unbeantwortet bleibt.
    """
    try:
        if not memory.enabled_for_uuid(user_uuid):
            return ""
    except Exception:  # noqa: BLE001
        if not db.get_setting("memory_enabled", False):
            return ""
    try:
        return memory.render_block(user_uuid)
    except Exception as exc:  # noqa: BLE001
        db.log("warn", "memory", "Gedaechtnisblock nicht lesbar", str(exc))
        return ""


def _generate(system_prompt: str, messages_chrono: list, me_uuid: str, fan_notes: str,
              banned: list[str], task: str = "chat", retry_delay: float | None = None,
              fan_memory: str = "", final_note: str = "") -> str:
    """Generiert eine Antwort inkl. Anti-AI-Regeln, Namens-Filter und Sprach-Anker.
    Bei einer Wiederholung verbotener Woerter wird EINMAL neu generiert.
    task steuert das genutzte Modell ('chat' oder 'caption').
    retry_delay: Pause (s) zwischen Neuversuchen bei leerer Antwort; None = aus den
    Einstellungen (Hintergrundbetrieb), 0 = keine Pause (interaktiv, z.B. Test).
    final_note landet NACH dem Sprach-Anker, also an der ALLERLETZTEN Stelle des
    System-Prompts. Was weiter oben in einem langen Persona-Text steht, geht gegen
    eine inhaltlich starke Fan-Nachricht unter - genau das ist am 08.09.2026 mit
    dem Trinkgeld-Dank passiert."""
    provider = openrouter.active_provider()
    model, api_key = openrouter.resolve_model(task, provider=provider)
    retries = int(db.get_setting("generation_retries", 3))
    if retry_delay is None:
        retry_delay = float(db.get_setting("generation_retry_delay", 60))
    sys = system_prompt
    if db.get_setting("anti_ai_enabled", True):
        rules = db.get_setting("anti_ai_rules", "")
        if rules:
            sys = sys + "\n\n" + rules
    # Sprach-Anker ganz ans Ende (Recency) – konkrete Sprache vorgeben, damit das
    # Modell nicht ins Deutsche/Chinesische o.ae. abdriftet.
    lang = _fan_language(messages_chrono, me_uuid)
    lang_name = {"de": "German", "fr": "French"}.get(lang, "English")
    sys = sys + (f"\n\nLANGUAGE — STRICT AND MOST IMPORTANT: The fan is writing in {lang_name}. "
                 f"Write your ENTIRE reply ONLY in {lang_name}. Do not switch languages, do not "
                 f"mix languages, and NEVER use any other language or writing system "
                 f"(never Chinese, Japanese, Korean, Cyrillic, Arabic, etc.), no matter what "
                 f"language these instructions are written in.")
    if final_note:
        sys = sys + "\n\n" + final_note
    # Bis zu `retries` Versuche gegen leere Antworten (Reasoning-Modelle), mit Pause.
    prompt_messages = openrouter.build_messages(sys, messages_chrono, me_uuid, fan_notes, fan_memory)
    diagnostic_log.record("autochat.generation.request", provider=provider, model=model, task=task,
                          history_last_uuid=messages_chrono[-1].get("uuid") if messages_chrono else None,
                          roles=[msg["role"] for msg in prompt_messages], language=lang,
                          has_memory=bool(fan_memory), has_notes=bool(fan_notes))
    text = openrouter.generate_retry(
        prompt_messages,
        model=model, api_key=api_key, attempts=retries, delay_seconds=retry_delay,
        category=task, provider=provider)
    if text and banned:
        viol = namefilter.violations(text, banned)
        if viol:
            # sys enthaelt final_note bereits - der Neuversuch darf die Anweisung
            # nicht verlieren, sonst faellt z.B. der Trinkgeld-Dank hier wieder raus.
            sys2 = sys + ("\n\nVerwende folgende Woerter NICHT in deiner Antwort: "
                          + ", ".join(viol) + ".")
            regen = openrouter.generate_retry(
                openrouter.build_messages(sys2, messages_chrono, me_uuid, fan_notes,
                                          fan_memory),
                model=model, api_key=api_key, attempts=retries, delay_seconds=retry_delay,
                category=task, provider=provider)
            if regen and regen.strip():
                text = regen
            db.log("info", "generate", "Namens-Filter: Wiederholung vermieden", ", ".join(viol))
    return text


def _create_ppv_draft(user_uuid: str, handle: str, display_name: str, incoming_text: str,
                      messages_chrono: list, me_uuid: str, system_prompt: str, fan_notes: str,
                      payload: dict, decision: dict, chat: Any,
                      banned: list[str] | None = None, fan_memory: str = "") -> bool:
    """Erzeugt einen PPV-Entwurf (Verkaufston + Media/Preis/Vorschau).

    Rueckgabe: True, wenn ein Entwurf entstand. Nur dann darf die Nachricht
    als beantwortet markiert werden."""
    sales_prompt = db.get_setting("ppv_sales_prompt", "")
    content_context = payload.get("tags") or "exklusiver Content"
    media_count = len(payload.get("media_uuids") or [])
    menge = "genau EIN einzelnes Bild" if media_count <= 1 else "mehrere Bilder"
    sys = (f"{system_prompt}\n\n{sales_prompt}\n\n"
           f"WICHTIG – SPRACHE: Antworte in DERSELBEN Sprache, die der Fan in seinen letzten "
           f"Nachrichten verwendet (z.B. Englisch, wenn der Fan Englisch schreibt). Wechsle "
           f"NIEMALS die Sprache – auch nicht, weil diese Anweisung oder ein Beispiel auf Deutsch ist. "
           f"Der Content ist der Nachricht bereits als KAUFBARER ANHANG beigefuegt "
           f"(Medium + Preis werden automatisch angehaengt). Es handelt sich um {menge}. "
           f"Inhalt/Stimmung: {content_context}. "
           f"Schreibe NUR eine kurze, verfuehrerische Bildunterschrift dazu (1-2 Saetze), so als "
           f"waere der Content schon da. Verwende NIEMALS das Wort 'Set' (es kann auch nur ein "
           f"einzelnes Bild sein) und behaupte keine Menge, die nicht stimmt. "
           f"STRIKT VERBOTEN: eckige Klammern oder Platzhalter wie '[PPV ...]', jede Preisangabe, "
           f"Regieanweisungen in Klammern wie '(sendet ein Bild)' oder '(sends a preview)', "
           f"Sternchen-Aktionen. Frage NICHT 'willst du es sehen' und kuendige nichts an – der "
           f"Content haengt bereits an der Nachricht.")
    caption_model, _ = openrouter.resolve_model("caption")
    try:
        generated = _generate(sys, messages_chrono, me_uuid, fan_notes, banned or [],
                              task="caption", fan_memory=fan_memory)
    except openrouter.OpenRouterError as exc:
        db.log("error", "generate", f"PPV-Text fehlgeschlagen ({handle})", str(exc))
        return False
    # Sicherheitsnetz: 'Set' -> 'PPV' (impliziert faelschlich mehrere Bilder)
    generated = re.sub(r"(?i)\bsets?\b", "PPV", generated)
    clean_text, note = guardrails.check_outgoing(generated, has_media=True)
    mode = _effective_mode(chat)
    auto = (mode == "auto") and not note
    scheduled = None
    if auto:
        delay_min = int(db.get_setting("send_delay_min_seconds", 20))
        delay_max = int(db.get_setting("send_delay_max_seconds", 90))
        scheduled = time.time() + random.randint(min(delay_min, delay_max), max(delay_min, delay_max))
    guard = f"PPV · {decision.get('reason', '')} · Set '{payload['folder']}' · " \
            f"${payload['price_cents']/100:.2f} · {len(payload['media_uuids'])} Medien"
    if note:
        guard = note + " | " + guard
    draft_id = db.create_draft(
        user_uuid=user_uuid, handle=handle, display_name=display_name,
        incoming_text=incoming_text, generated_text=generated, edited_text=clean_text,
        status="pending", auto_send=1 if auto else 0, scheduled_send_at=scheduled,
        guardrail_note=guard, model=caption_model,
        is_ppv=1, ppv_folder=payload["folder"],
        ppv_media_uuids=json.dumps(payload["media_uuids"]),
        ppv_price_cents=payload["price_cents"], ppv_preview_uuid=payload["preview_uuid"],
        inbound_uuid=(messages_chrono[-1].get("uuid") if messages_chrono else None),
    )
    diagnostic_log.record("autochat.draft.created", draft_id=draft_id, user_uuid=user_uuid,
                          source="ppv", inbound_uuid=messages_chrono[-1].get("uuid") if messages_chrono else None,
                          auto_send=auto, scheduled_send_at=scheduled)
    db.log("info", "generate",
           f"PPV-Draft #{draft_id} fuer {handle or user_uuid} ({'auto' if auto else 'freigabe'})",
           decision.get("reason", ""))
    return True


def _detect_purchase(user_uuid: str, messages_chrono: list, me_uuid: str) -> None:
    """Gleicht offene PPV-Angebote per Message-UUID mit gekauften Nachrichten ab.
    Markiert das passende Set als gekauft und setzt Cooldown/Streak zurueck."""
    open_offers = db.open_ppv_offers(user_uuid)
    if not open_offers:
        return
    # Nachrichten-UUID -> purchasedAt (nur bezahlte, gekaufte)
    purchased_map = {}
    for m in messages_chrono:
        if m.get("uuid") and m.get("purchasedAt"):
            purchased_map[m["uuid"]] = m["purchasedAt"]
    any_purchase = False
    for offer in open_offers:
        pa = purchased_map.get(offer["message_uuid"])
        if pa:
            db.mark_ppv_offer_purchased(offer["id"], time.time())
            db.add_ppv_purchased(user_uuid, offer["folder"])
            any_purchase = True
            db.log("info", "send",
                   f"PPV-Kauf erkannt: Set '{offer['folder']}' von {offer['handle'] or user_uuid}",
                   "")
    if any_purchase:
        db.update_ppv_state(
            user_uuid,
            unpurchased_streak=0,
            last_ppv_at=None,  # Cooldown sofort zuruecksetzen
            outbound_since_ppv=int(db.get_setting("ppv_cooldown_outbound", 2)),
        )


from autoposter.services.runtime import autochat_automation
from autoposter.adapters.base import ExternalActionBlocked

@autochat_automation()
def send_due_cycle() -> None:
    """Sendet faellige Auto-Drafts."""
    if not fanvue.is_connected():
        return
    if not _within_active_hours():
        return
    for draft in db.due_auto_drafts(time.time()):
        if not db.claim_due_auto_draft(draft["id"], time.time()):
            continue  # paused, edited or claimed since the list was read
        diagnostic_log.record("autochat.send.claimed", draft_id=draft["id"], source="auto")
        try:
            _send_draft(draft["id"])
        finally:
            db.finish_auto_claim(draft["id"])
        time.sleep(0.5)


def _attempts_for_message(draft: Any, message: dict) -> int:
    anchor = draft["regen_inbound_uuid"] or draft["inbound_uuid"]
    if message.get("uuid") and message["uuid"] != anchor:
        return 0
    return draft["regen_count"] or 0


def _check_stale_before_send(draft: Any) -> str | None:
    """Direkt vor dem Senden pruefen, ob der Fan zwischenzeitlich geschrieben hat.

    Rueckgabe: Hinweistext, wenn NICHT gesendet werden soll (der Draft wurde
    dann bereits neu eingeplant bzw. markiert), sonst None.
    Netzwerkfehler fuehren bewusst NICHT zum Abbruch - lieber senden als haengen.
    """
    draft_id = draft["id"]
    try:
        messages_chrono = _fetch_history(draft["user_uuid"])
    except Exception:  # noqa: BLE001
        return draft["stale_note"]  # Eine bekannte veraltete Antwort bleibt gesperrt.
    me_uuid = _me_uuid()
    newer = _newer_fan_messages(draft, messages_chrono, me_uuid)
    _record_chat_history(draft["user_uuid"], me_uuid, messages_chrono, "before_send",
                         draft_id=draft_id, inbound_uuid=draft["inbound_uuid"],
                         newer_message_uuids=[msg.get("uuid") for msg in newer])
    if not newer:
        db.update_draft(draft_id, last_check_at=time.time(), stale_note=None)
        return None

    handle = draft["handle"] or draft["user_uuid"]
    stale = (f"Veraltet beim Senden: {len(newer)} neue Fan-Nachricht"
             f"{'en' if len(newer) != 1 else ''} eingegangen")
    max_regen = int(db.get_setting("draft_max_regen", 10))
    count = _attempts_for_message(draft, newer[-1])
    edited = _draft_is_edited(draft)

    # Senden stoppen; wenn erlaubt, sofort mit dem neuen Verlauf neu generieren.
    db.update_draft(draft_id, scheduled_send_at=None, stale_note=stale)
    if db.get_setting("draft_regen_on_stale", True) and not edited and count < max_regen:
        _regenerate_from_history(draft, messages_chrono, stale)
        db.log("info", "send", f"Senden gestoppt, Neuversuch für Draft #{draft_id} ({handle})", stale)
    else:
        why = ("manuell bearbeitet" if edited else
               f"Limit von {max_regen} Neuversuchen erreicht" if count >= max_regen
               else "Auto-Neugenerierung deaktiviert")
        db.update_draft(draft_id, auto_send=0, stale_note=f"{stale} ({why})")
        db.log("warn", "send",
               f"Senden gestoppt, Draft #{draft_id} veraltet ({handle}) – {why}", stale)
    return stale


def _send_draft(draft_id: int) -> bool:
    """Sendet einen Draft (Auto oder nach Freigabe). Rueckgabe: Erfolg."""
    draft = db.get_draft(draft_id)
    if not draft or draft["status"] not in ("pending", "approved"):
        return False
    # Sicherheitsnetz: eine geplante Reaktivierung NICHT senden, wenn der Fan seit
    # Erstellung des Drafts geschrieben hat (er ist wieder aktiv).
    if _is_reactivation(draft):
        ch = db.get_chat(draft["user_uuid"])
        li = ch["last_inbound_at"] if ch else None
        if li and draft["created_at"] and li > draft["created_at"]:
            db.update_draft(draft_id, status="rejected",
                            error="Fan hat zwischenzeitlich geantwortet")
            diagnostic_log.record("autochat.reactivation.cancelled", user_uuid=draft["user_uuid"],
                                  draft_id=draft_id, source="before_send", last_inbound_at=li)
            db.log("info", "send",
                   f"Reaktivierung verworfen (Fan wieder aktiv) {draft['handle'] or draft['user_uuid']}", "")
            return False
    # Sicherheitsnetz 2: Ist die Antwort noch aktuell? Hat der Fan seit dem Erzeugen
    # weitergeschrieben, wuerde eine Antwort auf die ALTE Nachricht rausgehen.
    # -> Senden abbrechen und mit dem vollstaendigen Verlauf neu generieren.
    if not _is_reactivation(draft) and db.get_setting("draft_recheck_enabled", True):
        stale_note = _check_stale_before_send(draft)
        if stale_note:
            return False

    text = (draft["edited_text"] or draft["generated_text"] or "").strip()
    if not text:
        db.update_draft(draft_id, status="failed", error="Leerer Text")
        return False
    # Auch schon vor dem Update geplante Kopien abfangen. Ein alter Neuversuch
    # kann die Reaktivierungsmarkierung bereits verloren haben.
    repeat_flagged = _REPEAT_NOTE in (draft["guardrail_note"] or "")
    if _duplicate_before_send(draft, text):
        note = draft["guardrail_note"] or ""
        if not repeat_flagged:
            note = " | ".join(filter(None, [note, _REPEAT_NOTE]))
        db.update_draft(draft_id, status="pending", auto_send=0, scheduled_send_at=None,
                        guardrail_note=note, error=_REPEAT_NOTE)
        diagnostic_log.record("autochat.send.duplicate_blocked", draft_id=draft_id,
                              user_uuid=draft["user_uuid"], is_reactivation=_is_reactivation(draft))
        db.log("warn", "send", f"Versand von Draft #{draft_id} gestoppt", _REPEAT_NOTE)
        return False
    # Letzte Sperre vor dem Absenden. Die Guardrails pruefen beim ERZEUGEN - hier
    # steht der Text, der tatsaechlich rausgeht, egal auf welchem Weg er
    # entstanden ist (Freigabe von Hand, aelterer Entwurf aus der Zeit vor dieser
    # Pruefung, Handkorrektur). Genau so ging am 08.09.2026 ein
    # "<|begin_of_sentence|><html>..." an einen Fan.
    # Nicht auf "failed" setzen: zurueck in die Warteschlange mit Notiz, dann
    # holt der normale Neuversuch eine brauchbare Antwort nach.
    roh = guardrails.finds_model_artifacts(text)
    if roh:
        db.update_draft(draft_id, status="pending",
                        guardrail_note=f"Rohausgabe des Modells erkannt („{roh}“) – "
                                       f"beim Senden abgefangen (kein Auto-Send)")
        db.log("error", "send",
               f"Senden blockiert: Rohausgabe des Modells "
               f"({draft['handle'] or draft['user_uuid']})", roh)
        return False
    user_uuid = draft["user_uuid"]
    is_ppv = bool(draft["is_ppv"])
    diagnostic_log.record("autochat.send.attempt", draft_id=draft_id, user_uuid=user_uuid,
                          source="reactivation" if _is_reactivation(draft) else "ppv" if is_ppv else "reply",
                          inbound_uuid=draft["inbound_uuid"], auto_send=draft["auto_send"],
                          regen_count=draft["regen_count"], model=draft["model"],
                          user_edited=_draft_is_edited(draft))
    try:
        # Medien anhaengen, sobald welche hinterlegt sind (PPV = bezahlt, sonst gratis)
        media = json.loads(draft["ppv_media_uuids"]) if draft["ppv_media_uuids"] else []
        resp = fanvue.send_message(
            user_uuid, text,
            price_cents=draft["ppv_price_cents"] if is_ppv else None,
            media_uuids=media or None,
            media_preview_uuid=draft["ppv_preview_uuid"] if is_ppv else None,
        )
        db.update_draft(
            draft_id,
            status="sent",
            sent_at=time.time(),
            sent_message_uuid=resp.get("messageUuid", ""),
            error=None,
        )
        diagnostic_log.record("autochat.send.confirmed", draft_id=draft_id, user_uuid=user_uuid,
                              sent_message_uuid=resp.get("messageUuid"))
        # PPV-State pflegen
        if is_ppv:
            state = db.get_ppv_state(user_uuid)
            db.update_ppv_state(
                user_uuid,
                last_ppv_at=time.time(),
                outbound_since_ppv=0,
                unpurchased_streak=(state["unpurchased_streak"] or 0) + 1,
            )
            db.add_ppv_offered(user_uuid, draft["ppv_folder"])
            # Angebot fuer das Conversion-Tracking festhalten
            media = json.loads(draft["ppv_media_uuids"] or "[]")
            db.create_ppv_offer(
                user_uuid, draft["handle"] or "", draft["ppv_folder"],
                draft["ppv_price_cents"] or 0, len(media),
                resp.get("messageUuid", ""),
            )
            db.log("info", "send",
                   f"PPV gesendet an {draft['handle'] or user_uuid} "
                   f"(Set '{draft['ppv_folder']}', ${(draft['ppv_price_cents'] or 0)/100:.2f})",
                   text[:200])
        else:
            state = db.get_ppv_state(user_uuid)
            db.update_ppv_state(user_uuid,
                                outbound_since_ppv=(state["outbound_since_ppv"] or 0) + 1)
            # Gratis verschickte Bilder merken, damit kein Bild doppelt geht.
            # Frueher nur fuer Reaktivierungen - gilt genauso fuer das
            # Dankeschoen-Bild beim Trinkgeld.
            if media:
                db.add_reactivation_sent(user_uuid, media)
            db.log("info", "send", f"Gesendet an {draft['handle'] or user_uuid}", text[:200])
        return True
    except ExternalActionBlocked as exc:
        diagnostic_log.record("autochat.send.failed", draft_id=draft_id, user_uuid=user_uuid,
                              exception=type(exc).__name__)
        # Definitely not transmitted. Keep the draft reviewable, never sent or
        # provider-failed, and do not automatically resume after a master stop.
        db.update_draft(draft_id, status="pending", auto_send=0,
                        scheduled_send_at=None, error=str(exc))
        return False
    except fanvue.FanvueError as exc:
        diagnostic_log.record("autochat.send.failed", draft_id=draft_id, user_uuid=user_uuid,
                              exception=type(exc).__name__)
        db.update_draft(draft_id, status="failed", error=str(exc))
        db.log("error", "send", f"Senden fehlgeschlagen (Draft #{draft_id})", str(exc))
        # "Invalid user UUID" heisst: diesen Fan gibt es bei Fanvue nicht mehr
        # (Abo gekuendigt, Konto geloescht). Bisher lief er trotzdem weiter im
        # Reaktivierungs-Karussell mit und kostete alle paar Tage einen
        # Generierungs-Aufruf, dessen Nachricht nie ankommen konnte.
        if "invalid user uuid" in str(exc).lower():
            db.update_chat(user_uuid, bot_enabled=0)
            db.log("warn", "send",
                   f"Chat stillgelegt: Fanvue kennt {draft['handle'] or user_uuid} nicht mehr",
                   "bot_enabled = 0 – bei Bedarf in der Chatliste wieder einschalten")
        return False


def send_draft_now(draft_id: int, edited_text: str = "", expected_inbound: str = "") -> bool:
    """From the GUI: atomically claim the edit and send only once."""
    if not db.claim_manual_draft(draft_id, edited_text, expected_inbound):
        return False
    diagnostic_log.record("autochat.send.claimed", draft_id=draft_id, source="manual")
    try:
        return _send_draft(draft_id)
    finally:
        db.finish_auto_claim(draft_id)


# --------------------------------------------------- CSV-Kauf-Import (Hintergrund)
_import_lock = threading.Lock()
_import_state = CharacterDict({"running": False, "total": 0, "done": 0, "offers": 0,
                                 "purchased_subs": 0, "matched_folders": 0, "csv_purchased": 0,
                                 "unresolved": 0, "error": None, "started_at": None,
                                 "finished_at": None, "check_api": False})


def import_status() -> dict[str, Any]:
    return dict(_import_state)


def start_purchase_import(rows: list, check_api: bool = True) -> bool:
    """Startet den CSV-Import als Hintergrund-Job. False, wenn schon einer laeuft."""
    with _import_lock:
        if _import_state["running"]:
            return False
        _import_state.update(running=True, total=0, done=0, offers=0, purchased_subs=0,
                             matched_folders=0, csv_purchased=0, unresolved=0, error=None,
                             started_at=time.time(), finished_at=None, check_api=check_api)
    CharacterThread(target=_purchase_import_worker, args=(rows, check_api),
                     name="csv-import", daemon=True).start()
    return True


def _purchase_import_worker(rows: list, check_api: bool) -> None:
    try:
        me_uuid = _me_uuid()
        # Zeilen pro Subscriber gruppieren (handle -> uuid aufloesen)
        by_user: dict[str, dict] = {}
        for r in rows:
            uuid = r.get("user_uuid", "")
            handle = r.get("handle", "")
            if not uuid and handle:
                chat = db.get_chat_by_handle(handle)
                uuid = chat["user_uuid"] if chat else ""
            if not uuid:
                _import_state["unresolved"] += 1
                continue
            by_user.setdefault(uuid, {"handle": handle, "rows": []})["rows"].append(r)
        _import_state["total"] = len(by_user)

        index: dict[str, set] = {}
        if check_api and fanvue.is_connected():
            try:
                index = fanvue.media_folder_index(ppv_only=True)
            except Exception as exc:  # noqa: BLE001
                _import_state["error"] = f"Ordner-Index fehlgeschlagen: {exc}"

        cooldown_out = int(db.get_setting("ppv_cooldown_outbound", 2))
        for uuid, info in by_user.items():
            handle = info["handle"]
            db.upsert_chat(uuid, handle, "")
            # Offers anlegen und in der CSV bereits als gekauft markierte Sets uebernehmen
            csv_folders = set()
            for r in info["rows"]:
                db.create_ppv_offer(uuid, handle, r["folder"], r.get("price_cents", 0), 0, "")
                db.add_ppv_offered(uuid, r["folder"])  # -> wird nicht erneut angeboten
                _import_state["offers"] += 1
                if r.get("purchased"):
                    csv_folders.add(r["folder"])
            for folder in csv_folders:
                db.add_ppv_purchased(uuid, folder)
                db.set_folder_offers_purchased(uuid, folder, True, time.time())
                _import_state["csv_purchased"] += 1
            # Kaufhistorie ueber die API abgleichen
            api_folders = set()
            if check_api and index and fanvue.is_connected():
                try:
                    for p in fanvue.collect_purchased_ppv(uuid, me_uuid):
                        for folder, uuids in index.items():
                            if p["media_uuids"] & uuids:
                                api_folders.add(folder)
                                break
                except Exception:  # noqa: BLE001
                    pass
            for folder in api_folders:
                db.add_ppv_purchased(uuid, folder)
                db.set_folder_offers_purchased(uuid, folder, True, time.time())
                _import_state["matched_folders"] += 1
            if csv_folders or api_folders:
                db.update_ppv_state(uuid, unpurchased_streak=0, last_ppv_at=None,
                                    outbound_since_ppv=cooldown_out)
                _import_state["purchased_subs"] += 1
            _import_state["done"] += 1
            time.sleep(0.15)  # freundlich zur API
        db.log("info", "system",
               f"CSV-Import fertig: {_import_state['offers']} Offers, "
               f"{_import_state['matched_folders']} Käufe via API, "
               f"{_import_state['csv_purchased']} via CSV, {_import_state['unresolved']} ohne Fan")
    except Exception as exc:  # noqa: BLE001
        _import_state["error"] = str(exc)
        db.log("error", "system", "CSV-Import-Job fehlgeschlagen", str(exc))
    finally:
        _import_state["running"] = False
        _import_state["finished_at"] = time.time()


# ------------------------------------------------------------ Reaktivierung
_REACTIVATION_MARK = "(proaktive Reaktivierung)"
_REPEAT_NOTE = "Wiederholung einer eigenen Nachricht – bitte neu formulieren"


def _same_message(text: str, previous: str) -> bool:
    return bool(text.strip()) and text.casefold().split() == (previous or "").casefold().split()


def _repeats_sent_text(user_uuid: str, text: str, inbound_uuid: str | None = None) -> bool:
    """For ordinary retries only compare replies to the very same fan message."""
    previous = db.last_sent_draft(user_uuid)
    if not previous or (inbound_uuid is not None and previous["inbound_uuid"] != inbound_uuid):
        return False
    return _same_message(text, previous["edited_text"] or previous["generated_text"])


def _duplicate_before_send(draft: Any, text: str) -> bool:
    if _REPEAT_NOTE in (draft["guardrail_note"] or "") and not _draft_is_edited(draft):
        return True
    if _is_reactivation(draft):
        return _repeats_sent_text(draft["user_uuid"], text)
    if draft["regen_count"] and draft["inbound_uuid"] and not draft["is_ppv"] and not _draft_is_edited(draft):
        return _repeats_sent_text(draft["user_uuid"], text, draft["inbound_uuid"])
    return False

# Opener-Vibes fuer Reaktivierungen (nur Beispiele fuer den Ton). Pro Nachricht werden
# einige zufaellig gezogen, damit nicht jede Reaktivierung gleich beginnt. WICHTIG: die
# Beispiele muessen in der SPRACHE DES FANS sein, sonst zieht das Modell in die falsche
# Sprache (deutsche Beispiele bei englischem Fan -> Sprach-Drift).
_REACT_POOL = {
    "de": {
        "greets_name": ["Hey", "Hi", "Na", "Mhm"],
        "greets_noname": ["Hey", "Hi", "Na", "Hey du"],
        "openers": [
            "du warst so still in letzter Zeit...",
            "wo steckst du denn gerade?",
            "bist du online?",
            "ich musste eben an dich denken...",
            "ich hab gerade an unser Gespraech gedacht...",
            "hier war's irgendwie zu ruhig ohne dich...",
            "hast du mich etwa ein bisschen vergessen?",
            "ich wollte dir nur schnell Hallo sagen...",
            "du gehst mir gerade nicht aus dem Kopf...",
            "na, alles gut bei dir?",
            "ich hab mich gefragt, was du so treibst...",
            "mir ist grad so nach dir...",
        ],
    },
    "en": {
        "greets_name": ["Hey", "Hi", "Hey there"],
        "greets_noname": ["Hey", "Hi", "Hey you"],
        "openers": [
            "you've been so quiet lately...",
            "where have you been hiding?",
            "are you around?",
            "I was just thinking about you...",
            "I was just thinking about our chat...",
            "it's been way too quiet without you...",
            "did you forget about me a little?",
            "just wanted to say hi...",
            "you're kind of stuck in my head right now...",
            "hey, how have you been?",
            "I was wondering what you're up to...",
            "I'm kind of in the mood for you right now...",
        ],
    },
    "fr": {
        "greets_name": ["Hey", "Coucou", "Salut"],
        "greets_noname": ["Hey", "Coucou", "Salut"],
        "openers": [
            "tu es bien silencieux ces derniers temps...",
            "où est-ce que tu te caches?",
            "tu es là?",
            "je pensais justement à toi...",
            "je repensais à notre conversation...",
            "c'était trop calme sans toi...",
            "tu m'aurais un peu oubliée?",
            "je voulais juste te dire coucou...",
            "tu me trottes dans la tête là...",
            "alors, tout va bien?",
            "je me demandais ce que tu deviens...",
            "j'ai un peu envie de toi là...",
        ],
    },
}


def _reactivation_examples(greet_name: str, lang: str = "en") -> str:
    """Baut aus dem sprachpassenden Pool ein paar zufaellige Opener-Beispiele."""
    pool = _REACT_POOL.get(lang, _REACT_POOL["en"])
    openers = random.sample(pool["openers"], 3)
    out = []
    for o in openers:
        if greet_name:
            g = random.choice(pool["greets_name"])
            out.append(f"'{g} {greet_name}, {o}'")
        else:
            g = random.choice(pool["greets_noname"])
            out.append(f"'{g}, {o}'")
    return ", ".join(out)


def _is_reactivation(draft: Any) -> bool:
    """True, wenn ein Draft eine (noch nicht gesendete) Reaktivierung ist."""
    try:
        return (draft["incoming_text"] or "") == _REACTIVATION_MARK
    except (KeyError, IndexError, TypeError):
        return False


def reactivation_cycle() -> None:
    """Schreibt inaktive Fans proaktiv wieder an (mit Cooldown)."""
    if not db.get_setting("reactivation_enabled", False):
        return
    if not fanvue.is_connected() or not _within_active_hours():
        return
    now = time.time()
    inactive_s = float(db.get_setting("reactivation_inactive_hours", 14)) * 3600
    cooldown_s = float(db.get_setting("reactivation_cooldown_days", 14)) * 86400
    limit = int(db.get_setting("reactivation_max_per_cycle", 3))
    max_attempts = int(db.get_setting("reactivation_max_attempts", 3) or 3)
    max_silence_s = float(db.get_setting("reactivation_max_silence_days", 60) or 0) * 86400
    chats = db.due_reactivation_chats(now, inactive_s, cooldown_s, limit,
                                      max_attempts=max_attempts,
                                      max_silence_seconds=max_silence_s)
    if not chats:
        return
    folder = (db.get_setting("reactivation_folder", "") or "").strip()
    me_uuid = _me_uuid()
    for chat in chats:
        uuid = chat["user_uuid"]
        if db.has_open_draft(uuid):
            continue
        diagnostic_log.record("autochat.reactivation.selected", user_uuid=uuid,
                              last_inbound_at=chat["last_inbound_at"],
                              last_inbound_uuid=chat["last_inbound_uuid"],
                              last_reactivation_at=chat["last_reactivation_at"],
                              streak=chat["reactivation_streak"], inactive_seconds=inactive_s,
                              cooldown_seconds=cooldown_s)
        try:
            _create_reactivation_draft(chat, me_uuid, folder)
        except Exception as exc:  # noqa: BLE001
            db.log("error", "generate", f"Reaktivierung fehlgeschlagen ({chat['handle'] or uuid})",
                   str(exc))
        db.update_chat(uuid, last_reactivation_at=now)
        # Zaehler hoch. Er faellt erst wieder auf 0, wenn der Fan von sich aus
        # schreibt. Genau das beendet die Endlosschleife: bisher blieb ein Fan,
        # der nie antwortete, nach jedem Cooldown erneut faellig.
        db.bump_reactivation_streak(uuid)
        versuch = int(chat["reactivation_streak"] or 0) + 1
        if versuch >= max_attempts:
            db.log("info", "generate",
                   f"Reaktivierung: {chat['handle'] or uuid} nach {versuch} Versuchen "
                   f"ohne Antwort ausgesetzt", "Zaehler laeuft erst weiter, wenn der "
                   "Fan selbst schreibt")
        time.sleep(0.4)


def _reactivation_media(folder: str, user_uuid: str, zweck: str = "Reaktivierung") -> list[str]:
    """Waehlt EIN Selfie aus dem Ordner, das dieser Fan noch NICHT bekommen hat.
    Sind alle Bilder des Ordners schon geschickt, wird kein Bild angehaengt (nur Text),
    damit sich kein Bild wiederholt.

    Wird auch fuer den Trinkgeld-Dank benutzt. Die Merkliste (reactivation_sent) ist
    bewusst dieselbe: sie beantwortet die Frage "welches Bild hat dieser Fan schon
    von uns bekommen" - und die gilt unabhaengig vom Anlass.
    """
    if not folder:
        return []
    try:
        result = fanvue.list_folder_media(folder, size=50, media_type="image")
    except fanvue.FanvueError:
        return []
    imgs = [m["uuid"] for m in result.get("data", [])
            if m.get("status") == "ready" and m.get("uuid")]
    already = db.reactivation_sent_media(user_uuid)
    remaining = [u for u in imgs if u not in already]
    if not remaining:
        if imgs:
            db.log("info", "generate",
                   f"{zweck}: alle {len(imgs)} Bilder aus '{folder}' schon geschickt "
                   f"an {user_uuid} -> nur Text", "")
        return []
    return [random.choice(remaining)]


def _open_loop_hint(user_uuid: str) -> str:
    """Zusatz fuer den Reaktivierungs-Prompt: der aelteste offene Gespraechsfaden.

    Leer, wenn es keinen gibt oder die Funktion abgeschaltet ist - dann bleibt es
    beim bisherigen, allgemeinen Bezug auf das letzte Thema.
    """
    if not db.get_setting("memory_reactivation_use_loops", True):
        return ""
    try:
        # Gleicher Schalter wie beim Antwort-Prompt: steht der Fan auf 'on',
        # nutzt auch die Reaktivierung sein Gedaechtnis - sonst waere ein
        # Einzeltest nur halb wirksam.
        if not memory.enabled_for_uuid(user_uuid):
            return ""
        offen = memory.open_loops(memory.get(user_uuid))
    except Exception:  # noqa: BLE001
        return ""
    if not offen:
        return ""
    thema = str(offen[0].get("v") or "").strip()
    if not thema:
        return ""
    return (f" KONKRETER ANKNUEPFUNGSPUNKT fuer Punkt 2: \"{thema}\". Frage beilaeufig "
            f"und warm nach, wie es damit ausgegangen ist. Kein Verkauf. Wenn das Thema "
            f"gerade unpassend wirkt, ignoriere es und nimm ein anderes.")


def _generate_reactivation(chat: Any, me_uuid: str, messages_chrono: list,
                           has_media: bool, interactive: bool = False) -> tuple[str, str, str | None]:
    """Use the same re-engagement instructions and duplicate check on every attempt."""
    uuid = chat["user_uuid"]
    handle = chat["handle"] or ""
    system_prompt = chat["persona_override"] or db.get_setting("system_prompt", "")
    fan_notes = chat["notes"] or ""
    fan_memory = _fan_memory(uuid)
    # Persoenliche Anrede: NUR ein echter Vorname aus dem Anzeigenamen. NIEMALS das
    # Handle/@Username. Sieht der Anzeigename nach einem Handle aus (Ziffern, -, _, @,
    # sehr lang) oder ist er identisch mit dem Handle, wird KEIN Name verwendet.
    raw_name = (chat["display_name"] or "").strip()
    handle_l = (handle or "").strip().lower()
    looks_real = bool(raw_name and len(raw_name) <= 20
                      and not re.search(r"[\d_\-@]", raw_name)
                      and raw_name.lower() != handle_l)
    greet_name = raw_name if looks_real else ""
    if greet_name:
        name_hint = f" Sprich den Fan dabei DIREKT mit seinem Namen an: '{greet_name}'."
    else:
        name_hint = (" Es ist KEIN echter Vorname bekannt: verwende dann GAR KEINEN Namen "
                     "und keine namentliche Anrede.")
    lang = _fan_language(messages_chrono, me_uuid)
    examples = _reactivation_examples(greet_name, lang)
    # Struktur fest vorgeben: erst begruessen/Opener MIT ANREDE, dann Bezug aufs letzte Thema.
    structure = (
        "DIES IST EINE RE-ENGAGEMENT-NACHRICHT, weil der Fan eine Weile still/offline war. "
        "Setze NICHT einfach die vorherige (Rollenspiel-)Szene fort, als waere keine Zeit "
        "vergangen, und steige NICHT mitten in die Handlung ein. "
        "Verwende NIEMALS den @Username / das Handle / einen Benutzernamen als Anrede oder "
        "im Text. "
        "STRUKTUR (genau so): "
        "1) Beginne mit einer kurzen, warmen persoenlichen BEGRUESSUNG, die auffaengt, "
        "dass der Fan still war oder dass du an ihn denkst." + name_hint +
        " VARIIERE den Einstieg – benutze NICHT jedes Mal dieselbe Formulierung. "
        "Die folgenden sind nur zufaellige Ton-Beispiele (nicht woertlich kopieren, in der "
        "Sprache des Fans): " + examples + ". "
        "2) Danach nimm KURZ und beilaeufig Bezug auf euer letztes Thema, um es wieder "
        "aufleben zu lassen. Kurz, warm, kein Verkauf, keine explizite Fortsetzung der Szene, "
        "keine Standard-Floskel."
    )
    # Offener Faden als konkreter Anknuepfungspunkt. Genau hier zahlt sich das
    # Gedaechtnis am staerksten aus: "Wie war das Gespraech am Montag?" ist etwas
    # voellig anderes als ein generisches "wo bist du?".
    faden = _open_loop_hint(uuid)
    sys = (system_prompt + "\n\n" + db.get_setting("reactivation_prompt", "")
           + "\n\n" + structure + faden)
    banned = []
    if db.get_setting("anti_ai_enabled", True):
        last_out = ""
        for m in reversed(messages_chrono):
            if (m.get("sender") or {}).get("uuid", "") == me_uuid:
                last_out = m.get("text") or ""
                break
        banned = namefilter.extract_banned(last_out, chat["display_name"] or handle)
        # Der Anrede-Name soll in der Reaktivierung ausdruecklich vorkommen duerfen
        if greet_name:
            banned = [b for b in banned if b != greet_name.lower()]
    instruction = ("Du beginnst nach einer Pause ein neues Gespräch. Die letzte Fan-Nachricht "
                   "wurde bereits beantwortet. Schreibe einen neuen, kurzen Einstieg in der "
                   "Sprache des Fans. Wiederhole keine deiner bisherigen Nachrichten.")
    for attempt in range(2):
        generated = _generate(sys, messages_chrono, me_uuid, fan_notes, banned,
                              fan_memory=fan_memory, retry_delay=0 if interactive else None,
                              final_note=instruction)
        clean_text, note = guardrails.check_outgoing(generated, has_media=has_media)
        repeated_in_history = any(
            me_uuid and (msg.get("sender") or {}).get("uuid") == me_uuid
            and _same_message(clean_text, msg.get("text") or "")
            for msg in messages_chrono
        )
        if not repeated_in_history and not _repeats_sent_text(uuid, clean_text):
            return generated, clean_text, note
        diagnostic_log.record("autochat.reactivation.duplicate", user_uuid=uuid,
                              source="history" if repeated_in_history else "sent_draft",
                              action="hold" if attempt else "retry")
        if attempt == 0:
            instruction += " Der letzte Versuch war eine Kopie. Wähle einen anderen Einstieg und ein neues Thema."
    return generated, clean_text, " | ".join(filter(None, [note, _REPEAT_NOTE]))


def _create_reactivation_draft(chat: Any, me_uuid: str, folder: str,
                               manual: bool = False) -> None:
    uuid = chat["user_uuid"]
    handle = chat["handle"] or ""
    try:
        result = fanvue.list_messages(uuid, size=int(db.get_setting("history_messages", 15)),
                                      mark_as_read=False)
        messages_chrono = list(reversed(result.get("data", [])))
    except fanvue.FanvueError:
        messages_chrono = []
        diagnostic_log.record("autochat.reactivation.history_failed", user_uuid=uuid)
    _record_chat_history(uuid, me_uuid, messages_chrono, "reactivation", manual=manual,
                         last_inbound_uuid=chat["last_inbound_uuid"], last_inbound_at=chat["last_inbound_at"])
    anchor = next((msg.get("uuid") for msg in reversed(messages_chrono)
                   if (msg.get("sender") or {}).get("uuid") == uuid and msg.get("uuid")), None)
    media = _reactivation_media(folder, uuid)
    generated, clean_text, note = _generate_reactivation(chat, me_uuid, messages_chrono, bool(media))
    mode = _effective_mode(chat)
    # Manuell ausgeloest -> immer in die Freigabe (kein Delay), damit der Creator
    # die Nachricht sofort pruefen und senden kann.
    auto = (not manual) and (mode == "auto") and not note
    scheduled = None
    if auto:
        # eigener, laengerer Zufalls-Delay fuer Reaktivierungen (Minuten)
        dmin = int(db.get_setting("reactivation_delay_min_minutes", 15))
        dmax = int(db.get_setting("reactivation_delay_max_minutes", 45))
        lo, hi = (min(dmin, dmax), max(dmin, dmax))
        scheduled = time.time() + random.randint(lo * 60, max(hi, lo) * 60)
    tag = "Reaktivierung (manuell)" if manual else "Reaktivierung"
    draft_id = db.create_draft(
        user_uuid=uuid, handle=handle, display_name=chat["display_name"],
        incoming_text=_REACTIVATION_MARK, inbound_uuid=anchor, generated_text=generated,
        edited_text=clean_text, status="pending", auto_send=1 if auto else 0,
        scheduled_send_at=scheduled,
        guardrail_note=(tag + (" | " + note if note else "")),
        model=openrouter.resolve_model("chat")[0],
        ppv_media_uuids=json.dumps(media) if media else None,
    )
    diagnostic_log.record("autochat.draft.created", draft_id=draft_id, user_uuid=uuid,
                          source="reactivation", manual=manual, auto_send=auto,
                          scheduled_send_at=scheduled)
    db.log("info", "generate",
           f"Reaktivierungs-Draft #{draft_id} fuer {handle or uuid} "
           f"({'manuell/freigabe' if manual else ('auto' if auto else 'freigabe')}"
           f"{', +Bild' if media else ''})", "")


_prio2_clock = CharacterDict({'next_at': 0.0})


def _prio2_cycle_if_due() -> None:
    """Bearbeitet die Prio-2-Gruppe seltener (Intervall + Zufalls-Jitter)."""
    prio2_list = db.get_setting("prio2_custom_list_id", "")
    if not prio2_list:
        return
    now = time.time()
    if now < _prio2_clock['next_at']:
        return
    poll_cycle(custom_list_id=prio2_list)
    interval = float(db.get_setting("prio2_interval_minutes", 30)) * 60
    jitter_max = float(db.get_setting("prio2_jitter_minutes", 30))
    jitter = random.randint(60, max(60, int(jitter_max * 60)))
    _prio2_clock['next_at'] = time.time() + interval + jitter
    db.log("info", "poll", f"Prio-2-Gruppe bearbeitet · naechster Lauf in "
           f"{int((interval + jitter)/60)} Min", "")


# ------------------------------------------- Selbstheilung wartender Drafts
# Zwei Probleme, die Drafts in der Freigabe-Queue haengen lassen:
#   1. Der Fan hat inzwischen weitergeschrieben -> die Antwort passt nicht mehr.
#   2. Das Modell hat nichts/Unbrauchbares geliefert (leer, fremde Schrift,
#      Weigerung) -> der Draft ist unsendbar und bleibt einfach liegen.
# recheck_pending_cycle() laeuft regelmaessig ueber alle wartenden Drafts und
# behebt beides, begrenzt durch draft_max_regen.

# Guardrail-Notizen, die sich durch eine Neugenerierung heilen LASSEN.
_REGENERABLE_NOTES = (
    "leere antwort",
    "fremdsprachige schriftzeichen",
    "modell-weigerung",
    "erfundener plattform",
    "zeit-widerspruch",
    "denkprozess des modells",
    "eckige klammern",
    "rohausgabe des modells",
)

# Manche Blockaden bekommen ein eigenes, engeres Neuversuch-Limit. Bei eckigen
# Klammern lohnt langes Wiederholen nicht: liefert das Modell dreimal in Folge
# Klammern, tut es das mit hoher Wahrscheinlichkeit auch beim zehnten Mal.
_EIGENE_LIMITS = {"eckige klammern": "bracket_max_regen"}


def _max_regen_for(draft: Any) -> int:
    """Wie viele Neuversuche stehen diesem Entwurf zu?"""
    note = (draft["guardrail_note"] or "").lower()
    for kennung, setting in _EIGENE_LIMITS.items():
        if kennung in note:
            return int(db.get_setting(setting, 3))
    return int(db.get_setting("draft_max_regen", 10))
# Diese Notiz braucht menschliche Augen - nie automatisch neu generieren.
_HUMAN_ONLY_NOTES = ("eskalations-stichwort",)

# Guardrails, die einen Entwurf blockieren, aber NICHT durch eine
# Neugenerierung heilbar sind - hier hilft nur Handarbeit.
_MANUAL_ONLY_NOTES = (
    _REPEAT_NOTE.lower(),
    "verbotenes wort",
    "erfundene preisangabe",
    "kündigt",          # "Kuendigt ... an, es haengt aber kein Content an"
    "kuendigt",
)

# Alles, was ueberhaupt eine Blockade darstellt. Notizen wie "PPV · Bildanfrage
# ..." oder "Reaktivierung" sind dagegen rein informativ - solche Entwuerfe
# warten normal auf die Freigabe und sind NICHT festgefahren.
_BLOCKING_NOTES = _REGENERABLE_NOTES + _HUMAN_ONLY_NOTES + _MANUAL_ONLY_NOTES


def _stuck_reason(draft: Any, max_regen: int) -> Optional[str]:
    """Warum kommt dieser Entwurf ohne Zutun nicht mehr weiter?

    Rueckgabe: Klartext-Grund, oder None wenn er sich noch selbst loest bzw.
    ganz normal auf die Freigabe wartet.

    Wichtig: Die Meldung darf NICHT allein am erreichten Neuversuch-Limit
    haengen. Blockaden, die gar nicht erst wiederholt werden (Eskalation,
    verbotenes Wort, erfundener Preis), erreichen dieses Limit nie - und
    blieben damit fuer immer stumm in der Queue liegen.
    """
    note = (draft["guardrail_note"] or "").strip()
    low = note.lower()

    if any(k in low for k in _HUMAN_ONLY_NOTES):
        return "Eskalations-Stichwort – wird bewusst nie automatisch beantwortet"
    if any(k in low for k in _MANUAL_ONLY_NOTES):
        return note
    if _is_broken(draft):
        limit = _max_regen_for(draft)    # eigener Grenzwert je nach Grund
        if (draft["regen_count"] or 0) >= limit:
            return f"{limit} automatische Neuversuche ohne Erfolg"
        return None                      # wird noch wiederholt
    if any(k in low for k in _BLOCKING_NOTES):
        return note                      # blockiert, aber nicht wiederholbar
    return None                          # informative Notiz oder gar keine


def requires_manual_intervention(draft: Any) -> bool:
    """A blocked draft or a stale reply that cannot regenerate itself."""
    if _stuck_reason(draft, _max_regen_for(draft)):
        return True
    if not draft["stale_note"]:
        return False
    return (_draft_is_edited(draft)
            or not db.get_setting("draft_regen_on_stale", True)
            or (draft["regen_count"] or 0) >= int(db.get_setting("draft_max_regen", 10)))


def _is_broken(draft: Any) -> bool:
    """Draft unsendbar, aber durch Neugenerierung reparierbar?"""
    note = (draft["guardrail_note"] or "").lower()
    if _REPEAT_NOTE.lower() in note or any(k in note for k in _HUMAN_ONLY_NOTES):
        return False
    if not (draft["generated_text"] or "").strip():
        return True
    return any(k in note for k in _REGENERABLE_NOTES)


def _draft_is_edited(draft: Any) -> bool:
    """Hat der Mensch den Text angefasst? Dann nie ueberschreiben."""
    try:
        if draft["user_edited"]:
            return True
    except (IndexError, KeyError):  # Spalte fehlt in sehr alten DBs
        pass
    return False


def _fetch_history(user_uuid: str) -> list:
    """Aktueller Chatverlauf (alt -> neu) direkt aus Fanvue."""
    history_n = int(db.get_setting("history_messages", 15))
    result = fanvue.list_messages(user_uuid, size=max(history_n, 5), mark_as_read=False)
    chrono = list(reversed(result.get("data", [])))
    # Auch hier mitschreiben: der Recheck-Zyklus sieht oft Nachrichten, die der
    # normale Durchlauf nie zu Gesicht bekommt (z.B. eigene, bereits gesendete).
    memory.store_history(user_uuid, chrono, _me_uuid())
    return chrono


def _newer_fan_messages(draft: Any, messages_chrono: list, me_uuid: str) -> list:
    """Fan-Nachrichten, die NACH der vom Draft beantworteten Nachricht kamen.

    Ohne gespeicherte inbound_uuid (Drafts aus der Zeit vor diesem Feature)
    wird auf einen Textvergleich mit der letzten Fan-Nachricht ausgewichen.
    """
    if not messages_chrono:
        return []
    anchor = None
    try:
        anchor = draft["inbound_uuid"]
    except (IndexError, KeyError):
        anchor = None

    if anchor:
        idx = next((i for i, m in enumerate(messages_chrono) if m.get("uuid") == anchor), None)
    else:
        old = (draft["incoming_text"] or "").strip()
        idx = next((i for i, m in enumerate(messages_chrono)
                    if old and (m.get("text") or "").strip() == old
                    and (m.get("sender") or {}).get("uuid", "") != me_uuid), None)
    if idx is None:
        # Older drafts or a long conversation can put the anchor outside the window.
        tail = [m for m in messages_chrono if (memory._msg_epoch(m) or 0) > draft["created_at"]]
    else:
        tail = messages_chrono[idx + 1:]

    if _is_reactivation(draft):
        return [m for m in tail if (m.get("sender") or {}).get("uuid") == draft["user_uuid"]]
    return [m for m in tail if (m.get("sender") or {}).get("uuid", "") != me_uuid]


def _cancel_reactivation_if_answered(draft, newer: list) -> bool:
    if not newer or not _is_reactivation(draft):
        return False
    if db.save_regeneration(draft, dict(status="rejected", auto_send=0, scheduled_send_at=None,
                                        error="Fan hat zwischenzeitlich geantwortet")):
        diagnostic_log.record("autochat.reactivation.cancelled", user_uuid=draft["user_uuid"],
                              draft_id=draft["id"], source="history", inbound_uuid=newer[-1].get("uuid"))
    return True


def regenerate_draft(draft_id: int, reason: str = "", interactive: bool = False) -> bool:
    """Erzeugt den Text eines wartenden Drafts neu - mit FRISCHEM Verlauf.

    Nutzt bewusst denselben _generate()-Pfad wie die Erstgenerierung, damit
    Anti-AI-Regeln, Namens-Filter und Sprach-Anker auch hier greifen.
    Ein PPV-Anhang bleibt erhalten; nur die Bildunterschrift wird neu getextet.
    interactive=True -> keine Wartepausen zwischen Modell-Versuchen (GUI).
    Rueckgabe: True, wenn brauchbarer Text erzeugt wurde.
    """
    draft = db.get_draft(draft_id)
    if not draft or draft["status"] != "pending":
        return False

    user_uuid = draft["user_uuid"]
    handle = draft["handle"] or user_uuid
    try:
        messages_chrono = _fetch_history(user_uuid)
    except fanvue.FanvueError as exc:
        db.log("error", "generate", f"Regenerate: Verlauf nicht ladbar ({handle})", str(exc))
        db.update_draft(draft_id, last_check_at=time.time())
        return False
    return _regenerate_from_history(draft, messages_chrono, reason, interactive)


def _regenerate_from_history(draft, messages_chrono, reason, interactive=False):
    draft_id = draft["id"]
    user_uuid = draft["user_uuid"]
    handle = draft["handle"] or user_uuid
    me_uuid = _me_uuid()
    now = time.time()
    _record_chat_history(user_uuid, me_uuid, messages_chrono, "regeneration", draft_id=draft_id,
                         inbound_uuid=draft["inbound_uuid"], was_reactivation=_is_reactivation(draft),
                         interactive=interactive)
    if not messages_chrono:
        db.update_draft(draft_id, last_check_at=now)
        return False

    chat = db.get_chat(user_uuid)
    newer = _newer_fan_messages(draft, messages_chrono, me_uuid)
    if _cancel_reactivation_if_answered(draft, newer):
        return False
    reactivation = _is_reactivation(draft)
    system_prompt = db.get_setting("system_prompt", "")
    fan_notes = ""
    if chat:
        if chat["persona_override"]:
            system_prompt = chat["persona_override"]
        fan_notes = chat["notes"] or ""

    banned: list[str] = []
    if not reactivation and db.get_setting("anti_ai_enabled", True):
        last_out = ""
        for m in reversed(messages_chrono):
            if (m.get("sender") or {}).get("uuid", "") == me_uuid:
                last_out = m.get("text") or ""
                break
        banned = namefilter.extract_banned(
            last_out, draft["display_name"] or draft["handle"] or "")

    is_ppv = bool(draft["is_ppv"])
    task = "caption" if is_ppv else "chat"
    if is_ppv:
        system_prompt = (f"{system_prompt}\n\n{db.get_setting('ppv_sales_prompt', '')}\n\n"
                         "Der Content haengt der Nachricht bereits als kaufbarer Anhang an. "
                         "Schreibe NUR eine kurze Bildunterschrift (1-2 Saetze). Keine "
                         "Preisangabe, keine Platzhalter, keine Regieanweisungen.")

    # Letzte Fan-Nachricht als neuer Bezugspunkt
    last_fan = next((m for m in reversed(messages_chrono)
                     if (m.get("sender") or {}).get("uuid", "") != me_uuid), None)

    if reactivation:
        count = (draft["regen_count"] or 0) + 1
        attempt_uuid = draft["inbound_uuid"]
    else:
        count = _attempts_for_message(draft, last_fan or {}) + 1
        attempt_uuid = last_fan.get("uuid") if last_fan else draft["inbound_uuid"]
    try:
        has_media = is_ppv or bool(json.loads(draft["ppv_media_uuids"] or "[]"))
        if reactivation and not is_ppv:
            generated, clean_text, note = _generate_reactivation(
                chat, me_uuid, messages_chrono, has_media, interactive)
        else:
            generated = _generate(system_prompt, messages_chrono, me_uuid, fan_notes, banned,
                                  task=task, retry_delay=0 if interactive else None,
                                  fan_memory=_fan_memory(user_uuid))
            if is_ppv:
                generated = re.sub(r"(?i)\bsets?\b", "PPV", generated)
            clean_text, note = guardrails.check_outgoing(generated, has_media=has_media)
    except Exception as exc:  # noqa: BLE001 - nie den Zyklus abbrechen
        db.log("error", "generate", f"Regenerate fehlgeschlagen ({handle})", str(exc))
        db.save_regeneration(draft, dict(last_check_at=now, last_regen_at=now,
                                         regen_count=count, regen_inbound_uuid=attempt_uuid))
        return False

    # Eine Eskalation bleibt auch bei späteren Neuversuchen freigabepflichtig.
    escalation_notes = [part for part in (draft["guardrail_note"] or "").split(" | ")
                        if "eskalations-stichwort" in part.lower()]
    for message in newer:
        keyword = guardrails.incoming_needs_escalation(message.get("text") or "")
        if keyword:
            escalation_notes.append(f"Eskalations-Stichwort '{keyword}' -> bitte manuell pruefen")
            break
    if escalation_notes:
        note = " | ".join(dict.fromkeys(filter(None, [note, *escalation_notes])))
    ok = bool((generated or "").strip()) and not note

    fields: dict[str, Any] = {
        "generated_text": generated,
        "guardrail_note": note,
        "regen_count": count,
        "regen_inbound_uuid": attempt_uuid,
        "scheduled_send_at": None,
        "auto_send": -1 if draft["auto_send"] == -1 else 0,
        "last_regen_at": now,
        "last_check_at": now,
        "stale_note": None,
        "error": None,
    }
    # Wieder brauchbar? Dann die Melde-Sperre loesen, damit ein spaeterer
    # erneuter Blocker wieder auf dem Handy landet.
    if ok or attempt_uuid != draft["inbound_uuid"]:
        fields["notified_at"] = None
    # Bezugspunkt mitziehen, damit der Draft nicht sofort wieder als veraltet gilt
    if last_fan is not None and not reactivation:
        fields["incoming_text"] = (last_fan.get("text") or "").strip()
    fields["inbound_uuid"] = attempt_uuid if newer else draft["inbound_uuid"]
    # Bearbeiteten Text NIE ueberschreiben (Nutzerentscheidung)
    if not _draft_is_edited(draft):
        fields["edited_text"] = clean_text

    # Auto-Send NEU bewerten statt den alten Wert zu uebernehmen.
    #
    # Grund: Schlaegt bei der ERSTgenerierung ein Guardrail an, wird auto_send
    # auf 0 gesetzt. Wuerde man das hier nur fortschreiben, bliebe ein Entwurf
    # dauerhaft in der Freigabe haengen - auch wenn der zweite Versuch
    # einwandfrei ist. Ein misslungener erster Anlauf soll die Antwort aber
    # nicht fuer immer aufhalten.
    #
    # Zwei Faelle bleiben bewusst in der Freigabe:
    #   - Eskalations-Stichwort: braucht menschliche Augen, egal wie sauber
    #     der Text aussieht.
    #   - Vom Menschen bearbeitet: wer den Text angefasst hat, will ihn auch
    #     selbst freigeben.
    #   - Manuell angestossen: wer in der Queue auf "Neu generieren" klickt,
    #     sitzt gerade davor und will den Text ansehen, nicht 30 Sekunden
    #     spaeter ueberrascht werden.
    if reactivation:
        manual = "Reaktivierung (manuell)" in (draft["guardrail_note"] or "")
        tag = "Reaktivierung (manuell)" if manual else "Reaktivierung"
        fields["guardrail_note"] = " | ".join(filter(None, [tag, note]))
        if (draft["auto_send"] == 1 and ok and not manual and not interactive
                and not _draft_is_edited(draft) and _effective_mode(chat) == "auto"):
            fields["auto_send"] = 1
            fields["scheduled_send_at"] = draft["scheduled_send_at"]
    elif (draft["auto_send"] != -1 and ok and not interactive and _effective_mode(chat) == "auto"
            and not _draft_is_edited(draft)):
        delay_min = int(db.get_setting("send_delay_min_seconds", 20))
        delay_max = int(db.get_setting("send_delay_max_seconds", 90))
        fields["auto_send"] = 1
        fields["scheduled_send_at"] = now + random.randint(
            min(delay_min, delay_max), max(delay_min, delay_max))

    if not db.save_regeneration(draft, fields):
        return False
    diagnostic_log.record("autochat.draft.regenerated", draft_id=draft_id, user_uuid=user_uuid,
                          was_reactivation=_is_reactivation(draft),
                          is_reactivation=fields.get("incoming_text", draft["incoming_text"]) == _REACTIVATION_MARK,
                          inbound_uuid=fields["inbound_uuid"], regen_count=count,
                          auto_send=fields["auto_send"], scheduled_send_at=fields["scheduled_send_at"],
                          usable=ok)
    db.log("info" if ok else "warn", "generate",
           f"Draft #{draft_id} neu generiert (Versuch {count}) für {handle}"
           + ("" if ok else f" – weiterhin blockiert: {note}"),
           reason)
    return ok


def recheck_pending_cycle() -> None:
    """Prueft wartende Drafts auf Aktualitaet und repariert kaputte.

    Laeuft im normalen Poll-Loop, arbeitet aber nur Drafts ab, deren letzte
    Pruefung laenger als draft_recheck_interval_seconds zurueckliegt.
    """
    if not db.get_setting("draft_recheck_enabled", True):
        return
    if not fanvue.is_connected():
        return

    interval = float(db.get_setting("draft_recheck_interval_seconds", 180))
    max_regen = int(db.get_setting("draft_max_regen", 10))
    regen_on_stale = bool(db.get_setting("draft_regen_on_stale", True))
    me_uuid = _me_uuid()
    now = time.time()

    for draft in db.drafts_due_for_recheck(now, interval):
        draft_id = draft["id"]
        handle = draft["handle"] or draft["user_uuid"]
        count = draft["regen_count"] or 0
        try:
            messages_chrono = _fetch_history(draft["user_uuid"])
        except fanvue.FanvueError as exc:
            db.update_draft(draft_id, last_check_at=time.time())
            db.log("warn", "poll", f"Recheck: Verlauf nicht ladbar ({handle})", str(exc))
            continue

        newer = _newer_fan_messages(draft, messages_chrono, me_uuid)
        broken = _is_broken(draft)
        _record_chat_history(draft["user_uuid"], me_uuid, messages_chrono, "recheck",
                             draft_id=draft_id, inbound_uuid=draft["inbound_uuid"],
                             is_reactivation=_is_reactivation(draft), broken=broken,
                             newer_message_uuids=[msg.get("uuid") for msg in newer])

        # --- Fall 1: veraltet (Fan hat weitergeschrieben) ---
        if _cancel_reactivation_if_answered(draft, newer):
            continue
        if newer:
            count = _attempts_for_message(draft, newer[-1])
            preview = " | ".join((m.get("text") or "").strip()[:80]
                                 for m in newer if (m.get("text") or "").strip())
            stale = (f"Veraltet: {len(newer)} neue Fan-Nachricht"
                     f"{'en' if len(newer) != 1 else ''} seit dieser Antwort"
                     + (f" – „{preview[:200]}“" if preview else ""))
            edited = _draft_is_edited(draft)
            if regen_on_stale and not edited and count < max_regen:
                # Auto-Send stoppen, solange neu generiert wird
                db.update_draft(draft_id, scheduled_send_at=None, stale_note=stale)
                _regenerate_from_history(draft, messages_chrono, stale)
            else:
                why = ("manuell bearbeitet – bitte selbst entscheiden" if edited else
                       f"Limit von {max_regen} Neuversuchen erreicht" if count >= max_regen
                       else "Auto-Neugenerierung deaktiviert")
                db.update_draft(draft_id, last_check_at=time.time(),
                                scheduled_send_at=None,
                                stale_note=f"{stale} ({why})")
                db.log("info", "poll", f"Draft #{draft_id} veraltet ({handle}): {why}", stale)
            time.sleep(0.4)
            continue

        # --- Fall 2: reparierbar kaputt -> neuen Versuch starten ---
        # Das Limit haengt am Grund: eckige Klammern bekommen nur 3 Versuche.
        limit = _max_regen_for(draft)
        if broken and not _draft_is_edited(draft) and count < limit:
            _regenerate_from_history(draft, messages_chrono,
                                     f"Auto-Retry: {draft['guardrail_note'] or 'leerer Text'}")
            time.sleep(0.4)
            continue

        # --- Fall 3: festgefahren? ---
        # Bewusst NICHT nur bei erreichtem Neuversuch-Limit: Blockaden, die gar
        # nicht wiederholt werden (Eskalation, verbotenes Wort, erfundener
        # Preis), erreichen dieses Limit nie und blieben sonst stumm liegen.
        grund = _stuck_reason(draft, limit)
        db.update_draft(draft_id, last_check_at=time.time(),
                        **({} if newer else {"stale_note": None}))
        if grund and not draft["notified_at"]:
            # Genau einmal melden: notified_at ist der Riegel dagegen, dass
            # derselbe Draft alle 3 Minuten erneut aufs Handy kommt.
            db.update_draft(draft_id, notified_at=time.time(), error=grund)
            db.log("warn", "generate",
                   f"Draft #{draft_id} ({handle}) hängt fest: {grund}",
                   draft["guardrail_note"] or "")
            try:
                notify.notify_blocked_draft(db.get_draft(draft_id), limit, grund)
            except Exception as exc:  # noqa: BLE001 - nie den Zyklus abbrechen
                db.log("error", "notify", "Telegram-Meldung fehlgeschlagen", str(exc))


# ------------------------------------------------------------- Update-Pruefung
def update_check_cycle() -> None:
    """Prueft in grossem Abstand, ob eine neue Version veroeffentlicht wurde.

    Laeuft im normalen Loop mit, drosselt sich aber selbst ueber den
    Zeitstempel der letzten Pruefung (Standard: alle 6 Stunden).
    """
    try:
        if not updater.is_due():
            return
        before = updater.cached_state().get("latest")
        state = updater.check(fetch=True)
        if state.get("error"):
            db.log("warn", "update", "Update-Pruefung fehlgeschlagen", str(state["error"])[:300])
            return
        if not state.get("update_available"):
            return
        latest = state.get("latest")
        db.log("info", "update",
               f"Neue Version verfuegbar: {latest} (installiert: {state.get('current')})",
               " · ".join(state.get("changelog", [])[:5]))
        # Nur beim ERSTEN Auftauchen melden, nicht bei jeder Pruefung erneut
        if latest and latest != before and db.get_setting("update_notify_telegram", True):
            _notify_update(state)
    except Exception as exc:  # noqa: BLE001 - nie den Loop abbrechen
        db.log("error", "update", "Update-Pruefung abgebrochen", str(exc))


def _notify_update(state: dict) -> None:
    import html as _html
    lines = [
        "🆕 <b>Neue Version verfügbar</b>",
        "",
        f"Installiert: <b>{_html.escape(str(state.get('current', '?')))}</b>",
        f"Verfügbar:  <b>{_html.escape(str(state.get('latest', '?')))}</b>",
    ]
    changes = state.get("changelog") or []
    if changes:
        lines.append("\n<b>Änderungen:</b>")
        lines += [f"• {_html.escape(c)}" for c in changes[:8]]
        if len(changes) > 8:
            lines.append(f"… und {len(changes) - 8} weitere")
    lines.append("\nInstallieren über den Knopf auf dem Dashboard.")
    notify.send("\n".join(lines))


# ---------------------------------------------------------------- Loop-Steuerung
@autochat_automation()
def _loop() -> None:
    """Hauptschleife des Workers.

    ALLES steht im Schutzbereich - auch das Lesen des Intervalls und das
    Warten. Frueher lagen beide ausserhalb: warf `db.get_setting` (etwa bei
    kurzzeitig gesperrter SQLite-Datei) oder das Logging im Fehlerzweig, verliess
    die Schleife den Thread lautlos. Der Bot stand dann still, waehrend das
    Dashboard weiter "laeuft" anzeigte.
    """
    while not _worker_state().stop.is_set():
        interval = 60.0
        try:
            if db.get_setting("bot_running", False):
                if _within_active_hours():
                    poll_cycle()  # Prio 1: jeder Zyklus
                    _prio2_cycle_if_due()
                    reactivation_cycle()
                    # Gespraechsgedaechtnis verdichten. Drosselt sich selbst ueber
                    # den Mindestabstand je Fan und die Obergrenze pro Durchlauf.
                    memory.cycle()
                    # Wartende Drafts pflegen (veraltet? kaputt?) - drosselt sich
                    # selbst ueber last_check_at, laeuft also faktisch alle 3 Min.
                    recheck_pending_cycle()
                send_due_cycle()  # faellige Sends auch ausserhalb aktiver Zeiten? -> nein, geprueft drin
                # Unabhaengig von den aktiven Zeiten und vom Fanvue-Login:
                # betrifft nur das Programm selbst, nicht den Chatbetrieb.
                update_check_cycle()
                _status["last_error"] = None
            _status["last_poll"] = time.time()
            _status["cycles"] += 1
        except fanvue.NotAuthenticated as exc:
            _status["last_error"] = str(exc)
        except BaseException as exc:  # noqa: BLE001 - der Thread darf NIE sterben
            _status["last_error"] = str(exc)
            try:
                db.log("error", "system", "Poller-Fehler", str(exc))
            except Exception:  # noqa: BLE001 - Logging darf nicht mitreissen
                pass
        # Intervall lesen und warten - ebenfalls abgesichert
        try:
            interval = max(15.0, float(db.get_setting("poll_interval_seconds", 60)))
        except Exception:  # noqa: BLE001
            interval = 60.0
        try:
            _worker_state().stop.wait(interval)
        except Exception:  # noqa: BLE001
            time.sleep(interval)
    _status["stopped_at"] = time.time()


# ------------------------------------------------------------------- Waechter
# Selbst eine sturzsichere Schleife hilft nicht gegen einen Thread, der aus
# anderen Gruenden verschwindet. Der Waechter ist bewusst winzig: er prueft nur,
# ob der Worker noch lebt, und holt ihn zurueck.
_watchdog: threading.Thread | None = None
_WATCHDOG_INTERVAL = 60.0


def is_alive() -> bool:
    return bool(_worker_state().thread and _worker_state().thread.is_alive())


def _watchdog_loop() -> None:
    while not _worker_state().stop.is_set():
        try:
            state = _worker_state()
            with state.lock:
                if not state.stop.is_set() and not (state.comments and state.comments.is_alive()):
                    _start_comments_thread(state)
            if not _worker_state().stop.is_set() and not is_alive():
                db.log("error", "system",
                       "Worker war gestoppt – wird automatisch neu gestartet",
                       f"letzter Durchlauf: {_status.get('last_poll')} · "
                       f"letzter Fehler: {_status.get('last_error')}")
                _status["restarts"] = int(_status.get("restarts", 0)) + 1
                _start_thread()
                try:
                    from . import notify
                    notify.send(
                        "⚠️ <b>Bot-Worker war stehengeblieben</b>\n\n"
                        "Er wurde automatisch neu gestartet. Nachrichten in der "
                        "Zwischenzeit werden jetzt nachgeholt.")
                except Exception:  # noqa: BLE001
                    pass
        except BaseException:  # noqa: BLE001 - der Waechter erst recht nicht
            pass
        _worker_state().stop.wait(_WATCHDOG_INTERVAL)


def _start_thread() -> None:
    state = _worker_state()
    state.thread = CharacterThread(target=_loop, name="fanvue-poller", daemon=True)
    state.thread.start()


def _start_comments_thread(state: WorkerState) -> None:
    state.comments = CharacterThread(target=fanvue_comments.run_worker, args=(state.stop,),
                                     name="fanvue-comments", daemon=True)
    state.comments.start()


def start() -> None:
    state = _worker_state()
    with state.lock:
        if is_alive():
            return
        if any(t and t.is_alive() for t in (state.thread, state.watchdog, state.comments)):
            raise RuntimeError('Previous character worker has not stopped yet')
        state.stop.clear()
        memory.reset_stale_backfills()
        _start_thread()
        _start_comments_thread(state)
        state.watchdog = CharacterThread(target=_watchdog_loop, name="fanvue-watchdog",
                                         daemon=True)
        state.watchdog.start()
        db.log("info", "system", "Worker gestartet")


def stop() -> None:
    state = _worker_state()
    with state.lock:
        state.stop.set()
    for worker in (state.thread, state.watchdog, state.comments):
        if worker and worker is not threading.current_thread():
            worker.join(timeout=5)
    db.log("info", "system", "Worker gestoppt")
