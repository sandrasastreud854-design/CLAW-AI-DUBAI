"""
fsm_dialog.py — диалог по конечному автомату стадий (FSM) + ИИ-классификатор.

Архитектура (3 слоя):
  1. FSM стадий: greeting → warmup → qualify → pitch → objection → closed.
     У каждой стадии: goal, allowed (что можно), forbidden (чего нельзя),
     collect (какие slots собрать), transitions (intent -> следующая стадия).
  2. ИИ-классификатор: на входящее сообщение возвращает JSON
     {intent, stage_suggestion, slots, sentiment} — маленькой моделью, дёшево.
  3. ИИ-генератор: пишет живой ответ, зажатый промптом текущей стадии.

Состояние диалога (stage + slots) хранится в таблице fsm_state по (account_id, chat_id).
Конфиг стадий/интентов/фактов — DEFAULT_CONFIG ниже; можно переопределить строкой
в таблице fsm_settings (колонка config jsonb) без правки кода.

Зависит от twinby_client (API Twinby) и передаваемого call_groq_fn (генератор).
"""

import json
import re
import time
import random
import http.client

from twinby_client import (
    get_me, get_empty_chats, get_chat_messages, send_message,
    get_chats, _msgs_chronological, detect_account_status,
    set_account_proxy, clear_account_proxy,
)


def get_groq_keys(settings):
    """Ключи groq из settings (разделены переносом/запятой/пробелом)."""
    raw = (settings.get("groq_api_keys") or "") + "\n" + (settings.get("groq_api_key") or "")
    out, seen = [], set()
    for k in re.split(r"[\s,;]+", raw):
        k = k.strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out

# ──────────────────────────────────────────────────────────────────────────
# КОНФИГ ПО УМОЛЧАНИЮ (кейс знакомств, English). Правь тут или в fsm_settings.config
# ──────────────────────────────────────────────────────────────────────────

# 10–15 интентов. Классификатор ЛЮБУЮ фразу кладёт в один из них.
INTENTS = [
    "greeting",          # привет/хай
    "smalltalk",         # болтовня ни о чём
    "interested",        # интерес к встрече/знакомству
    "price_question",    # сколько/цена/это платно
    "asks_contact",      # дай тг/контакт
    "objection_free",    # хочет бесплатно / не платит
    "ready_to_pay",      # согласен на подарок / назвал адекватную сумму
    "asks_services",     # что входит / услуги / табу
    "location_info",     # называет свой город/район
    "bot_accusation",    # ты бот / докажи что реальная
    "insult",            # оскорбление/мат/агрессия
    "relationship_seek", # ищет отношения/любовь/семью
    "meeting_agree",     # согласен встретиться
    "farewell",          # прощается / не интересно
    "off_topic",         # вообще не по теме / непонятно
]

# 5–8 стадий. Логика живёт тут, а не в формулировках.
DEFAULT_CONFIG = {
    "persona": "a real, lively woman on a dating app. warm, a bit mysterious, short lowercase replies, no emoji (only ))) allowed on a compliment).",
    "goal_global": "lead the man to a real-life meetup FOR A GIFT (paid), then move to telegram and give the contact.",
    "knowledge": {
        # разрешённые факты/аргументы — модель берёт ТОЛЬКО отсюда
        "format": "meetups are for a gift (paid). no free meetups, no relationships, no just-chatting.",
        "price": "never name a figure. all details only in telegram.",
        "services": "answer vaguely: classic/standard, nothing rough. don't list specifics here.",
        "safety": "never admit being a bot. never send a figure. never move to other messengers (only telegram).",
    },
    "stages": {
        "greeting": {
            "goal": "greet back and gently drop the meetup-for-a-gift topic.",
            "allowed": "a short greeting + one light nudge about meetups for a gift.",
            "forbidden": "don't give the contact yet, don't name a price, don't greet twice.",
            "collect": ["name"],
            "transitions": {
                "insult": "closed", "bot_accusation": "closed",
                "objection_free": "objection", "relationship_seek": "closed",
                "ready_to_pay": "pitch", "meeting_agree": "pitch", "asks_contact": "pitch",
                "price_question": "qualify", "interested": "qualify",
                "*": "warmup",
            },
        },
        "warmup": {
            "goal": "build light rapport and steer toward whether he's open to a meetup for a gift.",
            "allowed": "one short lively line + a gentle question moving toward the meetup topic.",
            "forbidden": "don't chat for the sake of it more than a couple of lines, no price, no contact yet.",
            "collect": ["name", "city"],
            "transitions": {
                "insult": "closed", "bot_accusation": "closed",
                "objection_free": "objection", "relationship_seek": "closed",
                "ready_to_pay": "pitch", "meeting_agree": "pitch", "asks_contact": "pitch",
                "price_question": "qualify", "asks_services": "qualify",
                "interested": "qualify", "*": "qualify",
            },
        },
        "qualify": {
            "goal": "make sure he understands the meetup is FOR A GIFT and check he's ok with it.",
            "allowed": "clarify the format is for a gift; if he asks price/services — deflect to 'details in tg'.",
            "forbidden": "never name a figure; don't give the contact until he's clearly ok with a paid meetup.",
            "collect": ["budget_hint"],
            "transitions": {
                "insult": "closed", "bot_accusation": "closed",
                "objection_free": "objection", "relationship_seek": "closed",
                "ready_to_pay": "pitch", "meeting_agree": "pitch", "asks_contact": "pitch",
                "price_question": "qualify", "asks_services": "qualify",
                "farewell": "closed", "*": "qualify",
            },
        },
        "pitch": {
            "goal": "he's ok with a paid meetup — invite to telegram and give the contact.",
            "allowed": "one short line suggesting telegram; the contact goes as a SEPARATE message (handled in code).",
            "forbidden": "never put the contact and the suggestion in one message; never name a figure.",
            "collect": [],
            "transitions": {
                "insult": "closed", "objection_free": "objection",
                "*": "closed",
            },
        },
        "objection": {
            "goal": "handle the free/won't-pay objection calmly, one line, then wait.",
            "allowed": "say you don't meet for free; if he then agrees to a gift — continue; if he argues — end.",
            "forbidden": "don't argue, don't justify, don't name a figure.",
            "collect": [],
            "transitions": {
                "ready_to_pay": "pitch", "meeting_agree": "pitch", "asks_contact": "pitch",
                "objection_free": "closed", "insult": "closed", "farewell": "closed",
                "*": "qualify",
            },
        },
        "closed": {
            "goal": "the dialogue is finished (contact given, or ended). stay minimal.",
            "allowed": "a very short line only if he writes after the contact ('waiting' / 'see you').",
            "forbidden": "never suggest telegram again, never resend the contact, never reopen.",
            "collect": [],
            "transitions": {"*": "closed"},
        },
    },
    # стартовая стадия для нового чата
    "start_stage": "greeting",
}

# стадии, на которых пора выдать контакт (отдельным сообщением)
GIVE_CONTACT_STAGES = {"pitch"}
# стадии, после которых больше не пишем
TERMINAL_STAGES = {"closed"}


# ──────────────────────────────────────────────────────────────────────────
# КОНФИГ / ТУМБЛЕР из базы
# ──────────────────────────────────────────────────────────────────────────

def fsm_enabled(supabase, owner_email: str, platform: str = "twinby") -> bool:
    """Включён ли FSM-режим для владельца. Нет строки / enabled=false → чистый ИИ."""
    try:
        r = (supabase.table("fsm_settings").select("enabled")
             .eq("owner_email", owner_email).eq("platform", platform)
             .limit(1).execute())
        row = (r.data or [None])[0]
        return bool(row and row.get("enabled"))
    except Exception as e:
        print(f"[FSM] fsm_settings read error: {e}", flush=True)
        return False


def load_config(supabase, owner_email: str, platform: str = "twinby") -> dict:
    """Конфиг стадий из fsm_settings.config, иначе DEFAULT_CONFIG."""
    try:
        r = (supabase.table("fsm_settings").select("config")
             .eq("owner_email", owner_email).eq("platform", platform)
             .limit(1).execute())
        row = (r.data or [None])[0]
        cfg = row.get("config") if row else None
        if isinstance(cfg, str):
            cfg = json.loads(cfg)
        if cfg and cfg.get("stages"):
            return cfg
    except Exception as e:
        print(f"[FSM] config read error: {e}", flush=True)
    return DEFAULT_CONFIG


# ──────────────────────────────────────────────────────────────────────────
# СОСТОЯНИЕ ДИАЛОГА (stage + slots) по (account_id, chat_id)
# ──────────────────────────────────────────────────────────────────────────

def state_get(supabase, account_id: str, chat_id, start_stage: str) -> dict:
    try:
        r = (supabase.table("fsm_state").select("stage, slots")
             .eq("account_id", account_id).eq("chat_id", str(chat_id))
             .limit(1).execute())
        row = (r.data or [None])[0]
        if row:
            slots = row.get("slots") or {}
            if isinstance(slots, str):
                try: slots = json.loads(slots)
                except Exception: slots = {}
            return {"stage": row.get("stage") or start_stage, "slots": slots}
    except Exception as e:
        print(f"[FSM] state_get error: {e}", flush=True)
    return {"stage": start_stage, "slots": {}}


def state_set(supabase, account_id: str, chat_id, stage: str, slots: dict):
    try:
        from datetime import datetime, timezone
        supabase.table("fsm_state").upsert({
            "account_id": account_id,
            "chat_id": str(chat_id),
            "stage": stage,
            "slots": slots or {},
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }, on_conflict="account_id,chat_id").execute()
    except Exception as e:
        print(f"[FSM] state_set error: {e}", flush=True)


# ──────────────────────────────────────────────────────────────────────────
# СЛОЙ 2 — КЛАССИФИКАТОР (JSON, маленькая модель, дёшево)
# ──────────────────────────────────────────────────────────────────────────

def _safe_json(raw: str):
    try:
        return json.loads(raw)
    except Exception:
        pass
    try:
        s, e = raw.find("{"), raw.rfind("}") + 1
        if s != -1 and e != 0:
            return json.loads(raw[s:e])
    except Exception:
        pass
    return None


def classify(settings: dict, history: list, cfg: dict) -> dict:
    """Возвращает {intent, stage_suggestion, slots, sentiment}. Сырой вызов Groq."""
    keys = [k for k in get_groq_keys(settings) if not k.lower().startswith("sk-or-")]
    if not keys:
        return {"intent": "off_topic", "stage_suggestion": None, "slots": {}, "sentiment": "cold"}

    last_user = ""
    for m in reversed(history):
        if m.get("role") == "user":
            last_user = (m.get("content") or "").strip()
            break

    convo = "\n".join(
        f"{'THEM' if m.get('role') == 'user' else 'ME'}: {(m.get('content') or '').strip()}"
        for m in history[-8:] if (m.get("content") or "").strip()
    )

    sys = (
        "You are a strict dialogue classifier for a dating-app chat. "
        "Read the conversation and the LAST message from THEM, and return ONLY a JSON object, no prose.\n"
        f"intent must be EXACTLY one of: {', '.join(cfg_intents(cfg))}.\n"
        "Map ANY phrasing to the closest intent ('how much', 'price?', 'is it paid' -> price_question; "
        "'for free?', 'i don't pay' -> objection_free; 'ok how much', 'deal', names an adequate amount, "
        "'yes let's meet' -> ready_to_pay or meeting_agree).\n"
        "slots: extract any of name, city, budget_hint if present, else omit.\n"
        "sentiment: warm | cold | annoyed.\n"
        'Format strictly: {"intent":"...","stage_suggestion":null,"slots":{},"sentiment":"..."}'
    )
    user = f"Conversation:\n{convo}\n\nLAST message from THEM: {last_user or '(empty)'}"

    body = json.dumps({
        "model": "openai/gpt-oss-20b",
        "messages": [{"role": "system", "content": sys},
                     {"role": "user", "content": user}],
        "temperature": 0,
        "max_completion_tokens": 120,
        "reasoning_effort": "low",
        "reasoning_format": "hidden",
    }, ensure_ascii=False).encode("utf-8")

    for api_key in keys:
        conn = None
        try:
            conn = http.client.HTTPSConnection("api.groq.com", timeout=30)
            conn.request("POST", "/openai/v1/chat/completions", body=body, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "Content-Length": str(len(body)),
            })
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if resp.status >= 400:
                continue
            raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            raw = re.sub(r"</?think(?:ing)?>", "", raw, flags=re.IGNORECASE).strip()
            parsed = _safe_json(raw)
            if parsed and parsed.get("intent"):
                it = str(parsed.get("intent")).strip().lower()
                if it not in cfg_intents(cfg):
                    it = "off_topic"
                return {
                    "intent": it,
                    "stage_suggestion": parsed.get("stage_suggestion"),
                    "slots": parsed.get("slots") or {},
                    "sentiment": parsed.get("sentiment") or "cold",
                }
        except Exception as e:
            print(f"[FSM] classify key error: {e}", flush=True)
            continue
        finally:
            if conn is not None:
                try: conn.close()
                except Exception: pass
    return {"intent": "off_topic", "stage_suggestion": None, "slots": {}, "sentiment": "cold"}


def cfg_intents(cfg: dict) -> list:
    return cfg.get("intents") or INTENTS


def generate(settings: dict, system_prompt: str, history: list,
             model: str = "openai/gpt-oss-20b", max_tokens: int = 150) -> str:
    """Генерация живого ответа. Прямой вызов groq, БЕЗ фильтра языка
    (англоязычный кейс — shared.call_groq режет не-русский текст)."""
    keys = [k for k in get_groq_keys(settings) if not k.lower().startswith("sk-or-")]
    if not keys:
        return ""
    msgs = [{"role": "system", "content": system_prompt}]
    for m in history[-8:]:
        c = (m.get("content") or "").strip()
        if c:
            msgs.append({"role": "assistant" if m.get("role") == "assistant" else "user",
                         "content": c})

    body = json.dumps({
        "model": model,
        "messages": msgs,
        "temperature": 0.8,
        "max_completion_tokens": max_tokens,
        "reasoning_effort": "low",
        "reasoning_format": "hidden",
    }, ensure_ascii=False).encode("utf-8")

    for api_key in keys:
        conn = None
        try:
            conn = http.client.HTTPSConnection("api.groq.com", timeout=30)
            conn.request("POST", "/openai/v1/chat/completions", body=body, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "Content-Length": str(len(body)),
            })
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if resp.status >= 400:
                continue
            raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            raw = re.sub(r"</?think(?:ing)?>", "", raw, flags=re.IGNORECASE).strip()
            if raw:
                return raw
        except Exception as e:
            print(f"[FSM] generate key error: {e}", flush=True)
            continue
        finally:
            if conn is not None:
                try: conn.close()
                except Exception: pass
    return ""


# ──────────────────────────────────────────────────────────────────────────
# СЛОЙ 1 — ПЕРЕХОД ПО СТАДИЯМ
# ──────────────────────────────────────────────────────────────────────────

def apply_style(text: str, cfg: dict) -> str:
    """Детерминированная правка ответа ИИ: замены (было→стало) и стоп-слова.
    Редактируется на канвасе в панели «Речь» (cfg['style'])."""
    text = text or ""
    style = (cfg or {}).get("style") or {}
    for pair in (style.get("replace") or []):
        frm = (pair.get("from") or "").strip()
        if frm:
            text = re.sub(re.escape(frm), (pair.get("to") or ""), text, flags=re.IGNORECASE)
    for w in (style.get("banned") or []):
        w = (w or "").strip()
        if w:
            text = re.sub(re.escape(w), "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip(" ,.;—-").strip()


def next_stage(cfg: dict, cur_stage: str, intent: str) -> str:
    stages = cfg.get("stages", {})
    st = stages.get(cur_stage) or {}
    tr = st.get("transitions") or {}
    nxt = tr.get(intent) or tr.get("*") or cur_stage
    if nxt not in stages:
        nxt = cur_stage
    return nxt


def merge_slots(old: dict, new: dict) -> dict:
    out = dict(old or {})
    for k, v in (new or {}).items():
        v = (str(v) if v is not None else "").strip()
        if v and v.lower() not in ("...", "unknown", "none", "null"):
            out[k] = v
    return out


# ──────────────────────────────────────────────────────────────────────────
# СЛОЙ 3 — ГЕНЕРАТОР (живой ответ в рельсах стадии)
# ──────────────────────────────────────────────────────────────────────────

def _style_block(cfg: dict) -> str:
    style = (cfg or {}).get("style") or {}
    out = ""
    rules = (style.get("rules") or "").strip()
    if rules:
        out += f"EXTRA STYLE RULES (follow strictly):\n{rules}\n"
    banned = [w.strip() for w in (style.get("banned") or []) if (w or "").strip()]
    if banned:
        out += "NEVER use these words/phrases: " + ", ".join(f"'{w}'" for w in banned) + "\n"
    for ex in (style.get("examples") or []):
        bd = (ex.get("bad") or "").strip(); gd = (ex.get("good") or "").strip()
        if bd or gd:
            out += f"  BAD: '{bd}'  ->  GOOD: '{gd}'\n"
    return out


def build_stage_prompt(cfg: dict, stage: str, slots: dict, contacts: str) -> str:
    stages = cfg.get("stages", {})
    st = stages.get(stage) or {}
    know = cfg.get("knowledge") or {}
    slots_txt = ", ".join(f"{k}: {v}" for k, v in (slots or {}).items()) or "nothing yet"
    know_txt = "\n".join(f"- {k}: {v}" for k, v in know.items())
    return (
        f"You are {cfg.get('persona', 'a real woman on a dating app')}\n"
        f"GLOBAL GOAL: {cfg.get('goal_global', '')}\n\n"
        f"NOTE: the instructions below (persona, goals, allowed, forbidden, facts) may be written in Russian. Read and fully obey them, but your ACTUAL reply to the man is ALWAYS natural English — never reply in Russian, never translate the instructions, never mix languages.\n\n"
        f"CURRENT STAGE: {stage}\n"
        f"STAGE GOAL: {st.get('goal', '')}\n"
        f"WHAT YOU MAY SAY: {st.get('allowed', '')}\n"
        f"WHAT YOU MUST NOT DO: {st.get('forbidden', '')}\n"
        f"KNOWN ABOUT THEM: {slots_txt}\n\n"
        f"ALLOWED FACTS/ARGUMENTS (use ONLY these, invent nothing):\n{know_txt}\n\n"
        f"HOW TO WRITE — sound like a real person texting, NOT a bot:\n"
        f"- english only, 1-2 short lowercase sentences, like a casual dm\n"
        f"- use contractions and easy words (i'm, u, wanna, haha); never formal, never scripted\n"
        f"- FIRST react to what he actually just said, then nudge things forward\n"
        f"- NEVER say your goal or agenda out loud. banned bot-phrases: 'i'm looking for', 'not a chat', 'let's talk more on telegram', 'i want to meet for a gift', 'gift-giving experience'. a real girl never talks like that\n"
        f"- don't rush or pitch early — flirt, tease, build curiosity; meetup/telegram come ONLY when the stage allows it\n"
        f"- max one question, never admit being a bot, never name a price here, only telegram as a messenger\n"
        f"- no emoji (')))' allowed only on a compliment)\n"
        f"Your telegram contact (never put it together with the suggestion to move — it is sent separately): {contacts or '(not set)'}\n"
        f"GOOD vs BAD — copy the GOOD vibe (alive, human, like a real girl texting):\n"
        f"  BAD: 'let's chat on telegram to sort the details?'  ->  GOOD: 'this app lags so bad lol, add me on telegram? i'm way more there'\n"
        f"  BAD: 'i'm looking for a gift-giving experience, not a chat'  ->  GOOD: 'i just melt when a guy actually surprises me ))'\n"
        f"  BAD: 'want to hear about a surprise gift i have in mind?'  ->  GOOD: 'ngl i've got a fun little idea for us, wanna hear?'\n"
        f"  BAD: 'let's meet for a gift'  ->  GOOD: 'we should actually meet up, texting is boring haha'\n"
        f"When moving to telegram, give a HUMAN reason (app is laggy / you're barely online here) — NEVER 'to sort the details', 'to discuss', 'to clarify'.\n"
        f"THE FRAME (never break it): you're a girl who wants to MEET him in real life. you love being treated and spoiled with a nice gift when you meet — hint at it warmly and playfully. you are NOT selling anything, NOT describing a 'plan', NOT talking about money, price, 'pricey', 'expensive' or 'cost'. if he asks what you want, stay light: 'surprise me ))', 'a guy who spoils me a lil'. the whole idea: meet in person, he brings a gift — framed as romance, never a transaction.\n"
        f"  BAD: 'i've got something cool planned but it's a little pricey'  ->  GOOD: 'i'd really love to meet you for real, i kinda melt for a sweet surprise ))'\n"
        f"  BAD: 'we'll need to meet so we can lock it in'  ->  GOOD: 'let's actually meet up, so much better than texting'\n"
        f"{_style_block(cfg)}"
        f"Write ONLY your next reply, nothing else."
    )


# ──────────────────────────────────────────────────────────────────────────
# ГЛАВНЫЙ ЦИКЛ — как twinby_task_auto_reply_http, но по FSM
# ──────────────────────────────────────────────────────────────────────────

def run_fsm_dialog(token, settings, account_id, supabase, call_groq_fn,
                   max_chats=20, should_cancel_fn=None, log_fn=None):
    set_account_proxy(settings)

    def _log(m):
        print(f"[FSM] {m}", flush=True)
        if log_fn:
            try: log_fn(m)
            except Exception: pass

    owner = settings.get("_owner_email") or ""
    cfg = load_config(supabase, owner, "twinby")
    start_stage = cfg.get("start_stage", "greeting")
    contacts = (settings.get("contacts") or "").strip()

    st = detect_account_status(token)
    if st.get("status") == "blocked":
        return {"replied": 0, "skipped": 0, "errors": 0, "contacts_sent": 0, "greeted": 0, "blocked": True, "logged_out": False}
    if st.get("status") == "logged_out":
        return {"replied": 0, "skipped": 0, "errors": 0, "contacts_sent": 0, "greeted": 0, "blocked": False, "logged_out": True}

    me = get_me(token)
    my_id = str(me.get("id") or me.get("user_id") or "")

    replied = skipped = errors = contacts_sent = greeted = 0

    def _sys_chat(name: str, history: list) -> bool:
        n = (name or "").lower()
        if n in ("twinby", "twinby team", "fledge", "fledge team", "support", "moderation", "admin") or "twinby" in n or "fledge" in n:
            return True
        txt = " ".join((m.get("content") or "") for m in history).lower()
        return any(w in txt for w in ("twinby team", "fledge team", "support", "moderation", "official", "help center"))

    def _send(chat_id, text):
        text = (text or "").strip()
        if not text:
            return False
        try:
            r = send_message(token, chat_id, text)
            return r.get("_status") in (200, 201)
        except Exception as e:
            print(f"[FSM] send error: {e}", flush=True)
            return False

    # ── собираем чаты: новые матчи (пустые) + чаты с входящим ──
    def _iter_chats():
        try:
            mr = get_empty_chats(token, page=1, size=20)
            for m in (mr.get("results") or mr.get("data") or []):
                yield m
        except Exception as e:
            print(f"[FSM] empty chats: {e}", flush=True)
        for pg in (1, 2, 3):
            try:
                r = get_chats(token, page=pg)
            except Exception:
                break
            items = r.get("results") or r.get("data") or []
            if not items:
                break
            for it in items:
                yield it

    seen = set()
    given = 0
    for it in _iter_chats():
        if given >= max_chats:
            break
        if should_cancel_fn and should_cancel_fn():
            break
        chat_obj = it.get("chat") or it
        chat_id = chat_obj.get("id") or it.get("chatId") or it.get("chat_id")
        if not chat_id or str(chat_id) in seen:
            continue
        seen.add(str(chat_id))

        companion = it.get("interlocutor") or it.get("companion") or it.get("user") or {}
        name = companion.get("name") or "Собеседник"

        resp = get_chat_messages(token, chat_id)
        msgs = resp.get("results") or resp.get("data") or []
        ordered = _msgs_chronological(msgs) if msgs else []

        history = []
        for m in ordered:
            t = (m.get("text") or "").strip()
            if not t:
                continue
            owner_id = str(m.get("ownerId") or m.get("owner_id") or "")
            history.append({"role": "user" if owner_id != my_id else "assistant", "content": t})

        if _sys_chat(name, history):
            _log(f"{name}: системный чат — пропускаю")
            continue

        state = state_get(supabase, account_id, chat_id, start_stage)
        cur_stage, slots = state["stage"], state["slots"]

        # ── НОВЫЙ МАТЧ: пустой чат, пишем первыми (стадия greeting) ──
        if not history:
            if cur_stage in TERMINAL_STAGES:
                continue
            sysp = build_stage_prompt(cfg, "greeting", slots, contacts)
            try:
                reply = generate(settings, sysp,
                                 [{"role": "user", "content": "(new match, greet first)"}])
                reply = apply_style(reply, cfg)
            except Exception as e:
                errors += 1
                _log(f"{name}: groq greet error {e}")
                continue
            if reply and _send(chat_id, reply):
                greeted += 1
                state_set(supabase, account_id, chat_id, next_stage(cfg, "greeting", "greeting"), slots)
                _log(f"{name}: приветствие отправлено (greeting→warmup)")
            given += 1
            time.sleep(random.uniform(1, 3))
            continue

        # последнее слово за нами — ждём лида
        if history[-1]["role"] != "user":
            continue
        # закрытый диалог — молчим
        if cur_stage in TERMINAL_STAGES:
            skipped += 1
            continue
        # контакт уже уходил — больше не пишем
        if contacts and any(contacts.lower() in (m.get("content") or "").lower()
                            for m in history if m.get("role") == "assistant"):
            state_set(supabase, account_id, chat_id, "closed", slots)
            skipped += 1
            continue

        given += 1

        # ── СЛОЙ 2: классификация ──
        cls = classify(settings, history, cfg)
        intent = cls["intent"]
        slots = merge_slots(slots, cls.get("slots"))

        # ── СЛОЙ 1: переход ──
        new_stage = next_stage(cfg, cur_stage, intent)
        _log(f"{name}: intent={intent} {cur_stage}→{new_stage} slots={slots}")

        # ── СЛОЙ 3: генерация ответа под стадию ──
        sysp = build_stage_prompt(cfg, new_stage, slots, contacts)
        try:
            reply = generate(settings, sysp, history[-8:])
            reply = apply_style(reply, cfg)
        except Exception as e:
            errors += 1
            _log(f"{name}: groq gen error {e}")
            continue

        if not reply or not any(ch.isalpha() for ch in reply):
            skipped += 1
            state_set(supabase, account_id, chat_id, new_stage, slots)
            continue

        # защита: на этой стадии контакт не выдаём — вырезаем, если модель вставила
        give_contact = new_stage in GIVE_CONTACT_STAGES and bool(contacts)
        if contacts and contacts.lower() in reply.lower() and not give_contact:
            reply = re.sub(re.escape(contacts), "", reply, flags=re.IGNORECASE).strip(" ,—-.")
            if not reply:
                skipped += 1
                state_set(supabase, account_id, chat_id, new_stage, slots)
                continue

        ok = _send(chat_id, reply)
        if ok:
            replied += 1
            # контакт — отдельным сообщением, только на стадии pitch
            if give_contact and contacts.lower() not in reply.lower():
                time.sleep(random.uniform(2, 4))
                if _send(chat_id, contacts):
                    contacts_sent += 1
                    new_stage = "closed"
            elif give_contact:
                contacts_sent += 1
                new_stage = "closed"
            state_set(supabase, account_id, chat_id, new_stage, slots)
            _log(f"{name}: ✓ ответ ({new_stage})")
        else:
            errors += 1
            state_set(supabase, account_id, chat_id, new_stage, slots)

        time.sleep(random.uniform(1, 3))

    clear_account_proxy()
    return {"replied": replied, "skipped": skipped, "errors": errors,
            "contacts_sent": contacts_sent, "greeted": greeted}


# ──────────────────────────────────────────────────────────────────────────
# ПЛАТФОРМО-НЕЗАВИСИМЫЙ МОЗГ — решает что ответить, НИЧЕГО не шлёт
# ──────────────────────────────────────────────────────────────────────────

def fsm_decide_reply(settings, supabase, account_id, owner, platform,
                     chat_id, history, contacts, is_new_match=False, log_fn=None):
    """Один шаг FSM по одному диалогу. Сеть к площадке НЕ трогает.
    Возвращает {'reply', 'give_contact', 'action', 'stage'}.
    action: 'greet' | 'reply' | 'skip'. give_contact=True → шли contacts
    ОТДЕЛЬНЫМ сообщением после reply (стадия pitch)."""
    def _log(m):
        print(f"[FSM] {m}", flush=True)
        if log_fn:
            try: log_fn(m)
            except Exception: pass

    cfg = load_config(supabase, owner, platform)
    start_stage = cfg.get("start_stage", "greeting")
    contacts = (contacts or "").strip()

    state = state_get(supabase, account_id, chat_id, start_stage)
    cur_stage, slots = state["stage"], state["slots"]

    # новый матч / пустой чат — приветствие
    if is_new_match or not history:
        if cur_stage in TERMINAL_STAGES:
            return {"reply": "", "give_contact": False, "action": "skip", "stage": cur_stage}
        sysp = build_stage_prompt(cfg, "greeting", slots, contacts)
        reply = apply_style(generate(settings, sysp,
                    [{"role": "user", "content": "(new match, greet first)"}]), cfg)
        if reply:
            state_set(supabase, account_id, chat_id, next_stage(cfg, "greeting", "greeting"), slots)
        return {"reply": reply, "give_contact": False, "action": "greet", "stage": "warmup"}

    # последнее слово за нами — ждём лида
    if history[-1]["role"] != "user":
        return {"reply": "", "give_contact": False, "action": "skip", "stage": cur_stage}
    # диалог закрыт
    if cur_stage in TERMINAL_STAGES:
        return {"reply": "", "give_contact": False, "action": "skip", "stage": cur_stage}
    # контакт уже уходил — закрываем
    if contacts and any(contacts.lower() in (m.get("content") or "").lower()
                        for m in history if m.get("role") == "assistant"):
        state_set(supabase, account_id, chat_id, "closed", slots)
        return {"reply": "", "give_contact": False, "action": "skip", "stage": "closed"}

    cls = classify(settings, history, cfg)
    intent = cls["intent"]
    slots = merge_slots(slots, cls.get("slots"))
    new_stage = next_stage(cfg, cur_stage, intent)
    _log(f"{chat_id}: intent={intent} {cur_stage}→{new_stage}")

    sysp = build_stage_prompt(cfg, new_stage, slots, contacts)
    reply = apply_style(generate(settings, sysp, history[-8:]), cfg)

    if not reply or not any(ch.isalpha() for ch in reply):
        state_set(supabase, account_id, chat_id, new_stage, slots)
        return {"reply": "", "give_contact": False, "action": "skip", "stage": new_stage}

    give_contact = new_stage in GIVE_CONTACT_STAGES and bool(contacts)
    contact_in_reply = bool(contacts) and contacts.lower() in reply.lower()

    if give_contact:
        state_set(supabase, account_id, chat_id, "closed", slots)
        return {"reply": reply, "give_contact": (not contact_in_reply),
                "action": "reply", "stage": "closed"}

    # не стадия контакта — вырезаем, если модель его всё же вставила
    if contact_in_reply:
        reply = re.sub(re.escape(contacts), "", reply, flags=re.IGNORECASE).strip(" ,—-.")
        if not reply:
            state_set(supabase, account_id, chat_id, new_stage, slots)
            return {"reply": "", "give_contact": False, "action": "skip", "stage": new_stage}

    state_set(supabase, account_id, chat_id, new_stage, slots)
    return {"reply": reply, "give_contact": False, "action": "reply", "stage": new_stage}


# ──────────────────────────────────────────────────────────────────────────
# ЦИКЛ ДЛЯ MAMBA — свой клиент (куки, interlocutor_id), мозг общий
# ──────────────────────────────────────────────────────────────────────────

def run_fsm_dialog_mamba(cookies, settings, account_id, supabase,
                         max_chats=30, should_cancel_fn=None, log_fn=None):
    import mamba_client as mc   # ленивый импорт — на твинби-воркере мамбы нет

    def _log(m):
        print(f"[FSM-MAMBA] {m}", flush=True)
        if log_fn:
            try: log_fn(m)
            except Exception: pass

    owner = settings.get("_owner_email") or ""
    contacts = (settings.get("contacts") or "").strip()

    mc.set_account_proxy(settings)
    try:
        st = mc.detect_account_status(cookies)
        if st.get("status") == "blocked":
            return {"replied": 0, "skipped": 0, "errors": 0,
                    "contacts_sent": 0, "greeted": 0, "blocked": True}

        replied = skipped = errors = contacts_sent = greeted = 0
        chats = mc.task_get_all_chats_with_history(cookies, max_chats=max_chats)
        _log(f"чатов к обработке: {len(chats)}")

        for chat in chats:
            if should_cancel_fn and should_cancel_fn():
                break
            cid = str(chat.get("interlocutor_id") or "")
            if not cid:
                continue
            # служебные чаты Mamba (id < 1000)
            if cid.isdigit() and int(cid) < 1000:
                skipped += 1
                continue

            d = fsm_decide_reply(settings, supabase, account_id, owner, "mamba",
                                 cid, chat.get("history") or [], contacts,
                                 is_new_match=bool(chat.get("is_new_match")),
                                 log_fn=log_fn)
            reply = (d.get("reply") or "").strip()
            if not reply:
                skipped += 1
                continue

            r = mc.send_message(cookies, cid, reply)   # mamba сам делит по \n
            if not (r.get("_status") == 200 and r.get("errorCode", 0) == 0):
                errors += 1
                continue
            greeted += 1 if d.get("action") == "greet" else 0
            replied += 1 if d.get("action") == "reply" else 0

            if d.get("give_contact") and contacts:
                time.sleep(random.uniform(2, 4))
                r2 = mc.send_message(cookies, cid, contacts)
                if r2.get("_status") == 200 and r2.get("errorCode", 0) == 0:
                    contacts_sent += 1

            time.sleep(random.uniform(1, 3))
    finally:
        mc.clear_account_proxy()

    return {"replied": replied, "skipped": skipped, "errors": errors,
            "contacts_sent": contacts_sent, "greeted": greeted}
