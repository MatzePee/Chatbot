"""SQLite-Datenbank-Layer.

Bewusst mit dem Standard-Modul sqlite3 gehalten, damit keine zusaetzlichen
Abhaengigkeiten noetig sind. Die DB-Datei liegt im Projektordner (data/bot.db).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from typing import Any, Optional

DATA_DIR = os.environ.get('MP_AUTOCHAT_DATA_DIR') or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
DB_PATH = os.path.join(DATA_DIR, "bot.db")

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


def _connect() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    from .sqlite_layout import configure
    try:
        configure(conn.cursor())
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn
    except BaseException:
        conn.close()
        raise


_character_connections: dict[tuple[str, str], sqlite3.Connection] = {}


def _character_owner():
    from autoposter.workspaces import current_character
    return current_character()


def get_conn() -> sqlite3.Connection:
    global _conn
    owner = _character_owner()
    if owner is None and os.environ.get('MP_CHARACTERS_ENABLED') == '1':
        from autoposter.workspaces import is_control_context, CharacterBoundaryError
        if not is_control_context():
            raise CharacterBoundaryError('Character context required for AutoChat database access')
    if owner is not None:
        # Storage-level ownership also scopes raw SQL used by memory and PPV.
        # The absolute root is part of the cache key (tests / restore / profiles).
        root = os.path.abspath(DATA_DIR)
        key = (root, str(owner))
        with _lock:
            if key not in _character_connections:
                directory = os.path.join(root, 'characters', str(owner))
                os.makedirs(directory, mode=0o700, exist_ok=True)
                path = os.path.join(directory, 'bot.db')
                conn = sqlite3.connect(path, check_same_thread=False)
                os.chmod(path, 0o600)
                conn.row_factory = sqlite3.Row
                from .sqlite_layout import configure
                try:
                    configure(conn.cursor())
                except BaseException:
                    conn.close()
                    raise
                conn.execute('PRAGMA foreign_keys=ON')
                conn.execute('CREATE TABLE IF NOT EXISTS workspace_owner (id TEXT PRIMARY KEY)')
                rows = conn.execute('SELECT id FROM workspace_owner').fetchall()
                if rows and (len(rows) != 1 or rows[0]['id'] != str(owner)):
                    conn.close()
                    raise ValueError('AutoChat database ownership mismatch')
                if not rows:
                    conn.execute('INSERT INTO workspace_owner(id) VALUES (?)', (str(owner),))
                    conn.commit()
                _character_connections[key] = conn
                init_db()
            return _character_connections[key]
    if _conn is None:
        _conn = _connect()
    return _conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS fanvue_comment_replies (
    account_uuid TEXT NOT NULL,
    comment_uuid TEXT NOT NULL,
    post_uuid    TEXT NOT NULL,
    text         TEXT NOT NULL,
    status       TEXT NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (account_uuid, comment_uuid)
);

-- OAuth-Tokens (einzeiliger Store, id=1)
CREATE TABLE IF NOT EXISTS tokens (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    access_token   TEXT,
    refresh_token  TEXT,
    expires_at     REAL,      -- unix ts, wann der access_token ablaeuft
    scope          TEXT,
    account_uuid   TEXT,
    account_handle TEXT,
    updated_at     REAL
);

-- Pro-Fan-Zustand und Overrides
CREATE TABLE IF NOT EXISTS chats (
    user_uuid            TEXT PRIMARY KEY,
    handle               TEXT,
    display_name         TEXT,
    bot_enabled          INTEGER DEFAULT 1,   -- Bot fuer diesen Chat aktiv?
    mode_override        TEXT,                -- NULL=global, 'approval' oder 'auto'
    persona_override     TEXT,                -- optionaler eigener System-Prompt
    notes                TEXT,                -- Fakten/Gedaechtnis ueber den Fan
    last_inbound_uuid    TEXT,                -- letzte verarbeitete eingehende Nachricht
    last_inbound_at      REAL,                -- Zeit der letzten Fan-Nachricht (fuer Reaktivierung)
    last_reactivation_at REAL,                -- letzte proaktive Reaktivierung
    reactivation_streak  INTEGER DEFAULT 0,   -- unbeantwortete Reaktivierungen in Folge
    memory_mode          TEXT DEFAULT '',     -- ''=global, 'on'=immer, 'off'=nie
    last_seen_at         REAL,
    updated_at           REAL
);

-- Generierte Antworten (Entwuerfe). Auch Auto-Send laeuft ueber diese Tabelle.
CREATE TABLE IF NOT EXISTS drafts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_uuid         TEXT NOT NULL,
    handle            TEXT,
    display_name      TEXT,
    incoming_text     TEXT,                  -- worauf geantwortet wird
    generated_text    TEXT,                  -- roher LLM-Output
    edited_text       TEXT,                  -- vom User bearbeitete Fassung
    status            TEXT DEFAULT 'pending',-- pending|approved|sent|rejected|failed|blocked
    auto_send         INTEGER DEFAULT 0,     -- 1 = Auto-Modus, sendet automatisch faellig
    scheduled_send_at REAL,                  -- ab wann senden (Auto-Modus)
    guardrail_note    TEXT,                  -- Hinweis, falls Guardrail angeschlagen hat
    model             TEXT,
    error             TEXT,
    created_at        REAL,
    sent_at           REAL,
    sent_message_uuid TEXT,
    is_ppv            INTEGER DEFAULT 0,
    ppv_folder        TEXT,
    ppv_media_uuids   TEXT,                  -- JSON-Liste von Media-UUIDs
    ppv_price_cents   INTEGER,
    ppv_preview_uuid  TEXT,
    -- Selbstheilung wartender Drafts (Recheck-Zyklus)
    inbound_uuid      TEXT,                  -- Fanvue-UUID der beantworteten Fan-Nachricht
    regen_inbound_uuid TEXT,                 -- Fan-Nachricht des letzten Generierungsversuchs
    regen_count       INTEGER DEFAULT 0,     -- wie oft bereits neu generiert wurde
    last_regen_at     REAL,                  -- letzte Neugenerierung
    last_check_at     REAL,                  -- letzte Aktualitaetspruefung
    stale_note        TEXT,                  -- gesetzt, wenn neuere Fan-Nachrichten vorliegen
    user_edited       INTEGER DEFAULT 0,     -- 1 = manuell bearbeitet, nie ueberschreiben
    notified_at       REAL                   -- wann per Telegram gemeldet (verhindert Doppelmeldung)
);

-- Audit-Log
CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL,
    level      TEXT,      -- info|warn|error
    category   TEXT,      -- poll|generate|send|oauth|guardrail|system
    message    TEXT,
    detail     TEXT
);

-- PPV: Ordner-Konfiguration (Fanvue-Vault-Ordner werden per NAME adressiert)
CREATE TABLE IF NOT EXISTS ppv_folders (
    name               TEXT PRIMARY KEY,
    enabled            INTEGER DEFAULT 0,   -- darf im Chat als PPV verkauft werden?
    price_cents        INTEGER DEFAULT 500, -- Verkaufspreis in Cent (min. 300 = $3)
    tags               TEXT DEFAULT '',     -- Ordner-Tags (kommagetrennt)
    preview_media_uuid TEXT,                -- Vorschaubild fuer die PPV-Nachricht
    request_only       INTEGER DEFAULT 0,   -- nur auf explizite Anfrage anbieten
    media_kind         TEXT DEFAULT 'image',-- 'image' | 'video' | 'mixed' (manuell gepflegt)
    thumbs_json        TEXT,                -- gecachte Vorschaubilder (JSON) fuer die Uebersicht
    thumbs_cached_at   REAL,                -- Zeitpunkt des Thumbnail-Caches
    updated_at         REAL
);

-- PPV: Verkaufs-Zustand pro Subscriber
CREATE TABLE IF NOT EXISTS ppv_state (
    user_uuid            TEXT PRIMARY KEY,
    last_ppv_at          REAL,
    outbound_since_ppv   INTEGER DEFAULT 0,
    unpurchased_streak   INTEGER DEFAULT 0,
    sexual_streak        INTEGER DEFAULT 0,
    offered_sets         TEXT DEFAULT '[]',   -- JSON-Liste angebotener Ordner
    purchased_sets       TEXT DEFAULT '[]',   -- JSON-Liste gekaufter Ordner
    last_purchase_marker TEXT,                -- letzter erkannter Kauf (ISO-String)
    updated_at           REAL
);

-- PPV: pro Medium (Bild) eigene Tags + Analyse-Status
CREATE TABLE IF NOT EXISTS ppv_media (
    media_uuid   TEXT PRIMARY KEY,
    folder_name  TEXT,
    tags         TEXT DEFAULT '',     -- eigene Tags (kommagetrennt)
    fanvue_tags  TEXT DEFAULT '',     -- von Fanvue-KI erkannte Tags (fuer Matching)
    analyzed     INTEGER DEFAULT 0,   -- 1 = per LLM analysiert
    media_type   TEXT,
    updated_at   REAL
);

-- PPV: einzelne Angebote (jede gesendete PPV-Nachricht) fuer Conversion-Tracking
CREATE TABLE IF NOT EXISTS ppv_offers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_uuid    TEXT,
    handle       TEXT,
    folder       TEXT,
    price_cents  INTEGER,
    media_count  INTEGER,
    message_uuid TEXT,                 -- UUID der gesendeten Fanvue-Nachricht
    sent_at      REAL,
    purchased    INTEGER DEFAULT 0,
    purchased_at REAL
);

-- OpenRouter-API-Kosten pro Aufruf (fuer Kosten-Auswertung)
CREATE TABLE IF NOT EXISTS api_costs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL,
    cost       REAL,      -- USD (OpenRouter-Credits)
    model      TEXT,
    category   TEXT       -- chat|caption|classifier|vision
);

-- Reaktivierung: welche Selfies wurden welchem Fan schon geschickt (kein Bild doppelt)
CREATE TABLE IF NOT EXISTS reactivation_sent (
    user_uuid   TEXT,
    media_uuid  TEXT,
    sent_at     REAL,
    PRIMARY KEY (user_uuid, media_uuid)
);

-- Mitgeschriebener Chatverlauf. Der Bot holt den Verlauf ohnehin bei jedem
-- Durchlauf aus der Fanvue-API; hier wird er nebenbei festgehalten, damit das
-- Gedaechtnis spaeter mehr als die letzten 15 Nachrichten verdichten kann.
-- Keine zusaetzlichen API-Aufrufe.
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_uuid  TEXT NOT NULL,
    msg_uuid   TEXT UNIQUE,           -- Fanvue-UUID, verhindert Duplikate
    direction  TEXT,                  -- 'in' (Fan) | 'out' (wir)
    text       TEXT,
    has_media  INTEGER DEFAULT 0,
    msg_type   TEXT,                  -- z.B. 'TIP'
    sent_at    REAL,                  -- Zeitstempel laut Fanvue
    seen_at    REAL                   -- wann lokal erfasst
);

-- Verdichtetes Gedaechtnis je Fan (eine Zeile pro Fan).
-- Drei Schichten mit unterschiedlicher Lebensdauer, jeweils JSON-Liste:
--   profile_json : stabile Fakten  [{"t":..,"v":..,"at":..,"src":"auto|manual"}]
--   notes_json   : rollende Notizen [{"d":"2026-08-14","v":..}]
--   loops_json   : offene Faeden    [{"v":..,"due":"2026-08-24","at":..,"done":0}]
CREATE TABLE IF NOT EXISTS chat_memory (
    user_uuid    TEXT PRIMARY KEY,
    -- Zwei Schichten mit unterschiedlicher Lebensdauer:
    long_json    TEXT DEFAULT '[]',    -- Langzeit: feste Kategorien (Name, Alter, Beruf ...)
    short_json   TEXT DEFAULT '[]',    -- Kurzzeit: datierte Notizen, verfallen
    -- Alt (bis v1.4): profile/notes/loops. Bleiben stehen, damit ein Downgrade
    -- die Daten nicht verliert; memory.py liest sie einmalig um.
    profile_json TEXT DEFAULT '[]',
    notes_json   TEXT DEFAULT '[]',
    loops_json   TEXT DEFAULT '[]',
    last_run_at  REAL,                 -- letzte Verdichtung
    last_msg_id  INTEGER DEFAULT 0,    -- bis zu welcher messages.id verdichtet wurde
    dirty_count  INTEGER DEFAULT 0,    -- neue Fan-Nachrichten seit der Verdichtung
    updated_at   REAL
);

-- Nachvollziehbarkeit: wer hat wann was ins Gedaechtnis geschrieben. Ohne diese
-- Spur laesst sich ein erfundener "Fakt" spaeter nicht mehr zuordnen.
CREATE TABLE IF NOT EXISTS memory_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_uuid TEXT,
    ts        REAL,
    action    TEXT,      -- add|remove|manual|consolidate|close
    layer     TEXT,      -- profile|note|loop
    content   TEXT,
    model     TEXT
);

-- Zwischenspeicher fuer teure Fanvue-Abfragen (vor allem die seitenweise
-- geholten Fan-Listen der Subs-Seite). Bewusst in der DB und nicht nur im
-- Arbeitsspeicher: sonst ist nach jedem Neustart des Dienstes wieder alles
-- weg und der naechste Seitenaufruf wartet erneut auf ein Dutzend API-Aufrufe.
CREATE TABLE IF NOT EXISTS api_cache (
    key        TEXT PRIMARY KEY,
    data       TEXT,
    updated_at REAL
);

CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status);
CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts DESC);
CREATE INDEX IF NOT EXISTS idx_ppv_media_folder ON ppv_media(folder_name);
CREATE INDEX IF NOT EXISTS idx_ppv_offers_user ON ppv_offers(user_uuid);
CREATE INDEX IF NOT EXISTS idx_api_costs_ts ON api_costs(ts);
CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_uuid, id);
CREATE INDEX IF NOT EXISTS idx_messages_sent ON messages(sent_at);
CREATE INDEX IF NOT EXISTS idx_memory_log_user ON memory_log(user_uuid, ts DESC);
"""


DEFAULT_SETTINGS: dict[str, Any] = {
    # Betriebsmodus
    "mode": "approval",                 # approval | auto  (global; pro Chat ueberschreibbar)
    "bot_running": False,               # Master-Schalter (Kill-Switch)
    # Polling
    "poll_interval_seconds": 60,        # wie oft nach neuen Nachrichten gesucht wird
    "chat_filter": "unread",            # unread | not_answered | ...
    "chat_custom_list_id": "",          # Prio-1-Gruppe: Fanvue-Liste (Custom List)
    "chat_custom_list_name": "",        # Anzeige/Merker fuer die GUI
    # Prio-2-Gruppe: seltener bearbeitet (spart Tokens bei Nur-Chattern)
    "prio2_custom_list_id": "",
    "prio2_custom_list_name": "",
    "prio2_interval_minutes": 30,       # Prio-2-Scan-Intervall
    "prio2_jitter_minutes": 30,         # zusaetzlicher Zufalls-Delay 1..X Minuten
    "max_chats_per_cycle": 10,          # wie viele Chats pro Zyklus max. bearbeitet werden
    # Subs-Seite: wie lange die von Fanvue geholte Fan-Liste zwischengespeichert
    # wird. Ohne das kostet jeder Ansichts-, Sortier- und Seitenwechsel ein
    # Dutzend API-Aufrufe. 0 = aus.
    "chats_cache_seconds": 120,
    "reply_cooldown_seconds": 120,      # min. Abstand zwischen zwei Antworten an denselben Fan
    # Aktive Zeiten (lokale Serverzeit, 24h)
    "active_hours_enabled": False,
    "active_hour_start": 8,
    "active_hour_end": 23,
    # Menschenaehnliche Sende-Verzoegerung (Auto-Modus)
    "send_delay_min_seconds": 20,
    "send_delay_max_seconds": 90,
    # OpenRouter
    "openrouter_api_key": "",
    "openrouter_model": "openai/gpt-4o-mini",   # Chat-Modell (Antworten) – hier das unzensierte
    "classifier_model": "",                 # Analyse/Intent (leer = Chat-Modell); smartes Modell empfohlen
    "ppv_caption_model": "",                # PPV-Bildunterschriften (leer = Chat-Modell)
    "vision_api_key": "",                   # optionaler eigener Key fuer die Bildanalyse
    "vision_model": "openai/gpt-4o-mini",   # multimodales Modell fuer die Bildanalyse
    "vision_prompt": (
        "Analysiere den Bildinhalt und gib 5-10 kurze, praegnante Schlagworte "
        "(Tags) zurueck, die den Inhalt beschreiben. Nur die Tags, kommagetrennt, "
        "ohne Nummerierung und ohne ganze Saetze."
    ),
    # --- Eingehende Fan-Bilder: analysieren statt sofort PPV ---
    "incoming_image_enabled": True,     # Fan-Bild per Vision-LLM analysieren und darauf eingehen
    "incoming_image_react_prompt": (
        "Der Fan hat dir gerade ein Bild geschickt. Beschreibung des Bildes: \"{beschreibung}\". "
        "Gehe in deiner Antwort natuerlich und persoenlich darauf ein, als haettest du es dir "
        "gerade angeschaut. Kein Verkauf, kein Angebot – reagiere einfach echt auf das, was zu sehen ist."
    ),
    "incoming_image_woman_prompt": (
        "Der Fan hat ein Bild geschickt, auf dem eine Frau zu sehen ist. Du kannst NICHT sicher "
        "wissen, ob das ein Bild von dir selbst ist oder von jemand anderem. Bestaetige oder "
        "verneine daher NIEMALS, dass du das bist. Reagiere warm, aber ausweichend und neugierig "
        "(z.B. 'oh, wie kommst du darauf 😏' oder 'spannend, erzaehl mir mehr'), ohne dich auf "
        "die Identitaet festzulegen. Kein Verkauf, kein Angebot."
    ),
    # --- PPV Auto-Selling-Engine ---
    "ppv_enabled": False,               # Master-Schalter fuer automatisches PPV-Anbieten
    "ppv_use_llm_classifier": True,     # Intent/Interesse per LLM bewerten
    # Zweitmeinung vor jedem PPV - MIT Gespraechsverlauf. Der Klassifikator
    # sieht nur die einzelne Nachricht und kann "show me around" nicht von
    # einer Content-Anfrage unterscheiden.
    "ppv_confirm_enabled": True,
    "ppv_confirm_context_messages": 8,  # wie viele Nachrichten als Kontext
    "ppv_confirm_fail_open": False,     # bei Stoerung KEIN PPV (Set bleibt erhalten)
    "ppv_intent_threshold": 4,          # Intent-Score >= X -> Kaufinteresse
    "ppv_min_fan_messages": 4,          # Aufwaermphase: so viele Fan-Nachrichten vor PPV
                                        # (ausser bei eindeutiger Bildanfrage/Foto)
    "ppv_sexual_streak_trigger": 3,     # X sexuelle Nachrichten in Folge -> Signal
    "ppv_cooldown_minutes": 8,          # normaler Cooldown
    "ppv_cooldown_outbound": 2,         # zusaetzlich: min. so viele Outbound-Nachrichten
    "ppv_cooldown_long_minutes": 30,    # verlaengerter Cooldown
    "ppv_unpurchased_threshold": 3,     # nach X ungekauften PPV -> langer Cooldown
    "ppv_caption_use_vision": False,    # PPV-Captions ueber das Vision-Modell/-Key generieren
    "ppv_block_on_distress": True,      # kein PPV, wenn der Fan emotional verletzlich ist
    # Nach so vielen Tagen darf ein NICHT gekauftes Set demselben Fan erneut
    # angeboten werden. 0 = nie erneut (bisheriges Verhalten).
    "ppv_offer_reset_days": 5,
    "ppv_max_media_per_set": 30,        # max. Medien pro PPV-Nachricht
    "ppv_thumb_cache_hours": 6,         # wie lange Vorschaubilder gecacht werden
    "ppv_keywords": (
        "noch mehr,hast du mehr,mehr sehen,mehr davon,send me pics,send pics,send me more,"
        "zeig mir was,zeig mir mehr,kaufen,take my money,strip,get naked,show me,show me more,"
        "i want more,gib mir mehr,ausziehen,nackt sehen,i need more,want to see more"
    ),
    "ppv_bodyparts_keywords": (
        "heels,legs,beine,ass,arsch,po,tits,titten,boobs,brueste,pussy,muschi,feet,fuesse,"
        "cock,schwanz,dick,nipple,nippel,booty,curves"
    ),
    "ppv_pic_request_keywords": (
        "kann ich deine bilder sehen,schick mal was,wo sind deine pics,wo sind deine bilder,"
        "zeig deine bilder,bilder sehen,can i see your,where are your pics,send something,"
        "show me your,pics,foto,fotos,picture,pictures,bilder,ich sehe nichts,kann nichts sehen,"
        "can't see,cant see"
    ),
    # Wunsch nach einem VIDEO bzw. ausdruecklich nach FOTOS. Steuert, welche
    # Sets ueberhaupt in Frage kommen - siehe Medientyp auf der PPV-Seite.
    "ppv_video_keywords": (
        "video,videos,clip,clips,filmchen,film,movie,vid,vids,bewegtbild,"
        "vidoe,viedeo,vidio,mach mal ein video,schick mir ein video"
    ),
    "ppv_photo_keywords": (
        "foto,fotos,bild,bilder,pic,pics,picture,pictures,photo,photos,"
        "selfie,selfies,aufnahme,aufnahmen"
    ),
    "ppv_no_match_prompt": (
        "Der Fan wuenscht sich ausdruecklich {wunsch}, davon ist aktuell aber nichts "
        "Passendes mehr verfuegbar. An dieser Nachricht haengt KEIN Content. "
        "STRIKT VERBOTEN: einen Preis oder Betrag nennen (auch keinen ungefaehren), "
        "etwas anbieten, ankuendigen etwas zu schicken ('soll ich es dir schicken?'), "
        "einen Termin nennen oder Eigenschaften erfinden (z.B. 'mit persoenlichem Gruss'). "
        "Preise und Inhalte legt allein das System fest - du kennst sie nicht. "
        "Geh stattdessen kurz und charmant im Chat darauf ein, halte die Stimmung "
        "und vertroeste ehrlich auf spaeter, ohne etwas zu versprechen."
    ),
    # Wendungen, in denen ein Keyword NICHT als Kaufsignal zaehlt.
    # "show me around" (herumfuehren) ist keine Content-Anfrage.
    "ppv_keyword_exceptions": (
        "show me around,show me the way,show me how,show me where,show me your city,"
        "show me your favorite,show me on the map,zeig mir den weg,zeig mir wie,"
        "zeig mir die stadt,show me some love,show me respect"
    ),
    "ppv_freecontent_keywords": (
        "gratis,kostenlos,umsonst,for free,free content,geschenkt,kostenfrei,free pic,free pics,"
        "ohne bezahlen"
    ),
    "ppv_sales_prompt": (
        "Du verkaufst jetzt exklusiven Content, der der Nachricht bereits als kaufbarer Anhang "
        "beiliegt. Ton: premium und selektiv, niemals verzweifelt. Schreibe eine kurze, "
        "verfuehrerische Bildunterschrift (1-2 Saetze), in der Ich-Form, passend zur Stimmung, "
        "gern mit einem Emoji – so als waere der Content schon sichtbar. Verwende NICHT das Wort "
        "'Set' (es kann auch nur ein einzelnes Bild sein). Keine Preisangabe, keine Platzhalter/Tags, "
        "keine Regieanweisungen in Klammern, keine Sternchen-Aktionen. "
        "Beispiel-Stil (nicht woertlich): 'Extra fuer dich rausgesucht... ich zeig das echt selten 😏'"
    ),
    "ppv_freecontent_prompt": (
        "Der Fan moechte Gratis-Content. Lehne freundlich, aber bestimmt ab und leite spielerisch auf "
        "bezahlten Content um. Niemals gratis anbieten oder nachgeben. Beispiele (nicht woertlich): "
        "'Neugierig bist du ja... aber die guten Sachen gibt es nicht gratis, Babe 😇' / "
        "'haha wenn du das willst, musst du schon ein bisschen investieren 😏'"
    ),
    "temperature": 0.9,
    "max_tokens": 800,   # hoeher, damit Reasoning-Modelle (gpt-5.x) nicht abgeschnitten werden
    "history_messages": 15,             # wie viele vergangene Nachrichten in den Prompt
    "queue_context_messages": 2,        # wie viele vorherige Nachrichten in der Freigabe-Queue anzeigen
    # Denkprozess des Modells: 'none' = abschalten (empfohlen fuer Chat-Antworten),
    # 'exclude' = denken, aber nicht mitliefern, 'default' = Modell entscheidet.
    "reasoning_mode": "none",
    "generation_retries": 3,            # so oft bei LEERER Modell-Antwort neu generieren
    "generation_retry_delay": 60,       # Pause (s) zwischen den Neuversuchen (nur Hintergrundbetrieb)
    # --- Selbstheilung wartender Drafts ---
    "draft_recheck_enabled": True,      # wartende Drafts regelmaessig pruefen
    "draft_recheck_interval_seconds": 180,   # Pruefabstand (Standard: 3 Minuten)
    "draft_max_regen": 10,              # max. automatische Neugenerierungen pro Draft
    "bracket_max_regen": 3,             # eigenes Limit bei eckigen Klammern im Text
    "draft_regen_on_stale": True,       # veraltete Drafts automatisch neu erzeugen
                                        # (manuell bearbeitete NIE - dort nur ein Hinweis)
    # --- Veroeffentlichen nach GitHub (Seite /upload) ---
    "git_remote_url": "",               # z.B. https://github.com/MatzePee/Chatbot.git
    "git_branch": "main",
    "git_user_name": "",                # Name fuer Commits (auch GitHub-Benutzername)
    "git_user_email": "",
    "github_token": "",                 # Personal Access Token mit Recht 'repo'
    "git_commit_default": "Aktueller Stand",
    # --- Update-Pruefung (Git-Tags) ---
    "update_check_enabled": True,       # regelmaessig auf neue Versionen pruefen
    "update_check_interval_hours": 6,   # Pruefabstand
    "update_notify_telegram": True,     # neue Version auch per Telegram melden
    "update_state": "",                 # JSON: letztes Pruefergebnis (vom Programm gepflegt)
    # --- Telegram-Benachrichtigungen ---
    "telegram_enabled": False,          # Master-Schalter
    "telegram_bot_token": "",           # von @BotFather
    "telegram_chat_id": "",             # eigene Chat-ID (per Knopfdruck ermittelbar)
    "app_base_url": "",                 # z.B. http://192.168.20.16:8000 - fuer Links in Meldungen
    # --- Stichwort-Alarm auf eingehende Fan-Nachrichten ---
    # Kommagetrennt oder zeilenweise. Trifft nur auf ganze Woerter, sonst
    # steckte "KI" in "Kirsche" und "AI" in "again".
    "alert_keywords_enabled": True,
    "alert_keywords": "AI, KI, Fake, Scam, Betrug",
    # Persona / System-Prompt
    "system_prompt": (
        "Du bist die Chat-Persona einer Creatorin auf Fanvue. Antworte kurz, "
        "warm und in der Ich-Form, wie in einem privaten Direktchat. Stelle "
        "gelegentlich Rueckfragen, um das Gespraech am Laufen zu halten. Bleibe "
        "in deiner Rolle und erwaehne niemals, dass du eine KI bist."
    ),
    # --- Zeit- und Situationskontext (gegen Uhrzeit-/Wochentag-Fehler) ---
    "time_context_enabled": True,       # Datum/Uhrzeit/Tagesplan in den Prompt injizieren
    "timestamps_in_history": True,      # relative Zeitmarken an die Verlaufsnachrichten
    "send_promise_guard_enabled": True,
    "time_guard_enabled": True,         # Antwort auf Zeit-Widersprueche pruefen (kein Auto-Send)
    "persona_timezone": "Europe/Berlin",  # Zeitzone der PERSONA (nicht des Servers)
    "persona_schedule": (
        "# Tagesrhythmus der Persona. Eine Regel pro Zeile:\n"
        "#   <Tage> <von>-<bis> <Aktivitaet>\n"
        "# Tage: Mo | Mo-Fr | Mo,Mi,Fr | taeglich    Zeiten: 9 oder 09:30\n"
        "# Bei mehreren Treffern gewinnt die spezifischste Regel\n"
        "# (wenigste Tage, dann kuerzestes Zeitfenster).\n"
        "# Der Plan sollte LUECKENLOS sein - fuer nicht abgedeckte Zeiten bekommt\n"
        "# das Modell die Anweisung, vage zu bleiben.\n"
        "taeglich 00:30-08:30  schlaefst tief und fest\n"
        "taeglich 08:30-09:30  gerade aufgestanden, Kaffee, noch verschlafen\n"
        "Mo-Fr 09:30-16:00  in der Uni, Vorlesungen und Lernen\n"
        "Mo-Fr 16:00-18:00  im Gym oder beim Einkaufen, unterwegs\n"
        "Mo-Fr 18:00-00:30  zuhause, entspannt auf der Couch\n"
        "Sa,So 09:30-13:00  gemuetlicher Wochenendstart, ausgeschlafen\n"
        "Sa,So 13:00-19:00  Freizeit, Freundinnen treffen, Content drehen\n"
        "Sa,So 19:00-00:30  Abend zuhause, Serie und Handy\n"
        "So 19:00-00:30  ruhiger Sonntagabend, frueh muede\n"
        "Fr 21:00-03:00  unterwegs, feiern mit den Maedels\n"
        "Sa 21:00-03:00  unterwegs, feiern mit den Maedels\n"
    ),
    # Guardrails
    "max_reply_chars": 500,
    "banned_words": "",                 # kommagetrennt; blockt Draft, wenn enthalten
    "escalation_keywords": "",          # kommagetrennt; Fan-Nachricht -> nicht auto-antworten, melden
    # Fanvue OAuth (koennen auch aus .env vorbelegt werden)
    "fanvue_client_id": "",
    "fanvue_client_secret": "",
    "fanvue_redirect_uri": "http://127.0.0.1:8000/oauth/callback",
    "fanvue_api_version": "2025-06-26",
    # --- Anti-AI: Namens-/Wiederholungs-Filter + natuerlichere Antworten ---
    "anti_ai_enabled": True,
    "anti_ai_petnames": (
        "schatz,schatzi,suesser,suesse,maus,maeuschen,engel,baer,liebling,schnucki,spatz,"
        "hasi,puppe,kleiner,babe,baby,honey,love,darling,sweetheart,gorgeous,angel,boo,bae,sugar,cutie"
    ),
    "anti_ai_rules": (
        "Wirke natuerlich und menschlich: Variiere die Laenge deiner Antworten, beende nicht "
        "jede Nachricht mit einer Frage, spiegle den Fan nicht, und beginne nicht mit Fuellwoertern "
        "wie 'hihi', 'hm', 'mhm', 'aha', 'oh ja'. Wiederhole keinen Kosenamen und nicht den Namen "
        "des Fans, den du gerade eben schon benutzt hast."
    ),
    # --- Trinkgeld-Dank ---
    "tip_thanks_enabled": True,          # bei einem Trinkgeld automatisch bedanken
    "tip_thanks_prompt": (
        "Klinge echt geruehrt und verspielt, nicht floskelhaft. Halte es kurz (1-2 Saetze) "
        "und beziehe dich ruhig auf die Stimmung eures Chats."
    ),
    # Vault-Ordner, aus dem als Dank ein Bild mitgeschickt wird. Leer = nur Text.
    # Gratis-Anhang, kein PPV: der Fan hat gerade bezahlt, ihm dafuer etwas zu
    # verkaufen waere genau der falsche Moment.
    "tip_thanks_folder": "",
    # --- Proaktive Reaktivierung stiller Fans ---
    "reactivation_enabled": False,
    "reactivation_inactive_hours": 14,   # ab wie vielen STUNDEN Stille reaktivieren
    "reactivation_cooldown_days": 14,    # min. Abstand zwischen zwei Reaktivierungen pro Fan
    "reactivation_max_per_cycle": 3,     # max. Reaktivierungen pro Durchlauf
    # Zwei Bremsen gegen Endlos-Anschreiben. Ohne sie bleibt ein Fan, der nie
    # antwortet, fuer immer faellig: last_inbound_at bewegt sich ja nicht mehr.
    "reactivation_max_attempts": 3,      # so oft ohne Antwort, dann Ruhe
    "reactivation_max_silence_days": 60, # laenger still = gar nicht mehr anschreiben
    "reactivation_delay_min_minutes": 15,  # Zufalls-Delay vor dem Senden (Auto), Untergrenze
    "reactivation_delay_max_minutes": 45,  # Zufalls-Delay vor dem Senden (Auto), Obergrenze
    "reactivation_folder": "",           # optionaler Vault-Ordner mit Selfies (leer = nur Text)
    "reactivation_prompt": (
        "Melde dich locker und persoenlich beim Fan, der laenger nichts geschrieben hat. Kurz, "
        "warm, ohne Vorwurf, kein Verkauf. Kein 'lange nichts gehoert'-Klischee. "
        "WICHTIG: Knüpfe konkret an EUER LETZTES THEMA an (das, worueber ihr zuletzt "
        "geschrieben habt) oder an etwas, das der Fan ueber sich erzaehlt hat, damit es "
        "echt persoenlich wirkt und nicht wie eine Standard-Nachricht. Nutze auch, was du "
        "ueber den Fan weisst (Notizen)."
    ),
    # --- Gespraechsgedaechtnis ---
    # Zwei getrennte Hauptschalter: das Gedaechtnis kann angezeigt und von Hand
    # gepflegt werden, ohne dass die automatische Verdichtung laeuft - und
    # umgekehrt kann verdichtet werden, ohne dass es in den Prompt geht.
    "messages_store_enabled": True,      # Chatverlauf lokal mitschreiben (Phase 0)
    # 365 statt 90: seit das Einlesen ganze Verlaeufe holt, wuerde der
    # taegliche Aufraeumlauf die frisch geholte Grundlage sofort wieder
    # loeschen - und ein Wiederholungslauf muesste alles neu bezahlen.
    "messages_retention_days": 365,      # danach werden Rohnachrichten geloescht
    "memory_enabled": False,             # HAUPTSCHALTER: Gedaechtnis in den Prompt geben
    "memory_consolidate_enabled": False, # HAUPTSCHALTER: automatische Verdichtung per LLM
    "memory_model": "openai/gpt-5.6-luna",  # leer = Chat-Modell; guenstiges Modell genuegt
    "memory_max_chars": 1200,            # harte Obergrenze fuer den Prompt-Block
    "memory_trigger_messages": 20,       # ab so vielen neuen Fan-Nachrichten verdichten
    "memory_quiet_hours": 2,             # ODER: so lange still, dann verdichten
    "memory_min_interval_hours": 6,      # Mindestabstand zweier Verdichtungen je Fan
    "memory_min_fan_messages": 5,        # darunter lohnt kein Gedaechtnis (Einmal-Schreiber)
    "memory_max_per_cycle": 3,           # Verdichtungen pro Poller-Durchlauf
    "memory_sweep_hour": 4,              # Stunde des naechtlichen Sicherheits-Sweeps
    "memory_max_long": 18,               # Langzeit: Stichworte je Fan (11 Faecher)
    "memory_max_short": 12,              # Kurzzeit: Gespraechsnotizen je Fan
    "memory_short_max_age_days": 21,     # Kurzzeit: aelter als das faellt raus
    "memory_reactivation_use_loops": True,  # offene Faeden in die Reaktivierung geben
    # Alt (bis v1.4), nur noch fuer die Umstellung gelesen:
    "memory_max_profile": 12,
    "memory_max_notes": 10,
    "memory_max_loops": 5,
    # Ganzen Chat nachtraeglich einlesen (Knopf pro Fan)
    "memory_backfill_max_pages": 60,     # 60 x 100 = bis zu 6000 Nachrichten je Fan
    "memory_backfill_chunk": 80,         # Nachrichten je LLM-Aufruf beim Einlesen
    "memory_backfill_delay": 1.0,        # Pause zwischen den Bloecken (Sek.)
    # Deckel nach ANZAHL, nicht nach Zeitraum: ein Zeitfenster ist
    # ausgerechnet bei den Rueckkehrern leer - wer nach vier Monaten wieder
    # schreibt, hat im letzten Monat nichts geschrieben.
    "memory_backfill_max_messages": 600, # nur die juengsten N, beide Seiten
    "memory_backfill_auto": "manual",    # off | manual | auto
    "memory_backfill_per_hour": 10,      # Automatik: hoechstens so viele je Stunde
    "memory_loop_max_age_days": 30,      # aeltere offene Faeden nach dem Einlesen verwerfen
}


def _migrate(conn: sqlite3.Connection) -> None:
    """Fuegt fehlende Spalten zu bestehenden Tabellen hinzu (einfache Migration)."""
    wanted = {
        "drafts": {
            "is_ppv": "INTEGER DEFAULT 0",
            "ppv_folder": "TEXT",
            "ppv_media_uuids": "TEXT",
            "ppv_price_cents": "INTEGER",
            "ppv_preview_uuid": "TEXT",
            "inbound_uuid": "TEXT",
            "regen_inbound_uuid": "TEXT",
            "regen_count": "INTEGER DEFAULT 0",
            "last_regen_at": "REAL",
            "last_check_at": "REAL",
            "stale_note": "TEXT",
            "user_edited": "INTEGER DEFAULT 0",
            "notified_at": "REAL",
        },
        "ppv_folders": {
            "preview_media_uuid": "TEXT",
            "request_only": "INTEGER DEFAULT 0",
            "media_kind": "TEXT DEFAULT 'image'",
            "thumbs_json": "TEXT",
            "thumbs_cached_at": "REAL",
        },
        "ppv_media": {
            "fanvue_tags": "TEXT DEFAULT ''",
        },
        "chat_memory": {
            "long_json": "TEXT DEFAULT '[]'",
            "short_json": "TEXT DEFAULT '[]'",
        },
        "chats": {
            "last_inbound_at": "REAL",
            "last_reactivation_at": "REAL",
            # Wie oft dieser Fan hintereinander angeschrieben wurde, ohne zu
            # antworten. Wird bei jeder Fan-Nachricht auf 0 gesetzt. Ohne diesen
            # Zaehler bleibt ein stiller Fan ewig faellig und wird endlos
            # angeschrieben - genau das war der Fehler bis v1.4.
            "reactivation_streak": "INTEGER DEFAULT 0",
            # Gedaechtnis je Fan: '' folgt dem globalen Schalter, 'on'/'off'
            # ueberstimmen ihn. Fuer den Test an einzelnen Fans.
            "memory_mode": "TEXT DEFAULT ''",
            # Bis zu welcher Nachricht der Stichwort-Alarm schon gemeldet hat.
            # Getrennt von last_inbound_uuid, damit eine Meldung auch dann
            # genau einmal rausgeht, wenn der Chat mehrfach durchlaufen wird.
            "last_alert_uuid": "TEXT",
            # Verlauf-Einlesen je Fan: '' = noch nie, sonst queued/running/
            # done/skipped/error. Bewusst eine EIGENE Spalte:
            # chat_memory.last_msg_id setzt auch das normale Verdichten, ein
            # nie eingelesener Chat saehe damit faelschlich fertig aus.
            "backfill_state": "TEXT DEFAULT ''",
            "backfill_at": "REAL",
            "backfill_note": "TEXT",
        },
    }
    for table, cols in wanted.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, ddl in cols.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                # Einmaliger Startwert fuer den Medientyp: Sets, die im Namen
                # oder in den Tags "video" tragen, sind mit hoher Sicherheit
                # Videos. Das erspart es, alle vorhandenen Sets von Hand
                # durchzugehen - aendern laesst sich jedes davon jederzeit.
                if table == "ppv_folders" and col == "media_kind":
                    conn.execute(
                        "UPDATE ppv_folders SET media_kind = 'video' "
                        "WHERE lower(name) LIKE '%video%' OR lower(name) LIKE '%clip%' "
                        "   OR lower(',' || COALESCE(tags,'') || ',') LIKE '%,video,%'")
                # Startwert fuer den Reaktivierungs-Zaehler aus der Historie:
                # wie viele Reaktivierungen wurden diesem Fan geschickt, ohne
                # dass er seither geschrieben hat. Ohne diesen Startwert
                # bekaemen ausgerechnet die Fans, die schon zehnmal
                # unbeantwortet angeschrieben wurden, noch einmal die volle
                # Zahl an Versuchen - der Fehler wuerde also ein letztes Mal
                # in voller Breite auftreten.
                if table == "chats" and col == "reactivation_streak":
                    conn.execute(
                        "UPDATE chats SET reactivation_streak = ("
                        "  SELECT count(*) FROM drafts d "
                        "  WHERE d.user_uuid = chats.user_uuid "
                        "    AND d.guardrail_note LIKE 'Reaktivierung%' "
                        "    AND d.created_at > COALESCE(chats.last_inbound_at, 0))")
    # Verwaiste Einstellung aus einer frueheren Fassung. Sie wird von keinem
    # Code mehr gelesen, steht aber weiter in der Oberflaeche-Datenbank und
    # laesst glauben, sie sei wirksam - wirksam ist reactivation_inactive_hours.
    conn.execute("DELETE FROM settings WHERE key = 'reactivation_inactive_days'")
    # Einmalige Anhebung der Aufbewahrung (siehe DEFAULT_SETTINGS). Der neue
    # Standard allein genuegt nicht: init_db schreibt Standardwerte nur, wenn der
    # Schluessel fehlt. Angehoben wird ausschliesslich der unveraenderte alte
    # Wert 90 - eine selbst gesetzte Zahl bleibt stehen. Der Merker sorgt dafuer,
    # dass das genau einmal passiert und eine spaetere Senkung nicht ueberschrieben wird.
    if conn.execute("SELECT 1 FROM settings WHERE key = 'retention_bumped_v15'").fetchone() is None:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'messages_retention_days'").fetchone()
        if row is not None and str(row[0]).strip() in ("90", "90.0"):
            conn.execute("UPDATE settings SET value = ? WHERE key = 'messages_retention_days'",
                         (json.dumps(365),))
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('retention_bumped_v15', ?)",
                     (json.dumps(True),))
    conn.commit()


def init_db() -> None:
    with _lock:
        conn = get_conn()
        conn.executescript(SCHEMA)
        _migrate(conn)
        # Defaults setzen, falls noch nicht vorhanden
        for key, value in DEFAULT_SETTINGS.items():
            row = conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?)",
                    (key, json.dumps(value)),
                )
        conn.commit()
        if _character_owner() is None:
            _seed_from_env()


def _seed_from_env() -> None:
    """Uebernimmt Startwerte aus Umgebungsvariablen, falls die Settings noch leer sind."""
    mapping = {
        "fanvue_client_id": "FANVUE_CLIENT_ID",
        "fanvue_client_secret": "FANVUE_CLIENT_SECRET",
        "fanvue_redirect_uri": "FANVUE_REDIRECT_URI",
        "openrouter_api_key": "OPENROUTER_API_KEY",
        "openrouter_model": "OPENROUTER_MODEL",
    }
    for setting_key, env_key in mapping.items():
        env_val = os.environ.get(env_key)
        if env_val and not get_setting(setting_key):
            set_setting(setting_key, env_val)


# ---------------------------------------------------------------- Settings API
# Only these narrow helpers may access the canonical installation settings from
# inside a character request. Never use this connection for tokens/chat content.
def _technical_settings_conn():
    global _conn
    if _conn is None:
        _conn = _connect()
    from .technical_store import initialize
    initialize(_conn)
    return _conn


def _settings_conn(key):
    from .setting_scope import is_global_technical
    return _technical_settings_conn() if is_global_technical(key) else get_conn()


def technical_setting(key):
    """Presence is separate from value: an explicit clear must suppress fallback."""
    from .setting_scope import is_global_technical
    if not is_global_technical(key):
        raise ValueError('Not an installation-technical setting')
    with _lock:
        conn = _technical_settings_conn()
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        cleared = conn.execute('SELECT value FROM settings WHERE key=?',
                               ('__technical_cleared__:' + key,)).fetchone()
    if not row:
        return False, None
    from .setting_scope import decode_technical_value
    value = decode_technical_value(key, json.loads(row['value']))
    # Old databases seed blank secret defaults. They must not mask a preserved
    # AutoPost technical value, whereas a deliberate removal must mask it.
    present = value not in (None, '') or bool(cleared and json.loads(cleared['value']))
    return present, value


def set_technical_settings(values, *, audit=None):
    """One locked SQLite transaction for a global infrastructure save payload."""
    from .setting_scope import is_global_technical
    if not all(is_global_technical(key) for key in values):
        raise ValueError('Not an installation-technical setting')
    from .setting_scope import encode_technical_value
    rows = [(key, json.dumps(encode_technical_value(key, value))) for key, value in values.items()]
    with _lock:
        conn = _technical_settings_conn()
        with conn:
            conn.executemany('INSERT INTO settings(key,value) VALUES(?,?) '
                             'ON CONFLICT(key) DO UPDATE SET value=excluded.value', rows)
            for key, value in values.items():
                marker = '__technical_cleared__:' + key
                if value in (None, ''):
                    conn.execute('INSERT INTO settings(key,value) VALUES(?,?) '
                                 'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                 (marker, 'true'))
                else:
                    conn.execute('DELETE FROM settings WHERE key=?', (marker,))
            if audit is not None:
                _insert_log(conn, *audit)
    from . import diagnostic_log
    diagnostic_log.record('technical.settings.committed', fields=sorted(values))


def get_setting(key: str, default: Any = None) -> Any:
    with _lock:
        row = _settings_conn(key).execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    try:
        from .setting_scope import decode_technical_value
        return decode_technical_value(key, json.loads(row["value"]))
    except (json.JSONDecodeError, TypeError):
        return default


def set_setting(key: str, value: Any) -> None:
    from .setting_scope import is_global_technical
    if is_global_technical(key):
        set_technical_settings({key: value})
        return
    with _lock:
        conn = _settings_conn(key)
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )
        conn.commit()
    from . import diagnostic_log
    details = {'field': key}
    if key == 'bot_running':
        details['value'] = bool(value)
    diagnostic_log.record('autochat.setting.committed', **details)


def all_settings() -> dict[str, Any]:
    with _lock:
        rows = get_conn().execute("SELECT key, value FROM settings").fetchall()
    result = dict(DEFAULT_SETTINGS)
    for row in rows:
        if row['key'].startswith('__technical_cleared__:'):
            continue
        try:
            result[row["key"]] = json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            pass
    from .setting_scope import GLOBAL_TECHNICAL_KEYS
    for key in GLOBAL_TECHNICAL_KEYS:
        present, value = technical_setting(key)
        if present:
            result[key] = value
        elif key in result:
            result[key] = get_setting(key, DEFAULT_SETTINGS.get(key))
    return result


def fanvue_comment_reply_ids(account_uuid: str, comment_uuids: list[str]) -> set[str]:
    placeholders = ','.join('?' for _ in comment_uuids)
    with _lock:
        rows = get_conn().execute(
            f'SELECT comment_uuid FROM fanvue_comment_replies WHERE account_uuid=? '
            f'AND comment_uuid IN ({placeholders})', (account_uuid, *comment_uuids),
        ).fetchall()
    return {row['comment_uuid'] for row in rows}


def claim_fanvue_comment_reply(account_uuid: str, comment_uuid: str,
                               post_uuid: str, text: str) -> bool:
    with _lock, get_conn() as conn:
        result = conn.execute(
            'INSERT INTO fanvue_comment_replies VALUES (?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(account_uuid, comment_uuid) DO NOTHING',
            (account_uuid, comment_uuid, post_uuid, text, 'unconfirmed', time.time()),
        )
        return result.rowcount == 1


def finish_fanvue_comment_reply(account_uuid: str, comment_uuid: str, status: str | None) -> None:
    with _lock, get_conn() as conn:
        if status is None:
            conn.execute('DELETE FROM fanvue_comment_replies WHERE account_uuid=? AND comment_uuid=?',
                         (account_uuid, comment_uuid))
        else:
            conn.execute('UPDATE fanvue_comment_replies SET status=? WHERE account_uuid=? AND comment_uuid=?',
                         (status, account_uuid, comment_uuid))


def list_fanvue_comment_replies(account_uuid: str) -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM fanvue_comment_replies WHERE account_uuid=? AND status <> 'skipped' "
            'ORDER BY created_at DESC LIMIT 50', (account_uuid,),
        ).fetchall()


# ------------------------------------------------------------------ Token API
def save_tokens(access_token: str, refresh_token: str, expires_at: float,
                scope: str = "", account_uuid: str = "", account_handle: str = "") -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            """INSERT INTO tokens(id, access_token, refresh_token, expires_at, scope,
                                  account_uuid, account_handle, updated_at)
               VALUES(1, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   access_token=excluded.access_token,
                   refresh_token=excluded.refresh_token,
                   expires_at=excluded.expires_at,
                   scope=excluded.scope,
                   account_uuid=COALESCE(NULLIF(excluded.account_uuid,''), tokens.account_uuid),
                   account_handle=COALESCE(NULLIF(excluded.account_handle,''), tokens.account_handle),
                   updated_at=excluded.updated_at""",
            (access_token, refresh_token, expires_at, scope,
             account_uuid, account_handle, time.time()),
        )
        conn.commit()


def get_tokens() -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute("SELECT * FROM tokens WHERE id = 1").fetchone()


def clear_tokens() -> None:
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM tokens WHERE id = 1")
        conn.commit()


# ------------------------------------------------------------------- Chat API
def upsert_chat(user_uuid: str, handle: str = "", display_name: str = "") -> sqlite3.Row:
    with _lock:
        conn = get_conn()
        conn.execute(
            """INSERT INTO chats(user_uuid, handle, display_name, last_seen_at, updated_at)
               VALUES(?, ?, ?, ?, ?)
               ON CONFLICT(user_uuid) DO UPDATE SET
                   handle=COALESCE(NULLIF(excluded.handle,''), chats.handle),
                   display_name=COALESCE(NULLIF(excluded.display_name,''), chats.display_name),
                   last_seen_at=excluded.last_seen_at""",
            (user_uuid, handle, display_name, time.time(), time.time()),
        )
        conn.commit()
        return conn.execute("SELECT * FROM chats WHERE user_uuid = ?", (user_uuid,)).fetchone()


def get_chat(user_uuid: str) -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute("SELECT * FROM chats WHERE user_uuid = ?", (user_uuid,)).fetchone()


def get_chat_by_handle(handle: str) -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM chats WHERE lower(handle) = lower(?) "
            "OR lower(display_name) = lower(?) LIMIT 1", (handle, handle)).fetchone()


def list_chats() -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM chats ORDER BY last_seen_at DESC"
        ).fetchall()


def due_reactivation_chats(now: float, inactive_seconds: float,
                           cooldown_seconds: float, limit: int,
                           max_attempts: int = 3,
                           max_silence_seconds: float = 0.0) -> list[sqlite3.Row]:
    """Chats, die proaktiv angeschrieben werden duerfen.

    Vier Bedingungen, und die letzten beiden sind der eigentliche Punkt:

      1. lange genug still            (inactive_seconds)
      2. Cooldown eingehalten         (cooldown_seconds)
      3. noch nicht aufgegeben        (reactivation_streak < max_attempts)
      4. nicht endgueltig weg         (max_silence_seconds)

    Ohne 3 und 4 blieb ein Fan, der nie wieder antwortet, fuer immer faellig:
    `last_inbound_at` steht ja still, also war er nach jedem Cooldown erneut
    dran - Woche fuer Woche, ohne Ende.
    """
    sql = ("SELECT * FROM chats WHERE bot_enabled = 1 "
           "AND last_inbound_at IS NOT NULL AND last_inbound_at <= ? "
           "AND (last_reactivation_at IS NULL OR last_reactivation_at <= ?) "
           "AND COALESCE(reactivation_streak, 0) < ? ")
    args: list[Any] = [now - inactive_seconds, now - cooldown_seconds, int(max_attempts)]
    if max_silence_seconds and max_silence_seconds > 0:
        sql += "AND last_inbound_at >= ? "
        args.append(now - max_silence_seconds)
    sql += "ORDER BY last_inbound_at ASC LIMIT ?"
    args.append(int(limit))
    with _lock:
        return get_conn().execute(sql, tuple(args)).fetchall()


def bump_reactivation_streak(user_uuid: str) -> None:
    """Eine Reaktivierung wurde angesetzt - Zaehler hoch."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE chats SET reactivation_streak = COALESCE(reactivation_streak, 0) + 1, "
            "updated_at = ? WHERE user_uuid = ?", (time.time(), user_uuid))
        conn.commit()


def reset_reactivation_streak(user_uuid: str) -> None:
    """Der Fan hat geschrieben - er ist wieder erreichbar, Zaehler auf 0."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE chats SET reactivation_streak = 0 WHERE user_uuid = ? "
            "AND COALESCE(reactivation_streak, 0) > 0", (user_uuid,))
        conn.commit()


def update_chat(user_uuid: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        conn = get_conn()
        conn.execute(f"UPDATE chats SET {cols} WHERE user_uuid = ?",
                     (*fields.values(), user_uuid))
        conn.commit()


# ------------------------------------------------------------------ Draft API
def create_draft(**fields: Any) -> int:
    fields.setdefault("created_at", time.time())
    cols = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            f"INSERT INTO drafts({cols}) VALUES({placeholders})", tuple(fields.values())
        )
        conn.commit()
        return int(cur.lastrowid)


def get_draft(draft_id: int) -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()


def update_draft(draft_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        conn = get_conn()
        conn.execute(f"UPDATE drafts SET {cols} WHERE id = ?", (*fields.values(), draft_id))
        conn.commit()


def save_regeneration(previous: sqlite3.Row, fields: dict) -> bool:
    """Discard obsolete model results if another action changed this draft."""
    cols = ", ".join(f"{key} = ?" for key in fields)
    watched = ("status", "auto_send", "edited_text", "user_edited", "last_regen_at", "inbound_uuid")
    predicate = " AND ".join(f"{key} IS ?" for key in watched)
    with _lock:
        conn = get_conn()
        with conn:
            updated = conn.execute(
                f"UPDATE drafts SET {cols} WHERE id = ? AND {predicate}",
                (*fields.values(), previous["id"], *(previous[key] for key in watched)),
            )
            if (updated.rowcount and fields.get("inbound_uuid")
                    and fields["inbound_uuid"] != previous["inbound_uuid"]):
                conn.execute("UPDATE chats SET last_inbound_uuid = ? WHERE user_uuid = ?",
                             (fields["inbound_uuid"], previous["user_uuid"]))
            return bool(updated.rowcount)


def list_drafts(status: Optional[str] = None, limit: int = 100) -> list[sqlite3.Row]:
    with _lock:
        conn = get_conn()
        if status:
            return conn.execute(
                "SELECT * FROM drafts WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        return conn.execute(
            "SELECT * FROM drafts ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()


def pause_auto_draft(draft_id: int, edited_text: str = "") -> bool:
    """Atomically pause one not-yet-claimed auto draft; preserve form edits."""
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "UPDATE drafts SET auto_send = -1, scheduled_send_at = NULL "
            "WHERE id = ? AND status = 'pending' AND auto_send = 1 "
            "AND scheduled_send_at IS NOT NULL", (draft_id,)
        )
        if not cur.rowcount:
            conn.commit()
            return False
        text = (edited_text or "").strip()
        if text:
            row = conn.execute(
                "SELECT generated_text, edited_text FROM drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            previous = (row['edited_text'] or row['generated_text'] or '').strip()
            conn.execute(
                "UPDATE drafts SET edited_text = ?, user_edited = "
                "CASE WHEN ? != ? THEN 1 ELSE user_edited END WHERE id = ?",
                (text, text, previous, draft_id),
            )
        conn.commit()
        return True


def claim_due_auto_draft(draft_id: int, now: float) -> bool:
    """Claim the send before network I/O so a concurrent pause cannot race it."""
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "UPDATE drafts SET auto_send = 2, scheduled_send_at = NULL "
            "WHERE id = ? AND status = 'pending' AND auto_send = 1 "
            "AND scheduled_send_at IS NOT NULL AND scheduled_send_at <= ?",
            (draft_id, now),
        )
        conn.commit()
        return bool(cur.rowcount)


def claim_manual_draft(draft_id: int, edited_text: str = "", expected_inbound: str = "") -> bool:
    """Claim a manual send and its form text before an auto sender can start."""
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "UPDATE drafts SET auto_send = 2, scheduled_send_at = NULL "
            "WHERE id = ? AND status IN ('pending', 'approved') AND COALESCE(auto_send, 0) != 2 "
            "AND (? = '' OR COALESCE(inbound_uuid, '-') = ?)",
            (draft_id, expected_inbound, expected_inbound),
        )
        if not cur.rowcount:
            conn.commit()
            return False
        text = (edited_text or "").strip()
        if text:
            row = conn.execute(
                "SELECT generated_text, edited_text FROM drafts WHERE id = ?", (draft_id,)
            ).fetchone()
            previous = (row['edited_text'] or row['generated_text'] or '').strip()
            conn.execute(
                "UPDATE drafts SET edited_text = ?, user_edited = "
                "CASE WHEN ? != ? THEN 1 ELSE user_edited END WHERE id = ?",
                (text, text, previous, draft_id),
            )
        conn.commit()
        return True


def finish_auto_claim(draft_id: int) -> None:
    """Never retry an unresolved send automatically after an interrupted claim."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE drafts SET auto_send = 0, status = 'pending' WHERE id = ? "
            "AND status IN ('pending', 'approved') AND auto_send = 2", (draft_id,)
        )
        conn.commit()


def due_auto_drafts(now: float) -> list[sqlite3.Row]:
    """Auto-Drafts, die gesendet werden duerfen."""
    with _lock:
        return get_conn().execute(
            "SELECT * FROM drafts WHERE status = 'pending' AND auto_send = 1 "
            "AND scheduled_send_at IS NOT NULL AND scheduled_send_at <= ? "
            "ORDER BY scheduled_send_at ASC",
            (now,),
        ).fetchall()


def drafts_due_for_recheck(now: float, interval_seconds: float,
                           limit: int = 25) -> list[sqlite3.Row]:
    """Wartende Drafts, deren Aktualitaetspruefung faellig ist.

    Aeltester Check zuerst, damit bei vielen Drafts trotzdem jeder drankommt.
    NULL in last_check_at (= noch nie geprueft) sortiert zuerst.
    """
    with _lock:
        return get_conn().execute(
            "SELECT * FROM drafts WHERE status = 'pending' AND COALESCE(auto_send, 0) != 2 "
            "AND (last_check_at IS NULL OR last_check_at <= ?) "
            "ORDER BY last_check_at IS NOT NULL, last_check_at ASC LIMIT ?",
            (now - interval_seconds, limit),
        ).fetchall()


def count_open_drafts() -> int:
    with _lock:
        row = get_conn().execute(
            "SELECT COUNT(*) AS c FROM drafts WHERE status = 'pending'").fetchone()
    return int(row["c"] if row else 0)


def has_open_draft(user_uuid: str) -> bool:
    with _lock:
        row = get_conn().execute(
            "SELECT 1 FROM drafts WHERE user_uuid = ? AND status IN ('pending','approved') LIMIT 1",
            (user_uuid,),
        ).fetchone()
    return row is not None


def get_open_draft(user_uuid: str) -> Optional[sqlite3.Row]:
    """Der (neueste) offene Entwurf eines Fans, oder None."""
    with _lock:
        return get_conn().execute(
            "SELECT * FROM drafts WHERE user_uuid = ? AND status IN ('pending','approved') "
            "ORDER BY created_at DESC LIMIT 1",
            (user_uuid,),
        ).fetchone()


def reactivation_sent_media(user_uuid: str) -> set[str]:
    """Menge der Selfies, die diesem Fan bereits als Reaktivierung geschickt wurden."""
    with _lock:
        rows = get_conn().execute(
            "SELECT media_uuid FROM reactivation_sent WHERE user_uuid = ?", (user_uuid,)
        ).fetchall()
    return {r["media_uuid"] for r in rows}


_API_COSTS_DDL = ("CREATE TABLE IF NOT EXISTS api_costs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                  "ts REAL, cost REAL, model TEXT, category TEXT)")


def add_api_cost(cost: float, model: str = "", category: str = "") -> None:
    """Schreibt die Kosten eines OpenRouter-Aufrufs (USD) mit Zeitstempel.
    Absturzsicher – ein Kosten-Fehler darf den Bot nie stoppen."""
    try:
        c = float(cost or 0)
    except (TypeError, ValueError):
        return
    if c <= 0:
        return
    try:
        with _lock:
            conn = get_conn()
            conn.execute(_API_COSTS_DDL)   # Tabelle sicherstellen
            conn.execute(
                "INSERT INTO api_costs (ts, cost, model, category) VALUES (?, ?, ?, ?)",
                (time.time(), c, model or "", category or ""),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def api_cost_between(start_ts: float, end_ts: float, category: str = "") -> float:
    """Summe der OpenRouter-Kosten (USD) im Zeitraum [start, end). Absturzsicher -> 0.0.
    Mit `category` laesst sich auf eine Kostenart einschraenken (z.B. 'memory')."""
    sql = "SELECT COALESCE(SUM(cost), 0) AS c FROM api_costs WHERE ts >= ? AND ts < ?"
    params: list[Any] = [start_ts, end_ts]
    if category:
        sql += " AND category = ?"
        params.append(category)
    try:
        with _lock:
            conn = get_conn()
            conn.execute(_API_COSTS_DDL)   # Tabelle sicherstellen (verhindert 'no such table')
            row = conn.execute(sql, tuple(params)).fetchone()
        return float(row["c"] or 0) if row else 0.0
    except sqlite3.Error:
        return 0.0


def add_reactivation_sent(user_uuid: str, media_uuids: list[str]) -> None:
    """Merkt sich, dass diese Selfies an den Fan gesendet wurden (kein Bild doppelt)."""
    if not media_uuids:
        return
    now = time.time()
    with _lock:
        conn = get_conn()
        conn.executemany(
            "INSERT OR IGNORE INTO reactivation_sent (user_uuid, media_uuid, sent_at) "
            "VALUES (?, ?, ?)",
            [(user_uuid, mu, now) for mu in media_uuids if mu],
        )
        conn.commit()


def last_sent_draft(user_uuid: str) -> Optional[sqlite3.Row]:
    """Last confirmed send in this chat, including the final edited text."""
    with _lock:
        return get_conn().execute(
            "SELECT id, edited_text, generated_text, inbound_uuid FROM drafts "
            "WHERE user_uuid = ? AND status = 'sent' ORDER BY sent_at DESC, id DESC LIMIT 1",
            (user_uuid,),
        ).fetchone()


def last_sent_at(user_uuid: str) -> Optional[float]:
    with _lock:
        row = get_conn().execute(
            "SELECT MAX(sent_at) AS t FROM drafts WHERE user_uuid = ? AND status = 'sent'",
            (user_uuid,),
        ).fetchone()
    return row["t"] if row and row["t"] is not None else None


def pending_drafts_for_status() -> list[sqlite3.Row]:
    """All pending drafts for the dashboard's stuck count (no queue page limit)."""
    with _lock:
        return get_conn().execute(
            "SELECT guardrail_note, generated_text, regen_count, stale_note, user_edited "
            "FROM drafts WHERE status = 'pending'"
        ).fetchall()


def count_drafts(status: str) -> int:
    with _lock:
        row = get_conn().execute(
            "SELECT COUNT(*) AS c FROM drafts WHERE status = ?", (status,)
        ).fetchone()
    return int(row["c"]) if row else 0


# -------------------------------------------------------------------- Log API
def _insert_log(conn, level, category, message, detail=''):
    conn.execute('INSERT INTO logs(ts,level,category,message,detail) VALUES(?,?,?,?,?)',
                 (time.time(), level, category, message, detail))


def log_global(level: str, category: str, message: str, detail: str = '') -> None:
    """Installation audit only; never falls back to a character content store."""
    with _lock:
        conn = _technical_settings_conn()
        with conn:
            _insert_log(conn, level, category, message, detail)


def log(level: str, category: str, message: str, detail: str = "") -> None:
    from . import diagnostic_log
    caller = sys._getframe(1)
    diagnostic_log.record('autochat.log', level=level, category=category,
                          module=caller.f_globals.get('__name__'), function=caller.f_code.co_name, line=caller.f_lineno)
    from autoposter.workspaces import is_control_context
    if is_control_context() and _character_owner() is None:
        return log_global(level, category, message, detail)
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO logs(ts, level, category, message, detail) VALUES(?, ?, ?, ?, ?)",
            (time.time(), level, category, message, detail),
        )
        conn.commit()


def list_logs(limit: int = 200) -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM logs ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()


# ------------------------------------------------------------ Report-Auswertungen
def _scalar(sql: str, params: tuple) -> int:
    with _lock:
        row = get_conn().execute(sql, params).fetchone()
    return int(row[0] or 0) if row else 0


def sent_message_count(start: float, end: float) -> int:
    return _scalar("SELECT COUNT(*) FROM drafts WHERE status='sent' AND sent_at>=? AND sent_at<?",
                   (start, end))


def offers_sent_count(start: float, end: float) -> int:
    return _scalar("SELECT COUNT(*) FROM ppv_offers WHERE message_uuid IS NOT NULL "
                   "AND message_uuid!='' AND sent_at>=? AND sent_at<?", (start, end))


def purchases_count(start: float, end: float) -> int:
    return _scalar("SELECT COUNT(*) FROM ppv_offers WHERE purchased=1 "
                   "AND purchased_at>=? AND purchased_at<?", (start, end))


def revenue_between(start: float, end: float) -> int:
    return _scalar("SELECT SUM(price_cents) FROM ppv_offers WHERE purchased=1 "
                   "AND purchased_at>=? AND purchased_at<?", (start, end))


def activity_by_user(start: float, end: float) -> dict[str, dict]:
    """Pro Fan: Nachrichten (gesendet), PPV-Angebote (Bot), PPV-Käufe im Zeitraum."""
    out: dict[str, dict] = {}
    def _slot(u: str) -> dict:
        return out.setdefault(u, {"messages": 0, "offers": 0, "purchases": 0, "revenue_cents": 0})
    with _lock:
        conn = get_conn()
        for r in conn.execute("SELECT user_uuid, COUNT(*) c FROM drafts "
                              "WHERE status='sent' AND sent_at>=? AND sent_at<? GROUP BY user_uuid",
                              (start, end)):
            _slot(r["user_uuid"])["messages"] = int(r["c"])
        for r in conn.execute("SELECT user_uuid, COUNT(*) c FROM ppv_offers "
                              "WHERE message_uuid IS NOT NULL AND message_uuid!='' "
                              "AND sent_at>=? AND sent_at<? GROUP BY user_uuid", (start, end)):
            _slot(r["user_uuid"])["offers"] = int(r["c"])
        for r in conn.execute("SELECT user_uuid, COUNT(*) c, SUM(price_cents) rev FROM ppv_offers "
                              "WHERE purchased=1 AND purchased_at>=? AND purchased_at<? "
                              "GROUP BY user_uuid", (start, end)):
            slot = _slot(r["user_uuid"])
            slot["purchases"] = int(r["c"])
            slot["revenue_cents"] = int(r["rev"] or 0)
    return out


def offer_folders_by_user(reset_days: float = 0) -> dict[str, dict]:
    """Pro Fan: {offered: set(folders), purchased: set(folders)} aus allen ppv_offers.

    reset_days > 0: Angebote, die aelter als die Frist sind und nicht gekauft
    wurden, zaehlen nicht mehr als "angeboten" - genau wie in ppv_blocked_sets,
    damit die Dashboard-Quote zur tatsaechlichen Auswahl passt.
    """
    grenze = (time.time() - reset_days * 86400) if reset_days > 0 else None
    out: dict[str, dict] = {}
    with _lock:
        rows = get_conn().execute(
            "SELECT user_uuid, folder, MAX(purchased) AS p, MAX(sent_at) AS ts "
            "FROM ppv_offers GROUP BY user_uuid, folder").fetchall()
    for r in rows:
        if not r["folder"]:
            continue
        slot = out.setdefault(r["user_uuid"], {"offered": set(), "purchased": set()})
        if r["p"]:
            slot["purchased"].add(r["folder"])
            slot["offered"].add(r["folder"])
        elif grenze is None or (r["ts"] and float(r["ts"]) >= grenze):
            slot["offered"].add(r["folder"])
    return out


def chat_name_map() -> dict[str, tuple]:
    """{user_uuid: (handle, display_name)} fuer alle erfassten Chats."""
    with _lock:
        rows = get_conn().execute("SELECT user_uuid, handle, display_name FROM chats").fetchall()
    return {r["user_uuid"]: (r["handle"] or "", r["display_name"] or "") for r in rows}


def last_inbound_map() -> dict[str, float]:
    with _lock:
        rows = get_conn().execute(
            "SELECT user_uuid, last_inbound_at FROM chats WHERE last_inbound_at IS NOT NULL").fetchall()
    return {r["user_uuid"]: r["last_inbound_at"] for r in rows}


def set_conversion() -> list[dict]:
    """Pro Set: Angebote, Kaeufe, Umsatz, Conversion (aus ppv_offers)."""
    with _lock:
        rows = get_conn().execute(
            "SELECT folder, COUNT(*) offered, "
            "SUM(CASE WHEN purchased=1 THEN 1 ELSE 0 END) purchased, "
            "SUM(CASE WHEN purchased=1 THEN price_cents ELSE 0 END) revenue "
            "FROM ppv_offers WHERE folder IS NOT NULL AND folder!='' GROUP BY folder").fetchall()
    out = []
    for r in rows:
        offered = int(r["offered"] or 0)
        purchased = int(r["purchased"] or 0)
        out.append({"folder": r["folder"], "offered": offered, "purchased": purchased,
                    "revenue_cents": int(r["revenue"] or 0),
                    "conversion": (purchased / offered * 100) if offered else 0.0})
    return out


def non_buyers(min_offered: int = 3) -> list[dict]:
    """Fans mit vielen Angeboten aber 0 Kaeufen."""
    with _lock:
        rows = get_conn().execute(
            "SELECT user_uuid, COUNT(*) offered FROM ppv_offers GROUP BY user_uuid "
            "HAVING SUM(CASE WHEN purchased=1 THEN 1 ELSE 0 END)=0 AND COUNT(*)>=? "
            "ORDER BY offered DESC", (min_offered,)).fetchall()
    return [{"user_uuid": r["user_uuid"], "offered": int(r["offered"])} for r in rows]


def buyers_with_spend() -> list[dict]:
    """Fans mit >=1 Kauf: Gesamtumsatz + Anzahl Kaeufe."""
    with _lock:
        rows = get_conn().execute(
            "SELECT user_uuid, "
            "SUM(CASE WHEN purchased=1 THEN price_cents ELSE 0 END) revenue, "
            "SUM(CASE WHEN purchased=1 THEN 1 ELSE 0 END) purchases "
            "FROM ppv_offers GROUP BY user_uuid "
            "HAVING SUM(CASE WHEN purchased=1 THEN 1 ELSE 0 END)>0").fetchall()
    return [{"user_uuid": r["user_uuid"], "revenue_cents": int(r["revenue"] or 0),
             "purchases": int(r["purchases"])} for r in rows]


def revenue_kpis() -> dict:
    with _lock:
        row = get_conn().execute(
            "SELECT COUNT(*) offers, "
            "SUM(CASE WHEN purchased=1 THEN 1 ELSE 0 END) purchases, "
            "SUM(CASE WHEN purchased=1 THEN price_cents ELSE 0 END) revenue, "
            "COUNT(DISTINCT CASE WHEN purchased=1 THEN user_uuid END) buyers "
            "FROM ppv_offers").fetchone()
    offers = int(row["offers"] or 0)
    purchases = int(row["purchases"] or 0)
    revenue = int(row["revenue"] or 0)
    buyers = int(row["buyers"] or 0)
    return {"offers": offers, "purchases": purchases, "revenue_cents": revenue, "buyers": buyers,
            "avg_per_buyer_cents": int(revenue / buyers) if buyers else 0,
            "avg_price_cents": int(revenue / purchases) if purchases else 0,
            "conversion": (purchases / offers * 100) if offers else 0.0}


# --------------------------------------------------------------- PPV Folder API
def get_ppv_folder(name: str) -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM ppv_folders WHERE name = ?", (name,)
        ).fetchone()


def upsert_ppv_folder(name: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    with _lock:
        conn = get_conn()
        existing = conn.execute("SELECT 1 FROM ppv_folders WHERE name = ?", (name,)).fetchone()
        if existing is None:
            conn.execute("INSERT INTO ppv_folders(name) VALUES(?)", (name,))
        if fields:
            cols = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE ppv_folders SET {cols} WHERE name = ?",
                         (*fields.values(), name))
        conn.commit()


def list_ppv_folders() -> dict[str, sqlite3.Row]:
    """Als Dict {name: row} fuer schnellen Merge mit der Live-Ordnerliste."""
    with _lock:
        rows = get_conn().execute("SELECT * FROM ppv_folders").fetchall()
    return {r["name"]: r for r in rows}


def enabled_ppv_folders() -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM ppv_folders WHERE enabled = 1 ORDER BY name"
        ).fetchall()


# ---------------------------------------------------------------- PPV Media API
def get_ppv_media(media_uuid: str) -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM ppv_media WHERE media_uuid = ?", (media_uuid,)
        ).fetchone()


def upsert_ppv_media(media_uuid: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    with _lock:
        conn = get_conn()
        existing = conn.execute(
            "SELECT 1 FROM ppv_media WHERE media_uuid = ?", (media_uuid,)
        ).fetchone()
        if existing is None:
            conn.execute("INSERT INTO ppv_media(media_uuid) VALUES(?)", (media_uuid,))
        if fields:
            cols = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE ppv_media SET {cols} WHERE media_uuid = ?",
                         (*fields.values(), media_uuid))
        conn.commit()


def list_ppv_media(folder_name: str) -> dict[str, sqlite3.Row]:
    with _lock:
        rows = get_conn().execute(
            "SELECT * FROM ppv_media WHERE folder_name = ?", (folder_name,)
        ).fetchall()
    return {r["media_uuid"]: r for r in rows}


def folder_all_media_tags(folder_name: str) -> list[str]:
    """Vereinigt die selbst vergebenen Bild-Tags eines Ordners zu einer Tag-Liste.
    Damit qualifiziert ein Treffer in irgendeinem Bild das gesamte Set.
    Fanvue-KI-Tags werden bewusst NICHT beruecksichtigt (nur Anzeige)."""
    with _lock:
        rows = get_conn().execute(
            "SELECT tags FROM ppv_media WHERE folder_name = ?", (folder_name,)
        ).fetchall()
    tags: set[str] = set()
    for r in rows:
        for t in (r["tags"] or "").split(","):
            t = t.strip().lower()
            if t:
                tags.add(t)
    return sorted(tags)


# ----------------------------------------------------------------- PPV State API
def get_ppv_state(user_uuid: str) -> sqlite3.Row:
    with _lock:
        conn = get_conn()
        row = conn.execute("SELECT * FROM ppv_state WHERE user_uuid = ?", (user_uuid,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO ppv_state(user_uuid, updated_at) VALUES(?, ?)",
                         (user_uuid, time.time()))
            conn.commit()
            row = conn.execute("SELECT * FROM ppv_state WHERE user_uuid = ?", (user_uuid,)).fetchone()
        return row


def update_ppv_state(user_uuid: str, **fields: Any) -> None:
    get_ppv_state(user_uuid)  # sicherstellen, dass die Zeile existiert
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        conn = get_conn()
        conn.execute(f"UPDATE ppv_state SET {cols} WHERE user_uuid = ?",
                     (*fields.values(), user_uuid))
        conn.commit()


def ppv_offered_sets(user_uuid: str) -> list[str]:
    row = get_ppv_state(user_uuid)
    try:
        return json.loads(row["offered_sets"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return []


def ppv_purchased_sets(user_uuid: str) -> list[str]:
    row = get_ppv_state(user_uuid)
    try:
        return json.loads(row["purchased_sets"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return []


def add_ppv_offered(user_uuid: str, folder_name: str) -> None:
    sets = ppv_offered_sets(user_uuid)
    if folder_name not in sets:
        sets.append(folder_name)
        update_ppv_state(user_uuid, offered_sets=json.dumps(sets))


def add_ppv_purchased(user_uuid: str, folder_name: str) -> None:
    sets = ppv_purchased_sets(user_uuid)
    if folder_name and folder_name not in sets:
        sets.append(folder_name)
        update_ppv_state(user_uuid, purchased_sets=json.dumps(sets))


def remove_ppv_purchased(user_uuid: str, folder_name: str) -> None:
    sets = ppv_purchased_sets(user_uuid)
    if folder_name in sets:
        sets.remove(folder_name)
        update_ppv_state(user_uuid, purchased_sets=json.dumps(sets))


def reset_ppv_offered(user_uuid: str) -> None:
    update_ppv_state(user_uuid, offered_sets="[]")


def remove_ppv_offered(user_uuid: str, folder_name: str) -> None:
    sets = ppv_offered_sets(user_uuid)
    if folder_name in sets:
        sets.remove(folder_name)
        update_ppv_state(user_uuid, offered_sets=json.dumps(sets))


# --------------------------------------------------------------- PPV Offer API
def create_ppv_offer(user_uuid: str, handle: str, folder: str, price_cents: int,
                     media_count: int, message_uuid: str) -> int:
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "INSERT INTO ppv_offers(user_uuid, handle, folder, price_cents, media_count, "
            "message_uuid, sent_at, purchased) VALUES(?, ?, ?, ?, ?, ?, ?, 0)",
            (user_uuid, handle, folder, price_cents, media_count, message_uuid, time.time()),
        )
        conn.commit()
        return int(cur.lastrowid)


def create_purchased_offer(user_uuid: str, handle: str, folder: str, price_cents: int,
                           purchased_at: float) -> None:
    """Legt ein bereits als gekauft markiertes Angebot an (fuer CSV-Import)."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO ppv_offers(user_uuid, handle, folder, price_cents, media_count, "
            "message_uuid, sent_at, purchased, purchased_at) VALUES(?, ?, ?, ?, 0, '', ?, 1, ?)",
            (user_uuid, handle, folder, price_cents, purchased_at, purchased_at))
        conn.commit()


def has_offer_for_folder(user_uuid: str, folder: str) -> bool:
    with _lock:
        row = get_conn().execute(
            "SELECT 1 FROM ppv_offers WHERE user_uuid = ? AND folder = ? LIMIT 1",
            (user_uuid, folder)).fetchone()
    return row is not None


def list_ppv_offers(user_uuid: str, limit: int = 100) -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM ppv_offers WHERE user_uuid = ? ORDER BY sent_at DESC LIMIT ?",
            (user_uuid, limit),
        ).fetchall()


def open_ppv_offers(user_uuid: str) -> list[sqlite3.Row]:
    """Noch nicht als gekauft markierte Angebote mit Message-UUID."""
    with _lock:
        return get_conn().execute(
            "SELECT * FROM ppv_offers WHERE user_uuid = ? AND purchased = 0 "
            "AND message_uuid IS NOT NULL AND message_uuid != ''",
            (user_uuid,),
        ).fetchall()


def mark_ppv_offer_purchased(offer_id: int, purchased_at: float) -> None:
    with _lock:
        conn = get_conn()
        conn.execute("UPDATE ppv_offers SET purchased = 1, purchased_at = ? WHERE id = ?",
                     (purchased_at, offer_id))
        conn.commit()


def mark_offer_purchased_by_folder(user_uuid: str, folder: str, purchased_at: float) -> None:
    """Markiert das juengste offene Angebot dieses Sets als gekauft (manuelle Markierung)."""
    with _lock:
        conn = get_conn()
        row = conn.execute(
            "SELECT id FROM ppv_offers WHERE user_uuid = ? AND folder = ? AND purchased = 0 "
            "ORDER BY sent_at DESC LIMIT 1", (user_uuid, folder)).fetchone()
        if row:
            conn.execute("UPDATE ppv_offers SET purchased = 1, purchased_at = ? WHERE id = ?",
                         (purchased_at, row["id"]))
            conn.commit()


def set_folder_offers_purchased(user_uuid: str, folder: str, purchased: bool,
                                purchased_at: Optional[float] = None) -> None:
    """Setzt den Kauf-Status ALLER Angebote eines Sets fuer diesen Fan."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE ppv_offers SET purchased = ?, purchased_at = ? WHERE user_uuid = ? AND folder = ?",
            (1 if purchased else 0, purchased_at if purchased else None, user_uuid, folder))
        conn.commit()


def ppv_blocked_sets(user_uuid: str, reset_days: float = 0) -> set:
    """Sets, die diesem Fan gerade NICHT (erneut) angeboten werden duerfen.

    reset_days > 0: Ein Angebot sperrt nur so lange. Danach darf dasselbe Set
    noch einmal geschickt werden - der Fan hat es damals nicht gekauft, ein
    zweiter Anlauf nach einigen Tagen ist also legitim.

    GEKAUFTE Sets bleiben immer gesperrt: dafuer hat der Fan bezahlt, das
    duerfte er kein zweites Mal angeboten bekommen.

    Ohne Zeitangaben (Alt-Eintraege aus offered_sets ohne passenden Datensatz
    in ppv_offers) gilt das Angebot als alt und damit als abgelaufen - andernfalls
    blieben diese Sets fuer immer gesperrt und die Einstellung waere wirkungslos.
    """
    gekauft = set(ppv_purchased_sets(user_uuid))
    daten = folder_offer_dates(user_uuid)
    gekauft |= {f for f, d in daten.items() if d.get("purchased_at")}

    if reset_days <= 0:
        return (gekauft | set(ppv_offered_sets(user_uuid))
                | ppv_offered_folders(user_uuid))

    grenze = time.time() - reset_days * 86400
    frisch = {f for f, d in daten.items()
              if d.get("offered_at") and float(d["offered_at"]) >= grenze}
    return gekauft | frisch


def ppv_offered_folders(user_uuid: str) -> set:
    """Alle Ordner, die diesem Fan schon angeboten wurden (aus ppv_offers)."""
    with _lock:
        rows = get_conn().execute(
            "SELECT DISTINCT folder FROM ppv_offers WHERE user_uuid = ?", (user_uuid,)).fetchall()
    return {r["folder"] for r in rows if r["folder"]}


def folder_offer_dates(user_uuid: str) -> dict:
    """Je Ordner: juengstes Angebots- und Kaufdatum -> {folder: {offered_at, purchased_at}}."""
    with _lock:
        rows = get_conn().execute(
            "SELECT folder, MAX(sent_at) AS offered_at, "
            "MAX(CASE WHEN purchased = 1 THEN purchased_at END) AS purchased_at "
            "FROM ppv_offers WHERE user_uuid = ? GROUP BY folder", (user_uuid,)).fetchall()
    return {r["folder"]: {"offered_at": r["offered_at"], "purchased_at": r["purchased_at"]}
            for r in rows}


def delete_offers_for_folder(user_uuid: str, folder: str) -> None:
    """Loescht alle Angebots-Datensaetze eines Sets fuer diesen Fan (Reset)."""
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM ppv_offers WHERE user_uuid = ? AND folder = ?",
                     (user_uuid, folder))
        conn.commit()


def ensure_offer(user_uuid: str, handle: str, folder: str, price_cents: int = 0) -> None:
    """Stellt sicher, dass es mind. einen Angebots-Datensatz fuer (Fan, Set) gibt."""
    if not has_offer_for_folder(user_uuid, folder):
        create_ppv_offer(user_uuid, handle, folder, price_cents, 0, "")


def ppv_offer_stats(user_uuid: str) -> dict[str, Any]:
    with _lock:
        row = get_conn().execute(
            "SELECT COUNT(*) AS offered, "
            "SUM(CASE WHEN purchased = 1 THEN 1 ELSE 0 END) AS purchased, "
            "SUM(CASE WHEN purchased = 1 THEN price_cents ELSE 0 END) AS revenue_cents "
            "FROM ppv_offers WHERE user_uuid = ?", (user_uuid,)).fetchone()
    offered = row["offered"] or 0
    purchased = row["purchased"] or 0
    return {"offered": offered, "purchased": purchased,
            "revenue_cents": row["revenue_cents"] or 0,
            "conversion": (purchased / offered * 100) if offered else 0.0}


# --------------------------------------------------------- Chatverlauf (lokal)
# Der Poller holt den Verlauf ohnehin bei jedem Durchlauf aus der Fanvue-API.
# Hier wird er nebenbei festgehalten - ohne einen einzigen zusaetzlichen
# API-Aufruf. Grundlage fuer das Gedaechtnis, das mehr als die letzten 15
# Nachrichten verdichten koennen soll.

def insert_messages(rows: list[dict[str, Any]]) -> int:
    """Schreibt normalisierte Nachrichten. Duplikate werden ueber msg_uuid
    stillschweigend verworfen. Gibt die Anzahl NEU gespeicherter Zeilen zurueck."""
    if not rows:
        return 0
    now = time.time()
    with _lock:
        conn = get_conn()
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO messages "
            "(user_uuid, msg_uuid, direction, text, has_media, msg_type, sent_at, seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(r["user_uuid"], r["msg_uuid"], r["direction"], r["text"],
              1 if r.get("has_media") else 0, r.get("msg_type") or "",
              r.get("sent_at"), now) for r in rows if r.get("msg_uuid")],
        )
        conn.commit()
        return conn.total_changes - before


def messages_since(user_uuid: str, after_id: int = 0, limit: int = 80) -> list[sqlite3.Row]:
    """Nachrichten NACH after_id, chronologisch. Bei Ueberlauf werden die
    NEUESTEN limit Nachrichten geliefert - eine Verdichtung soll lieber den
    aktuellen Rand sehen als einen abgeschnittenen Anfang."""
    with _lock:
        rows = get_conn().execute(
            "SELECT * FROM messages WHERE user_uuid = ? AND id > ? "
            "ORDER BY id DESC LIMIT ?", (user_uuid, int(after_id or 0), int(limit))
        ).fetchall()
    return list(reversed(rows))


def messages_chronological(user_uuid: str, limit: int = 100000) -> list[sqlite3.Row]:
    """Alle Nachrichten eines Fans in ECHTER Zeitreihenfolge.

    Nicht ueber die id sortieren: Fanvue liefert den Verlauf seitenweise mit der
    NEUESTEN Seite zuerst. Beim nachtraeglichen Einlesen bekommen die aeltesten
    Nachrichten dadurch die hoechsten ids - nach id sortiert liefe die
    Verdichtung rueckwaerts durch die Geschichte, und das Gedaechtnis endete
    beim aeltesten Stand statt beim aktuellen.
    """
    with _lock:
        return get_conn().execute(
            "SELECT * FROM messages WHERE user_uuid = ? "
            "ORDER BY COALESCE(sent_at, seen_at) ASC, id ASC LIMIT ?",
            (user_uuid, int(limit))).fetchall()


def messages_tail_chronological(user_uuid: str, limit: int) -> list[sqlite3.Row]:
    """Die JUENGSTEN `limit` Nachrichten, zurueckgegeben in echter Zeitreihenfolge.

    messages_chronological() schneidet am falschen Ende ab: es sortiert aufsteigend
    und setzt das LIMIT dahinter, liefert also die AELTESTEN N. Fuer den Deckel
    beim Einlesen braucht es das Gegenteil - innen absteigend holen, aussen drehen.
    limit <= 0 heisst: kein Deckel.
    """
    if limit <= 0:
        return messages_chronological(user_uuid)
    with _lock:
        return get_conn().execute(
            "SELECT * FROM (SELECT * FROM messages WHERE user_uuid = ? "
            "  ORDER BY COALESCE(sent_at, seen_at) DESC, id DESC LIMIT ?) "
            "ORDER BY COALESCE(sent_at, seen_at) ASC, id ASC",
            (user_uuid, int(limit))).fetchall()


def fan_message_counts(uuids: list[str]) -> dict[str, int]:
    """Anzahl gespeicherter FAN-Nachrichten je Fan, fuer alle auf einmal.

    Je Fan einzeln zu zaehlen waere auf einer vollen Subs-Seite ein Dutzend
    Abfragen mehr - dieselbe Ueberlegung wie bei _insights_for und get_many.
    """
    if not uuids:
        return {}
    out: dict[str, int] = {}
    with _lock:
        conn = get_conn()
        for i in range(0, len(uuids), 400):          # Grenze fuer Platzhalter
            teil = uuids[i:i + 400]
            marks = ",".join("?" for _ in teil)
            for row in conn.execute(
                    f"SELECT user_uuid, COUNT(*) AS n FROM messages "
                    f"WHERE direction = 'in' AND user_uuid IN ({marks}) "
                    f"GROUP BY user_uuid", teil):
                out[row["user_uuid"]] = int(row["n"])
    return out


def backfills_since(ts: float) -> int:
    """Wie viele Verlaeufe seit `ts` eingelesen wurden - Bremse fuer die Automatik.

    Bewusst aus der Tabelle statt aus einem Zaehler im Arbeitsspeicher: ein
    Neustart darf die Stundenbremse nicht auf null zuruecksetzen.
    """
    with _lock:
        row = get_conn().execute(
            "SELECT COUNT(*) AS n FROM chats WHERE COALESCE(backfill_at, 0) > ?",
            (float(ts),)).fetchone()
    return int((row["n"] if row else 0) or 0)


def reset_running_backfills() -> int:
    """Beim Start haengengebliebene Laeufe freigeben.

    Die Warteschlange lebt nur im Arbeitsspeicher. Ohne das steckt ein Fan nach
    einem Absturz oder Neustart fuer immer auf 'running' und wird nie eingelesen.
    """
    with _lock:
        conn = get_conn()
        before = conn.total_changes
        conn.execute("UPDATE chats SET backfill_state = '' "
                     "WHERE backfill_state IN ('queued', 'running')")
        conn.commit()
        return conn.total_changes - before


def resync_memory_dirty(user_uuid: str, last_msg_id: int) -> int:
    """Setzt den Zaehler auf die Fan-Nachrichten NACH `last_msg_id`.

    Hart auf 0 zu setzen waere falsch: waehrend eines langen Einlesens schreibt
    der Poller weiter mit, und genau diese Nachrichten muessen faellig bleiben.
    """
    with _lock:
        conn = get_conn()
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE user_uuid = ? "
            "AND direction = 'in' AND id > ?", (user_uuid, int(last_msg_id))).fetchone()
        n = int((row["n"] if row else 0) or 0)
        jetzt = time.time()
        conn.execute("UPDATE chat_memory SET dirty_count = ?, last_run_at = ?, "
                     "updated_at = ? WHERE user_uuid = ?", (n, jetzt, jetzt, user_uuid))
        conn.commit()
        return n


def last_message_id(user_uuid: str) -> int:
    with _lock:
        row = get_conn().execute(
            "SELECT MAX(id) AS m FROM messages WHERE user_uuid = ?", (user_uuid,)).fetchone()
    return int((row["m"] if row else 0) or 0)


def fan_message_count(user_uuid: str) -> int:
    """Wie viele eigene Nachrichten des Fans liegen lokal vor."""
    with _lock:
        row = get_conn().execute(
            "SELECT COUNT(*) AS n FROM messages WHERE user_uuid = ? AND direction = 'in'",
            (user_uuid,)).fetchone()
    return int((row["n"] if row else 0) or 0)


def message_count(user_uuid: str = "") -> int:
    with _lock:
        if user_uuid:
            row = get_conn().execute(
                "SELECT COUNT(*) AS n FROM messages WHERE user_uuid = ?", (user_uuid,)).fetchone()
        else:
            row = get_conn().execute("SELECT COUNT(*) AS n FROM messages").fetchone()
    return int((row["n"] if row else 0) or 0)


def purge_old_messages(days: int) -> int:
    """Loescht Rohnachrichten aelter als `days`. 0 oder negativ = nichts tun."""
    if not days or days <= 0:
        return 0
    cutoff = time.time() - days * 86400.0
    with _lock:
        conn = get_conn()
        before = conn.total_changes
        # sent_at kann fehlen (API ohne Zeitstempel) - dann greift seen_at.
        conn.execute("DELETE FROM messages WHERE COALESCE(sent_at, seen_at) < ?", (cutoff,))
        conn.commit()
        return conn.total_changes - before


# ------------------------------------------------------------- Gedaechtnis API
def get_memory_row(user_uuid: str) -> Optional[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM chat_memory WHERE user_uuid = ?", (user_uuid,)).fetchone()


def memory_rows(uuids: Optional[list[str]] = None) -> dict[str, sqlite3.Row]:
    """Alle Gedaechtnis-Zeilen auf einmal. Fuer Listenansichten gedacht: eine
    Abfrage statt einer pro Fan-Karte."""
    with _lock:
        conn = get_conn()
        if uuids is None:
            rows = conn.execute("SELECT * FROM chat_memory").fetchall()
        elif not uuids:
            return {}
        else:
            out: dict[str, sqlite3.Row] = {}
            # SQLite-Parametergrenze im Blick behalten
            for i in range(0, len(uuids), 400):
                chunk = uuids[i:i + 400]
                marks = ",".join("?" for _ in chunk)
                for r in conn.execute(
                        f"SELECT * FROM chat_memory WHERE user_uuid IN ({marks})", chunk):
                    out[r["user_uuid"]] = r
            return out
    return {r["user_uuid"]: r for r in rows}


def upsert_memory(user_uuid: str, **fields: Any) -> None:
    """Legt die Zeile bei Bedarf an und schreibt die uebergebenen Felder."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT OR IGNORE INTO chat_memory (user_uuid, updated_at) VALUES (?, ?)",
            (user_uuid, time.time()))
        if fields:
            fields["updated_at"] = time.time()
            cols = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE chat_memory SET {cols} WHERE user_uuid = ?",
                         list(fields.values()) + [user_uuid])
        conn.commit()


def bump_memory_dirty(user_uuid: str, n: int = 1) -> None:
    """Zaehlt neue Fan-Nachrichten seit der letzten Verdichtung."""
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO chat_memory (user_uuid, dirty_count, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_uuid) DO UPDATE SET "
            "dirty_count = chat_memory.dirty_count + excluded.dirty_count, "
            "updated_at = excluded.updated_at",
            (user_uuid, int(n), time.time()))
        conn.commit()


def memory_candidates(now: float, min_interval_seconds: float, limit: int) -> list[sqlite3.Row]:
    """Faellige Chats fuer die Verdichtung: mindestens eine neue Fan-Nachricht und
    der Mindestabstand ist eingehalten.

    Sortiert nach der aeltesten Verdichtung zuerst - sonst koennte ein einzelner
    Vielschreiber, der die Schwelle staendig reisst, das Kontingent pro Durchlauf
    allein aufbrauchen und ruhigere Fans nie drankommen lassen.
    """
    with _lock:
        return get_conn().execute(
            "SELECT m.*, c.last_inbound_at, c.bot_enabled, c.memory_mode "
            "FROM chat_memory m "
            "JOIN chats c ON c.user_uuid = m.user_uuid "
            "WHERE m.dirty_count > 0 "
            "AND (m.last_run_at IS NULL OR m.last_run_at <= ?) "
            # Ein Fan, der ausdruecklich auf 'off' steht, kostet auch keinen
            # Verdichtungs-Aufruf.
            "AND COALESCE(c.memory_mode, '') <> 'off' "
            # Waehrend ein Verlauf eingelesen wird, darf die normale Verdichtung
            # denselben Fan nicht anfassen: beide schreiben ueber save() in
            # chat_memory, der Letzte gewinnt - einer der beiden Staende waere weg.
            "AND COALESCE(c.backfill_state, '') NOT IN ('queued', 'running') "
            "ORDER BY COALESCE(m.last_run_at, 0) ASC LIMIT ?",
            (now - min_interval_seconds, int(limit)),
        ).fetchall()


def add_memory_log(user_uuid: str, action: str, layer: str,
                   content: str, model: str = "") -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO memory_log (user_uuid, ts, action, layer, content, model) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_uuid, time.time(), action, layer, (content or "")[:500], model or ""))
        conn.commit()


def list_memory_log(user_uuid: str, limit: int = 50) -> list[sqlite3.Row]:
    with _lock:
        return get_conn().execute(
            "SELECT * FROM memory_log WHERE user_uuid = ? ORDER BY ts DESC LIMIT ?",
            (user_uuid, int(limit))).fetchall()


def delete_memory(user_uuid: str) -> None:
    """Gedaechtnis, Protokoll und Rohnachrichten eines Fans restlos entfernen."""
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM chat_memory WHERE user_uuid = ?", (user_uuid,))
        conn.execute("DELETE FROM memory_log WHERE user_uuid = ?", (user_uuid,))
        conn.execute("DELETE FROM messages WHERE user_uuid = ?", (user_uuid,))
        conn.commit()


# ---------------------------------------------------- Zwischenspeicher (API)
def get_api_cache(key: str) -> Optional[dict[str, Any]]:
    """Gespeicherte Antwort oder None. Defekte Eintraege gelten als nicht da."""
    with _lock:
        row = get_conn().execute(
            "SELECT data, updated_at FROM api_cache WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return {"data": json.loads(row["data"]), "updated_at": float(row["updated_at"] or 0)}
    except (TypeError, ValueError):
        return None


def set_api_cache(key: str, data: Any) -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO api_cache (key, data, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET data = excluded.data, "
            "updated_at = excluded.updated_at",
            (key, json.dumps(data, ensure_ascii=False), time.time()))
        conn.commit()


def clear_api_cache(prefix: str = "") -> None:
    with _lock:
        conn = get_conn()
        if prefix:
            conn.execute("DELETE FROM api_cache WHERE key LIKE ?", (prefix + "%",))
        else:
            conn.execute("DELETE FROM api_cache")
        conn.commit()
