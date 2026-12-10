#!/usr/bin/env python3
"""Telegram bot for the AutomateML team (aiogram 3).

Direct commands manage the run; plain text talks to the secretary agent.
Agent conversations are never pushed to Telegram: progress is metadata only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import time
from html import escape as html_escape
from pathlib import Path
from urllib.request import urlopen

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import model_admin
import run_control
import settings
import team
import team_db

PROJECT = Path(__file__).resolve().parent
RUN_DIR = PROJECT / "run"
STATE_FILE = RUN_DIR / "bot_state.json"
SECRETARY_FILE = RUN_DIR / "secretary.json"
CONFIG_FILE = RUN_DIR / "telegram.json"
LOG_FILE = RUN_DIR / "bot.log"

MAX_LEN = 4000
HTML_SPLIT = 3000  # headroom for HTML tags on top of the Telegram 4096 limit
ROLE_RU = {
    "controller": "контролёр",
    "researcher": "исследователь",
    "developer": "разработчик",
    "tester": "тестировщик",
}
KIND_RU = {
    "approve_controller_plan": "согласование плана контролёра",
    "accept_final": "приёмка финального результата",
    "agent": "вопрос агента",
}
ROLE_PROFILES = model_admin.ROLE_PROFILES
SECRETARY_PROFILE = model_admin.SECRETARY_PROFILE
ALL_MODEL_TARGETS = model_admin.ALL_MODEL_TARGETS
SHORT_ROLES = model_admin.SHORT_ROLES
PENDING_FILE = model_admin.PENDING_FILE
APPLY = {"dirty": False, "task": None, "restarting": False}
expand_targets = model_admin.expand_targets
write_model_config = model_admin.write_config
live_model_check = model_admin.live_check
mark_pending = model_admin.mark_pending
clear_pending = model_admin.clear_pending

router = Router()
secretary_lock = asyncio.Lock()
question_messages: dict[int, int] = {}
await_reply: dict[int, int] = {}


# --------------------------------------------------------------------- config/state

def load_config() -> tuple[str | None, int | None]:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_ALLOWED_CHAT_ID") or "").strip()
    if (not token or not chat) and CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        token = token or str(data.get("token") or "").strip()
        chat = chat or str(data.get("chat_id") or "").strip()
    try:
        chat_id = int(chat) if chat else None
    except ValueError:
        chat_id = None
    return token or None, chat_id


def load_state() -> dict:
    state = {
        "initialized": False,
        "run_tag": "",
        "last_event_id": 0,
        "sent_questions": [],
        "run_status": "",
    }
    try:
        data = json.loads(STATE_FILE.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return state
    if isinstance(data, dict):
        state.update(data)
    return state


def save_state(state: dict) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")


def parse_model_id(value: str) -> dict | None:
    return team.parse_model_id(value)


def secretary_model() -> dict | None:
    """Secretary model for a per-message override (server config cache independent)."""
    return team.agent_profile_model(SECRETARY_PROFILE)


def split_text(text: str, limit: int = MAX_LEN) -> list[str]:
    text = (text or "").strip() or "(пусто)"
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks


def md_to_html(text: str) -> str:
    """Convert common Markdown to the HTML subset Telegram renders.

    Underscores are intentionally left alone so identifiers such as
    ``report_for_human.md`` are not mangled into italics. Code spans and fenced
    blocks are protected from the other rules via placeholders.
    """
    if not text:
        return ""
    t = html_escape(text, quote=False)
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    t = re.sub(
        r"```[^\n`]*\n(.*?)```",
        lambda m: keep("<pre>" + m.group(1).rstrip("\n") + "</pre>"),
        t,
        flags=re.S,
    )
    t = re.sub(r"`([^`\n]+)`", lambda m: keep("<code>" + m.group(1) + "</code>"), t)
    t = re.sub(
        r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)",
        lambda m: keep(
            '<a href="' + m.group(2).replace('"', "&quot;") + '">' + m.group(1) + "</a>"
        ),
        t,
    )
    t = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", t)
    # protect glob-style "**" (e.g. **/workspace/**, **/*.py) from bold conversion
    t = re.sub(r"(?:(?<=/)\*\*|\*\*(?=/))", lambda m: keep("**"), t)
    # bold (**...**)
    t = re.sub(r"\*\*([^*\n]+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?m)^(\s*)[-*+]\s+", r"\1• ", t)
    t = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", t)
    t = re.sub(r"~~([^~\n]+)~~", r"<s>\1</s>", t)
    t = re.sub(r"(?m)^&gt;\s?(.*)$", r"<blockquote>\1</blockquote>", t)

    for index, fragment in enumerate(stash):
        t = t.replace(f"\x00{index}\x00", fragment)
    # never leak placeholder bytes if a fragment was not restored
    t = re.sub(r"\x00\d+\x00", "", t).replace("\x00", "")
    return t


async def _deliver(send, text: str, **kwargs):
    """Send text with Telegram HTML, splitting and falling back to plain text.

    Returns the sent message of the last chunk (useful for reply tracking).
    """
    sent = None
    for chunk in split_text(text, HTML_SPLIT):
        try:
            sent = await send(md_to_html(chunk), parse_mode="HTML", **kwargs)
        except TelegramBadRequest as exc:
            logging.warning("Telegram rejected HTML (%s); sending plain text", exc)
            sent = await send(chunk, **kwargs)
    return sent


async def answer_md(message: Message, text: str, **kwargs):
    """Answer the incoming message with Markdown formatting (plain-text fallback)."""

    async def send(payload: str, **extra):
        return await message.answer(payload, **extra)

    return await _deliver(send, text, **kwargs)


async def send_md(bot: Bot, chat_id: int, text: str, **kwargs):
    """Send a chat message with Markdown formatting (plain-text fallback)."""

    async def send(payload: str, **extra):
        return await bot.send_message(chat_id, payload, **extra)

    return await _deliver(send, text, **kwargs)


# --------------------------------------------------------------------- db helpers

def db_snapshot(last_event_id: int) -> dict:
    if not team_db.db_path().exists():
        return {"no_db": True, "active": run_control.is_active()}
    conn = team_db.connect(team_db.db_path())
    try:
        tag = team_db.get_meta(conn, "run_tag", "") or ""
        status = team_db.get_meta(conn, "run_status", "?") or "?"
        task = team_db.get_meta(conn, "task", "") or ""
        events = conn.execute(
            "SELECT * FROM events WHERE id>? ORDER BY id LIMIT 200", (last_event_id,)
        ).fetchall()
        questions = team_db.open_questions(conn, "human")
        return {
            "no_db": False,
            "run_tag": tag,
            "run_status": status,
            "task": task,
            "events": events,
            "questions": questions,
            "max_event": conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM events"
            ).fetchone()["m"],
            "active": run_control.is_active(),
        }
    finally:
        conn.close()


def status_text() -> str:
    if not team_db.db_path().exists():
        return (
            "Прогона ещё нет.\n"
            "Запустить: /newtask <цель>\n"
            "Или спросите секретаря обычным текстом."
        )
    try:
        conn = team_db.connect(team_db.db_path())
    except sqlite3.Error:
        return "База состояния сейчас обновляется. Повторите через секунду."
    try:
        status = team_db.get_meta(conn, "run_status", "?") or "?"
        tag = team_db.get_meta(conn, "run_tag", "") or "-"
        task = team_db.get_meta(conn, "task", "") or "-"
        phases = conn.execute("SELECT role, phase, submitted FROM sessions").fetchall()
        tasks = team_db.list_tasks(conn)
        questions = team_db.open_questions(conn, "human")
    except sqlite3.Error:
        return "База состояния сейчас обновляется. Повторите через секунду."
    finally:
        conn.close()
    lines = [
        f"run_status: {status}  (run_tag {tag})",
        f"оркестратор: {'активен' if run_control.is_active() else 'не активен'}",
        f"задача: {task[:300]}",
        "",
        "Роли:",
    ]
    for row in phases:
        lines.append(
            f"- {ROLE_RU.get(row['role'], row['role'])}: {row['phase'] or '-'}"
            f"{', сдано' if row['submitted'] else ''}"
        )
    if tasks:
        lines.append("Задачи:")
        for t in tasks:
            lines.append(f"- {t['id']} ({t['worker']}): {t['status']}")
    lines.append(f"Открытых вопросов: {len(questions)}")
    return "\n".join(lines)


def tasks_text() -> str:
    if not team_db.db_path().exists():
        return "Задач нет."
    try:
        conn = team_db.connect(team_db.db_path())
        try:
            rows = team_db.list_tasks(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return "База состояния сейчас обновляется. Повторите через секунду."
    if not rows:
        return "Задач нет."
    return "\n".join(
        f"- {r['id']} ({r['worker']}): {r['status']}\n  {r['goal'][:300]}" for r in rows
    )


def events_text(limit: int) -> str:
    if not team_db.db_path().exists():
        return "Событий нет."
    try:
        conn = team_db.connect(team_db.db_path())
        try:
            rows = team_db.recent_events(conn, limit)
        finally:
            conn.close()
    except sqlite3.Error:
        return "База состояния сейчас обновляется. Повторите через секунду."
    if not rows:
        return "Событий нет."
    return "\n".join(team_db.format_event_meta(r) for r in rows)


def open_human_questions():
    """None means the DB is not readable right now."""
    if not team_db.db_path().exists():
        return []
    try:
        conn = team_db.connect(team_db.db_path())
        try:
            return team_db.open_questions(conn, "human")
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def answer_human(qid, text: str) -> tuple[bool, str]:
    if not team_db.db_path().exists():
        return False, "Нет активного прогона."
    try:
        conn = team_db.connect(team_db.db_path())
    except sqlite3.Error:
        return False, "База состояния сейчас обновляется. Повторите через секунду."
    try:
        try:
            answered = team_db.answer_human(conn, qid, text)
        except ValueError as exc:
            return False, str(exc)
        return True, f"Ответ на q{answered} принят."
    except sqlite3.Error:
        return False, "База состояния сейчас обновляется. Повторите через секунду."
    finally:
        conn.close()


def event_line(event) -> str | None:
    try:
        payload = json.loads(event["payload"])
    except (KeyError, json.JSONDecodeError):
        return None
    role = ROLE_RU.get(event["role"], event["role"])
    action = event["action"]
    if action == "assign":
        return f"🔧 Задача {payload.get('task_id')} → {ROLE_RU.get(payload.get('worker'), payload.get('worker'))}"
    if action == "submit":
        what = "план" if payload.get("phase") == "plan" else "отчёт"
        task = f" ({payload['task_id']})" if payload.get("task_id") else ""
        return f"📤 {role}: {what}{task} сдан на сверку"
    if action == "review":
        verdict = "✅ принято" if payload.get("verdict") == "approve" else "✏️ на доработку"
        task = f" ({payload['task_id']})" if payload.get("task_id") else ""
        return f"🧐 {role}: {verdict} — {payload.get('phase')}{task}"
    if action == "ask":
        return f"❓ Вопрос q{payload.get('question_id')} отправлен {payload.get('to_role')}"
    if action == "answer":
        return f"💬 Получен ответ на q{payload.get('question_id')}"
    if action == "inject":
        return "📨 Указание оператора передано контролёру"
    return None


# ------------------------------------------------------------------ secretary bridge

def get_client(ensure: bool = True):
    server = team.load_server()
    if server:
        client = team.OpenCode(server["url"], server.get("password"), timeout=1800)
        if client.health():
            return client
    if not ensure:
        raise RuntimeError("opencode server недоступен")
    server = team.ensure_server(4096)
    return team.OpenCode(server["url"], server.get("password"), timeout=1800)


def _save_secretary(client, session_id: str) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    attach = (
        f"opencode attach {client.base_url} -s {session_id} "
        f"-p {client.password} --dir {PROJECT}"
    )
    SECRETARY_FILE.write_text(
        json.dumps(
            {"session_id": session_id, "created": time.time(), "attach": attach},
            ensure_ascii=False,
            indent=2,
        ),
        "utf-8",
    )


def ensure_secretary_session(client) -> str:
    session_id = None
    try:
        session_id = json.loads(SECRETARY_FILE.read_text("utf-8")).get("session_id")
    except (OSError, json.JSONDecodeError):
        session_id = None
    if session_id:
        try:
            client.messages(session_id)
            _save_secretary(client, session_id)
            return session_id
        except team.OpenCodeError:
            session_id = None
    session_id = client.create_session("team/secretary")
    _save_secretary(client, session_id)
    return session_id


def prepare_secretary() -> str:
    client = get_client(ensure=True)
    session_id = ensure_secretary_session(client)
    logging.info("secretary session: %s", session_id)
    print(
        f"Секретарь: opencode attach {client.base_url} -s {session_id} "
        f"-p {client.password} --dir {PROJECT}"
    )
    return session_id


async def ask_secretary(message: Message, text: str) -> None:
    if APPLY["restarting"]:
        await answer_md(message, "Сейчас применяю модели (перезапуск сервера). Повторите через несколько секунд.")
        return
    async with secretary_lock:
        await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        try:
            client = await asyncio.to_thread(get_client)
            session_id = await asyncio.to_thread(ensure_secretary_session, client)
            await asyncio.to_thread(maybe_compact_secretary, client, session_id)
            result = await asyncio.to_thread(
                client.prompt,
                session_id,
                "secretary",
                text,
                2,
                300,
                model=secretary_model(),
            )
            reply = team.extract_text(result) or "(секретарь не дал текстового ответа)"
        except Exception as exc:  # noqa: BLE001 - report to the operator
            logging.exception("secretary failed")
            reply = f"Ошибка секретаря: {exc}"
    await answer_md(message, reply)


# --------------------------------------------------------------- context compaction

def maybe_compact_secretary(client, session_id: str) -> None:
    """Compact the secretary session before a new message when it grew too large."""
    threshold = settings.compact_threshold(SECRETARY_PROFILE)
    if not threshold:
        return
    try:
        usage = client.context_usage(session_id)
        if usage["tokens"] < threshold:
            return
        logging.info(
            "secretary context %s >= %s: compacting", usage["tokens"], threshold
        )
        client.summarize(session_id, usage.get("model") or secretary_model())
    except Exception as exc:  # noqa: BLE001 - never block the answer
        logging.warning("secretary compaction failed: %s", exc)


def compact_text() -> str:
    thresholds = settings.compact_thresholds()
    try:
        client = get_client(ensure=False)
    except Exception:  # noqa: BLE001
        client = None
    ids = _session_ids()
    lines = ["Авто-компактирование контекста (порог по tokens.total; 0 = выкл):"]
    for role in settings.COMPACT_ROLES:
        used = "—"
        session_id = ids.get(role)
        if client is not None and session_id:
            try:
                used = settings.format_tokens(client.context_usage(session_id)["tokens"])
            except Exception:  # noqa: BLE001
                used = "?"
        lines.append(
            f"  {role:<10} порог {settings.format_tokens(thresholds.get(role, 0)):<6} "
            f"сейчас {used}"
        )
    if client is None:
        lines.append("(сервер не отвечает — живые значения недоступны)")
    lines.append("")
    lines.append(
        "Изменить: /compactset <role|all> <N>; 0 — выключить. "
        "Сжать сейчас: /compactnow <role>"
    )
    return "\n".join(lines)


def compact_now(role: str) -> str:
    role = (role or "").strip().lower()
    if role not in settings.COMPACT_ROLES:
        return "Роль: controller|researcher|developer|tester|secretary"
    session_id = _session_ids().get(role)
    if not session_id:
        return f"Нет сессии для роли {role}."
    client = get_client(ensure=False)
    usage = client.context_usage(session_id)
    if not usage["tokens"]:
        return f"У роли {role} ещё нет контекста — сжимать нечего."
    model = usage.get("model") or team.agent_profile_model(f"{role}-plan") or secretary_model()
    client.summarize(session_id, model)
    return f"Контекст {role} сжат (было {settings.format_tokens(usage['tokens'])})."


# ------------------------------------------------------------------ model management

def _session_ids() -> dict[str, str]:
    ids: dict[str, str] = {}
    if team_db.db_path().exists():
        try:
            conn = team_db.connect(team_db.db_path())
            try:
                ids = {
                    row["role"]: row["session_id"]
                    for row in conn.execute("SELECT role, session_id FROM sessions")
                }
            finally:
                conn.close()
        except sqlite3.Error:
            ids = {}
    try:
        ids[SECRETARY_PROFILE] = json.loads(SECRETARY_FILE.read_text("utf-8"))["session_id"]
    except (OSError, json.JSONDecodeError, KeyError):
        pass
    return ids


def last_used_models() -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        client = get_client(ensure=False)
    except Exception:  # noqa: BLE001
        return result
    for role, session_id in _session_ids().items():
        try:
            messages = client.messages(session_id)
        except Exception:  # noqa: BLE001
            continue
        for message in reversed(messages):
            info = message.get("info", {})
            if info.get("role") == "assistant" and info.get("modelID"):
                result[role] = f"{info.get('providerID')}/{info.get('modelID')}"
                break
    return result


def models_text() -> str:
    configured = team.agent_config_models()
    lines = ["Модели агентов (opencode.json):"]
    for profile in ALL_MODEL_TARGETS:
        lines.append(f"  {profile:<18} {configured.get(profile) or '(не задана)'}")
    used = last_used_models()
    if used:
        lines.append("")
        lines.append("Последние фактические модели сессий:")
        for role, model in used.items():
            lines.append(f"  {role}: {model}")
    server = team.load_server()
    if server:
        lines.append("")
        lines.append(
            f"Сервер загружен {time.strftime('%H:%M:%S', time.localtime(server.get('started', 0)))}; "
            f"конфиг изменён {time.strftime('%H:%M:%S', time.localtime(team.config_mtime()))}"
        )
        if team.config_mtime() > float(server.get("started") or 0):
            lines.append(
                "Конфиг новее сервера: на TUI-сессиях действует кэш; /setmodel применит изменения."
            )
    return "\n".join(lines)


def fallback_text() -> str:
    return model_admin.fallback_text()


def _sessions_quiescent() -> bool:
    if not team_db.db_path().exists():
        return True
    try:
        client = get_client(ensure=False)
    except Exception:  # noqa: BLE001
        return False
    for session_id in _session_ids().values():
        try:
            messages = client.messages(session_id)
        except Exception:  # noqa: BLE001
            return False
        if not messages:
            continue
        info = messages[-1].get("info", {})
        if info.get("role") != "assistant":
            return False
        if not (info.get("time") or {}).get("completed"):
            return False
    return True


def _no_unconsumed_events() -> bool:
    if not team_db.db_path().exists():
        return True
    try:
        conn = team_db.connect(team_db.db_path())
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM events WHERE consumed=0").fetchone()
            return int(row["n"]) == 0
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _open_human_question() -> bool:
    if not team_db.db_path().exists():
        return False
    try:
        conn = team_db.connect(team_db.db_path())
        try:
            return bool(team_db.open_questions(conn, "human"))
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def safe_window_ready() -> bool:
    """True when no agent turn is in flight and no event is waiting to be routed.

    /instance/dispose silently cuts an in-flight turn, so we never reload during one.
    A waiting human question is a reliable idle point; otherwise require a sustained idle.
    """
    if not run_control.is_active():
        return True
    if not _sessions_quiescent() or not _no_unconsumed_events():
        return False
    if _open_human_question():
        return True
    time.sleep(1.5)
    if not run_control.is_active():
        return True
    return _sessions_quiescent() and _no_unconsumed_events()


async def schedule_apply(bot: Bot, chat_id: int) -> None:
    APPLY["dirty"] = True
    task = APPLY.get("task")
    if task is None or task.done():
        APPLY["task"] = asyncio.create_task(apply_worker(bot, chat_id))


def apply_action(active: bool, tools_stale: bool) -> str:
    """Decide how to apply a pending model change.

    - "reload": no active run -> safe to reload/restart the server now.
    - "per_turn": run active, only models changed -> the orchestrator resolves models
      per turn from opencode.json (per-message override); no server action needed.
    - "defer": run active and tools/prompts changed -> a process restart is required
      but would cut an in-flight turn and crash the orchestrator; wait for the run.
    """
    if not active:
        return "reload"
    return "defer" if tools_stale else "per_turn"


async def apply_worker(bot: Bot, chat_id: int) -> None:
    notified = False
    while APPLY["dirty"]:
        APPLY["dirty"] = False
        active = await asyncio.to_thread(run_control.is_active)
        server = await asyncio.to_thread(team.load_server)
        tools_stale = bool(server) and (
            await asyncio.to_thread(team.tools_mtime) > float(server.get("started") or 0)
        )
        action = apply_action(active, tools_stale)
        if action == "defer":
            # Never restart/reload the server while a turn may be in flight: it cuts
            # the turn and crashes the orchestrator. Wait until the run finishes.
            APPLY["dirty"] = True
            if not notified:
                await send_md(bot,
                    chat_id,
                    "⏳ Правка затрагивает инструменты — сервер нельзя трогать на ходу. "
                    "Применю после завершения прогона.",
                )
                notified = True
            await asyncio.sleep(3)
            continue
        if action == "per_turn":
            clear_pending()
            await send_md(bot,
                chat_id,
                "✅ Модели из конфига применятся со следующего хода агентов (без перезапуска).",
            )
            notified = False
            continue
        APPLY["restarting"] = True
        try:
            if tools_stale:
                ok, message = await asyncio.to_thread(team.restart_server_keep_auth)
            else:
                ok, message = await asyncio.to_thread(team.reload_config)
                if not ok:
                    ok2, message2 = await asyncio.to_thread(team.restart_server_keep_auth)
                    if ok2:
                        ok, message = True, message2
                    else:
                        message = f"{message}; перезапуск тоже не удался: {message2}"
        except Exception as exc:  # noqa: BLE001
            ok, message = False, str(exc)
        finally:
            APPLY["restarting"] = False
        if ok:
            clear_pending()
        await send_md(bot, chat_id, ("✅ " if ok else "⚠️ ") + message)
        notified = False
    APPLY["task"] = None


# ------------------------------------------------------------------- questions UI

def question_keyboard(question) -> InlineKeyboardMarkup | None:
    qid = question["id"]
    if question["kind"] in ("approve_controller_plan", "accept_final"):
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Принять", callback_data=f"q:{qid}:approve"),
                    InlineKeyboardButton(text="✏️ Доработать", callback_data=f"q:{qid}:revise"),
                ]
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Ответить", callback_data=f"q:{qid}:answer")]
        ]
    )


async def send_question(bot: Bot, chat_id: int, question) -> None:
    header = KIND_RU.get(question["kind"], question["kind"])
    text = f"Вопрос q{question['id']} · {header}\n\n{question['text']}"
    chunks = split_text(text, HTML_SPLIT)
    keyboard = question_keyboard(question)
    for index, chunk in enumerate(chunks):
        markup = keyboard if index == len(chunks) - 1 else None
        try:
            sent = await bot.send_message(
                chat_id, md_to_html(chunk), parse_mode="HTML", reply_markup=markup
            )
        except TelegramBadRequest as exc:
            logging.warning("Telegram rejected question HTML (%s); sending plain text", exc)
            sent = await bot.send_message(chat_id, chunk, reply_markup=markup)
        question_messages[sent.message_id] = int(question["id"])


# --------------------------------------------------------------------- middleware

class Allowlist(BaseMiddleware):
    def __init__(self, chat_id: int):
        self.chat_id = chat_id

    async def __call__(self, handler, event, data):
        chat = None
        if isinstance(event, Message):
            chat = event.chat.id
        elif isinstance(event, CallbackQuery) and event.message:
            chat = event.message.chat.id
        if chat != self.chat_id:
            logging.warning("ignored update from chat %s", chat)
            return None
        return await handler(event, data)


# ------------------------------------------------------------------------ handlers

@router.message(CommandStart())
async def h_start(message: Message) -> None:
    await answer_md(message,
        "Команда AutomateML на связи.\n\n"
        "Управление:\n"
        "/newtask <цель> — запустить прогон\n"
        "/resume [тег] — продолжить сохранённый прогон\n"
        "/status — состояние\n"
        "/tasks — задачи\n"
        "/events [n] — последние события (метаданные)\n"
        "/questions — открытые вопросы\n"
        "/answer qN <текст> — ответить\n"
        "/cancel — отменить прогон\n"
        "/models — модели агентов\n"
        "/setmodel <target> <provider/model> — сменить модель\n"
        "/compact — пороги авто-сжатия контекста и текущее заполнение\n"
        "/compactset <role|all> <N> — задать порог (0 — выключить)\n"
        "/compactnow <role> — сжать контекст роли сейчас\n\n"
        "Любой обычный текст — вопрос секретарю. Он видит состояние и историю, "
        "может отвечать на вопросы, запускать/отменять прогоны и передавать указания контролёру."
    )


@router.message(Command("help"))
async def h_help(message: Message) -> None:
    await h_start(message)


@router.message(Command("newtask"))
async def h_newtask(message: Message, command: CommandObject) -> None:
    if APPLY["restarting"]:
        await answer_md(message, "Сейчас применяю модели (перезапуск сервера). Повторите через несколько секунд.")
        return
    task = (command.args or "").strip()
    if not task:
        await answer_md(message, "Использование: /newtask <цель задачи>")
        return
    try:
        result = await asyncio.to_thread(run_control.start_run, task)
    except run_control.RunBusy:
        await answer_md(message,
            "Прогон уже выполняется. Новый не запущен: дождитесь завершения или /cancel."
        )
        return
    except run_control.RunError as exc:
        await answer_md(message, f"Не удалось запустить: {exc}")
        return
    await answer_md(message,
        f"🚀 Запущен новый прогон (pid {result.get('pid')}).\n"
        "Следите за прогрессом здесь; вопросы будут приходить с кнопками."
    )


@router.message(Command("resume"))
async def h_resume(message: Message, command: CommandObject) -> None:
    if APPLY["restarting"]:
        await answer_md(message, "Сейчас применяю модели (перезапуск сервера). Повторите через несколько секунд.")
        return
    if run_control.is_active():
        await answer_md(message, "Прогон уже выполняется — продолжать нечего.")
        return
    tag = (command.args or "").strip() or None
    try:
        result = await asyncio.to_thread(run_control.resume_run, tag)
    except run_control.RunBusy:
        await answer_md(message, "Прогон уже выполняется.")
        return
    except run_control.RunError as exc:
        await answer_md(message, f"Не удалось продолжить: {exc}")
        return
    await answer_md(message,
        f"▶️ Продолжаю сохранённый прогон {result.get('run_tag')} "
        f"(pid {result.get('pid')})."
    )


@router.message(Command("status"))
async def h_status(message: Message) -> None:
    text = await asyncio.to_thread(status_text)
    await answer_md(message, text)


@router.message(Command("tasks"))
async def h_tasks(message: Message) -> None:
    text = await asyncio.to_thread(tasks_text)
    await answer_md(message, text)


@router.message(Command("events"))
async def h_events(message: Message, command: CommandObject) -> None:
    try:
        limit = int((command.args or "").strip() or 15)
    except ValueError:
        limit = 15
    limit = max(1, min(limit, 50))
    text = await asyncio.to_thread(events_text, limit)
    await answer_md(message, text)


@router.message(Command("questions"))
async def h_questions(message: Message) -> None:
    rows = await asyncio.to_thread(open_human_questions)
    if rows is None:
        await answer_md(message, "База состояния сейчас обновляется. Повторите через секунду.")
        return
    if not rows:
        await answer_md(message, "Открытых вопросов нет" if team_db.db_path().exists() else "Активного прогона нет.")
        return
    for question in rows:
        await send_question(message.bot, message.chat.id, question)


@router.message(Command("answer"))
async def h_answer(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    parts = raw.split(maxsplit=1)
    if len(parts) != 2:
        await answer_md(message, "Использование: /answer qN <текст>")
        return
    qid, text = parts
    ok, text_out = await asyncio.to_thread(answer_human, qid, text)
    await answer_md(message, ("✅ " if ok else "") + text_out)


@router.message(Command("cancel"))
async def h_cancel(message: Message) -> None:
    if not await asyncio.to_thread(run_control.is_active):
        await answer_md(message, "Активного прогона нет.")
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Да, отменить", callback_data="cancel:yes"),
                InlineKeyboardButton(text="Нет", callback_data="cancel:no"),
            ]
        ]
    )
    await answer_md(message, "Отменить текущий прогон?", reply_markup=keyboard)


@router.message(Command("ask"))
async def h_ask(message: Message, command: CommandObject) -> None:
    text = (command.args or "").strip()
    if not text:
        await answer_md(message, "Использование: /ask <вопрос секретарю>")
        return
    await ask_secretary(message, text)


@router.message(Command("models"))
async def h_models(message: Message) -> None:
    text = await asyncio.to_thread(models_text)
    await answer_md(message, text)


@router.message(Command("setmodel"))
async def h_setmodel(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if len(parts) != 2:
        await answer_md(message,
            "Использование: /setmodel <target> <provider/model>\n"
            "target: controller-plan … tester-build, secretary, controller|researcher|developer|tester, all\n"
            "Текущие модели: /models"
        )
        return
    target, model = parts
    profiles = expand_targets(target)
    if not profiles:
        await answer_md(message, f"Неизвестная цель «{target}». Список: /models")
        return
    if not team.parse_model_id(model):
        await answer_md(message, "Модель должна быть в формате provider/model, например anymodel/glm-5.3-flash")
        return
    await answer_md(message, "Проверяю модель живым запросом…")
    ok, detail = await asyncio.to_thread(live_model_check, model)
    if not ok:
        await answer_md(message, f"❌ Модель не принята: {detail}\nКонфиг не изменён.")
        return
    try:
        await asyncio.to_thread(write_model_config, profiles, model)
    except Exception as exc:  # noqa: BLE001
        await answer_md(message, f"❌ Не удалось записать конфиг: {exc}")
        return
    role_profiles = [profile for profile in profiles if profile != SECRETARY_PROFILE]
    lines = [
        f"✅ Модель {model} принята ({detail}).",
        "Обновлены профили: " + ", ".join(profiles) + ".",
    ]
    if SECRETARY_PROFILE in profiles:
        lines.append("Секретарь перейдёт на неё со следующего сообщения.")
    active = await asyncio.to_thread(run_control.is_active)
    if role_profiles:
        if active:
            lines.append("Роли применятся со следующего хода; конфиг перезагружу в безопасном окне.")
        else:
            lines.append("Активного прогона нет — перезагружаю конфиг, чтобы применить везде.")
    await answer_md(message, "\n".join(lines))
    if role_profiles or not active:
        await asyncio.to_thread(mark_pending, profiles, model)
        await schedule_apply(message.bot, message.chat.id)


@router.message(Command("compact"))
async def h_compact(message: Message) -> None:
    text = await asyncio.to_thread(compact_text)
    await answer_md(message, text)


@router.message(Command("compactset"))
async def h_compactset(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if len(parts) != 2:
        await answer_md(message,
            "Использование: /compactset <role|all> <N>\n"
            "role: controller|researcher|developer|tester|secretary; "
            "N — токены (0 — выключить). Текущие пороги: /compact"
        )
        return
    target, value = parts
    try:
        roles = await asyncio.to_thread(settings.set_compact, target, value)
    except ValueError as exc:
        await answer_md(message, f"❌ {exc}")
        return
    thresholds = await asyncio.to_thread(settings.compact_thresholds)
    await answer_md(message,
        "✅ Порог обновлён: "
        + ", ".join(
            f"{role}={settings.format_tokens(thresholds.get(role, 0))}" for role in roles
        )
        + ".\nПрименится к следующему ходу."
    )


@router.message(Command("compactnow"))
async def h_compactnow(message: Message, command: CommandObject) -> None:
    role = (command.args or "").strip()
    if not role:
        await answer_md(message, "Использование: /compactnow <role>")
        return
    await answer_md(message, "Сжимаю контекст…")
    try:
        text = await asyncio.to_thread(compact_now, role)
    except Exception as exc:  # noqa: BLE001 - report to the operator
        logging.exception("compaction failed")
        await answer_md(message, f"❌ Не удалось сжать: {exc}")
        return
    await answer_md(message, text)


@router.message(Command("fallback"))
async def h_fallback(message: Message) -> None:
    await answer_md(message, fallback_text())


@router.message(Command("fallbackset"))
async def h_fallbackset(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if not parts:
        await answer_md(message,
            "Использование: /fallbackset <global|роль|профиль|all> <provider/model> [секунды]\n"
            "Примеры: /fallbackset global anymodel/glm-5.3 600\n"
            "         /fallbackset developer-build anymodel/glm-5.3\n"
            "Секунды — простой без активности до перехода (30…7200, по умолчанию 600)."
        )
        return
    target = "global"
    if len(parts) >= 2 and model_admin.expand_fallback_targets(parts[0]):
        target, model = parts[0], parts[1]
        after = parts[2] if len(parts) > 2 else None
    else:
        if model_admin.expand_fallback_targets(parts[0]):
            await answer_md(message,
                "Укажите модель: /fallbackset <global|роль|профиль|all> <provider/model> [секунды]"
            )
            return
        model = parts[0]
        after = parts[1] if len(parts) > 1 else None
    profiles = model_admin.expand_fallback_targets(target)
    if not profiles:
        await answer_md(message, f"❌ Неизвестная цель «{target}». Список: /fallback")
        return
    if not team.parse_model_id(model):
        await answer_md(message, "Модель должна быть в формате provider/model.")
        return
    await answer_md(message, "Проверяю модель живым запросом…")
    ok, detail = await asyncio.to_thread(live_model_check, model)
    if not ok:
        await answer_md(message, f"❌ Модель не принята: {detail}\nНастройка не изменена.")
        return
    kwargs = {} if profiles == ["global"] else {"profiles": profiles}
    try:
        state = await asyncio.to_thread(settings.set_fallback, model, after, **kwargs)
    except ValueError as exc:
        await answer_md(message, f"❌ {exc}")
        return
    if profiles == ["global"]:
        where = "общая"
    elif profiles == list(model_admin.ROLE_PROFILES):
        where = "все профили"
    else:
        where = ", ".join(profiles)
    await answer_md(message,
        f"✅ Запасная модель {model} принята ({detail}) для: {where}.\n"
        f"Переключение: при ошибке или простое {state['after']} с.\n"
        "После успешного хода следующий запрос снова идёт на основную модель."
    )


@router.message(Command("fallbackoff"))
async def h_fallbackoff(message: Message, command: CommandObject) -> None:
    target = (command.args or "").strip() or "all"
    profiles = model_admin.expand_fallback_targets(target)
    if not profiles:
        await answer_md(message, f"❌ Неизвестная цель «{target}». Список: /fallback")
        return
    try:
        if profiles == ["global"]:
            await asyncio.to_thread(settings.set_fallback, None)
        else:
            if profiles == list(model_admin.ROLE_PROFILES):
                await asyncio.to_thread(settings.set_fallback, None)
            await asyncio.to_thread(settings.set_fallback, None, profiles=profiles)
    except ValueError as exc:
        await answer_md(message, f"❌ {exc}")
        return
    if profiles == ["global"]:
        text = "Общая запасная модель снята. Профили без своих запасных используют основную."
    elif profiles == list(model_admin.ROLE_PROFILES):
        text = "Запасные модели сняты для всех профилей. Используется основная."
    else:
        text = (
            "Свои запасные модели сняты: "
            + ", ".join(profiles)
            + ". Эти профили используют общую (если задана), иначе основную."
        )
    await answer_md(message, text)


@router.callback_query(F.data.startswith("q:"))
async def cb_question(callback: CallbackQuery) -> None:
    if APPLY["restarting"]:
        await callback.answer("Идёт перезапуск сервера, повторите через пару секунд", show_alert=True)
        return
    try:
        _, qid_text, action = (callback.data or "").split(":")
        qid = int(qid_text)
    except ValueError:
        await callback.answer("Некорректная кнопка")
        return
    if action == "approve":
        ok, text = await asyncio.to_thread(answer_human, qid, "approve")
        await callback.answer(text[:190], show_alert=not ok)
        if ok and callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001 - message may be old
                pass
        return
    prompt = (
        "Напишите замечания ответом (reply) на это сообщение."
        if action == "revise"
        else "Напишите ответ ответом (reply) на это сообщение."
    )
    if callback.message:
        sent = await answer_md(callback.message, prompt)
        await_reply[sent.message_id] = qid
    await callback.answer()


@router.callback_query(F.data.in_({"cancel:yes", "cancel:no"}))
async def cb_cancel(callback: CallbackQuery) -> None:
    if APPLY["restarting"]:
        await callback.answer("Идёт перезапуск сервера, повторите через пару секунд", show_alert=True)
        return
    if callback.data == "cancel:no":
        await callback.answer("Отмена отменена")
        if callback.message:
            await callback.message.edit_text("Ок, продолжаем.")
        return
    await callback.answer("Отмена запрошена")
    stopped = await asyncio.to_thread(run_control.cancel_run)
    if callback.message:
        await callback.message.edit_text(
            "🛑 Отмена запрошена." if stopped else "Активного прогона уже нет."
        )


@router.message(F.text)
async def h_text(message: Message) -> None:
    text = (message.text or "").strip()
    if not text:
        return
    if APPLY["restarting"]:
        await answer_md(message, "Сейчас применяю модели (перезапуск сервера). Повторите через несколько секунд.")
        return
    qid = None
    if message.reply_to_message:
        replied = message.reply_to_message.message_id
        qid = await_reply.get(replied) or question_messages.get(replied)
    if qid is not None:
        ok, out = await asyncio.to_thread(answer_human, qid, text)
        if ok:
            await_reply.pop(message.reply_to_message.message_id, None)
        await answer_md(message, ("✅ " if ok else "") + out)
        return
    await ask_secretary(message, text)


# ------------------------------------------------------------------- progress loop

async def progress_loop(bot: Bot, chat_id: int) -> None:
    state = load_state()
    while True:
        try:
            task = APPLY.get("task")
            if model_admin.pending_exists() and (task is None or task.done()) and not APPLY["restarting"]:
                await schedule_apply(bot, chat_id)
            snapshot = await asyncio.to_thread(db_snapshot, int(state.get("last_event_id") or 0))
            await apply_snapshot(bot, chat_id, state, snapshot)
        except Exception:  # noqa: BLE001 - keep the bot alive
            logging.exception("progress loop failed")
        await asyncio.sleep(2)


async def apply_snapshot(bot: Bot, chat_id: int, state: dict, snapshot: dict) -> None:
    if snapshot.get("no_db"):
        if state.get("run_tag"):
            state["run_tag"] = ""
            state["last_event_id"] = 0
            state["sent_questions"] = []
            state["run_status"] = ""
            question_messages.clear()
            await_reply.clear()
            save_state(state)
        return

    tag = snapshot["run_tag"]
    if not state.get("initialized"):
        state["initialized"] = True
        state["run_tag"] = tag
        state["last_event_id"] = int(snapshot["max_event"])
        state["run_status"] = snapshot["run_status"]
        state["sent_questions"] = []
        save_state(state)
        return

    if tag and tag != state.get("run_tag"):
        task = (snapshot.get("task") or "").strip()
        await send_md(bot,
            chat_id,
            "🆕 Запущен новый прогон." + (f"\nЗадача: {task[:300]}" if task else ""),
        )
        state["run_tag"] = tag
        state["last_event_id"] = 0
        state["sent_questions"] = []
        state["run_status"] = "running"
        question_messages.clear()
        await_reply.clear()

    for event in snapshot["events"]:
        line = event_line(event)
        if line:
            try:
                await send_md(bot, chat_id, line)
            except Exception:  # noqa: BLE001
                logging.exception("failed to send event line")
        state["last_event_id"] = int(event["id"])

    sent = set(int(x) for x in state.get("sent_questions", []))
    for question in snapshot["questions"]:
        qid = int(question["id"])
        if qid in sent:
            continue
        await send_question(bot, chat_id, question)
        sent.add(qid)
    state["sent_questions"] = sorted(sent)

    status = snapshot["run_status"]
    previous = state.get("run_status")
    if status in ("done", "cancelled") and previous == "running":
        note = "🏁 Прогон завершён." if status == "done" else "🛑 Прогон отменён."
        await send_md(bot, chat_id, note)
    if status == "failed" and previous == "running":
        await send_md(bot,
            chat_id,
            "💥 Прогон упал (ошибка оркестратора). Подробности в run/console.log.",
        )
    if status == "running" and not snapshot.get("active") and previous == "running":
        await send_md(bot,
            chat_id,
            "⚠️ Оркестратор не активен, а статус всё ещё running. "
            "Возможно, прогон упал — спросите секретаря или посмотрите run/console.log.",
        )
        status = "unknown"
    state["run_status"] = status
    save_state(state)


# ---------------------------------------------------------------------------- main

async def run_bot(token: str, chat_id: int) -> None:
    try:
        await asyncio.to_thread(prepare_secretary)
    except Exception:  # noqa: BLE001 - commands still work
        logging.exception("could not prepare secretary session at startup")

    bot = Bot(token, default=DefaultBotProperties(parse_mode=None))
    me = await bot.get_me()
    logging.info("bot @%s started, chat_id=%s", me.username, chat_id)
    print(f"Бот @{me.username} запущен; разрешённый чат: {chat_id}")

    dispatcher = Dispatcher()
    dispatcher.message.middleware(Allowlist(chat_id))
    dispatcher.callback_query.middleware(Allowlist(chat_id))
    dispatcher.include_router(router)

    await bot.set_my_commands(
        [
            BotCommand(command="newtask", description="запустить прогон"),
            BotCommand(command="resume", description="продолжить сохранённый прогон"),
            BotCommand(command="status", description="состояние"),
            BotCommand(command="tasks", description="задачи"),
            BotCommand(command="events", description="последние события"),
            BotCommand(command="questions", description="открытые вопросы"),
            BotCommand(command="answer", description="ответить на вопрос"),
            BotCommand(command="cancel", description="отменить прогон"),
            BotCommand(command="models", description="модели агентов"),
            BotCommand(command="setmodel", description="сменить модель агента"),
            BotCommand(command="compact", description="пороги авто-сжатия контекста"),
            BotCommand(command="compactset", description="задать порог сжатия"),
            BotCommand(command="compactnow", description="сжать контекст роли"),
            BotCommand(command="fallback", description="запасная модель"),
            BotCommand(command="fallbackset", description="задать запасную модель"),
            BotCommand(command="fallbackoff", description="снять запасную модель"),
            BotCommand(command="ask", description="спросить секретаря"),
        ]
    )

    asyncio.create_task(progress_loop(bot, chat_id))
    if PENDING_FILE.exists():
        await send_md(bot,
            chat_id,
            "Есть неприменённые изменения моделей — применю в безопасном окне.",
        )
        await schedule_apply(bot, chat_id)
    await dispatcher.start_polling(bot, drop_pending_updates=True)


def cmd_whoami(token: str) -> int:
    try:
        with urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20) as response:
            data = json.loads(response.read())
    except Exception as exc:  # noqa: BLE001
        print(f"Ошибка Telegram API: {exc}", file=sys.stderr)
        return 1
    chats: dict[int, str] = {}
    for update in data.get("result", []):
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        if chat.get("id"):
            chats[int(chat["id"])] = (
                chat.get("username") or chat.get("title") or chat.get("first_name") or "?"
            )
    if not chats:
        print("Нет сообщений боту. Напишите боту /start и повторите.")
        return 0
    for cid, name in chats.items():
        print(f"chat_id={cid}  ({name})")
    return 0


def cmd_check(token: str) -> int:
    try:
        with urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=20) as response:
            data = json.loads(response.read())
    except Exception as exc:  # noqa: BLE001
        print(f"Ошибка Telegram API: {exc}", file=sys.stderr)
        return 1
    if not data.get("ok"):
        print(f"Telegram ответил ошибкой: {data}", file=sys.stderr)
        return 1
    user = data["result"]
    print(f"Токен валиден: @{user.get('username')} ({user.get('first_name')})")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="tg_bot.py")
    parser.add_argument("--check", action="store_true", help="проверить токен")
    parser.add_argument("--whoami", action="store_true", help="показать chat_id по сообщениям боту")
    args = parser.parse_args(argv)

    RUN_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
    )

    token, chat_id = load_config()
    if not token:
        print(
            "Не задан TELEGRAM_BOT_TOKEN (env или run/telegram.json).\n"
            "Файл: {\"token\": \"...\", \"chat_id\": 123456789} с правами 600.",
            file=sys.stderr,
        )
        return 2
    if args.check:
        return cmd_check(token)
    if args.whoami:
        return cmd_whoami(token)
    if not chat_id:
        print(
            "Не задан TELEGRAM_ALLOWED_CHAT_ID (env или run/telegram.json).\n"
            "Подсказка: python3 tg_bot.py --whoami",
            file=sys.stderr,
        )
        return 2
    try:
        asyncio.run(run_bot(token, chat_id))
    except KeyboardInterrupt:
        print("\nБот остановлен.")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))