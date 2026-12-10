#!/usr/bin/env python3
"""Backend of the `assistant` opencode tool used by the secretary agent.

The secretary may read the whole project state/history with the normal read tools, but
state-changing actions go through this tool. The tool only accepts calls from the
secretary session registered in run/secretary.json.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

import model_admin
import run_control
import settings
import team
import team_db

PROJECT = Path(__file__).resolve().parent
RUN_DIR = PROJECT / "run"
SECRETARY_FILE = RUN_DIR / "secretary.json"

STATUS_LEGEND = (
    "Статусы задач: plan_pending — назначена, ждёт план; plan_review — план сдан, "
    "ждёт ревью; build_pending — план одобрен, идёт/ожидается BUILD; "
    "build_review — отчёт BUILD сдан, ждёт ревью; done — закрыта."
)


class Reject(Exception):
    pass


def secretary_session_id() -> str | None:
    try:
        return json.loads(SECRETARY_FILE.read_text("utf-8")).get("session_id")
    except (OSError, json.JSONDecodeError):
        return None


def _open_db() -> sqlite3.Connection:
    if not team_db.db_path().exists():
        raise Reject("нет базы прогона: сначала запустите задачу (/newtask)")
    return team_db.connect(team_db.db_path())


def _run_status() -> tuple[str, str, str]:
    if not team_db.db_path().exists():
        return "нет прогона", "", ""
    conn = team_db.connect(team_db.db_path())
    try:
        status = team_db.get_meta(conn, "run_status", "?") or "?"
        tag = team_db.get_meta(conn, "run_tag", "") or ""
        task = team_db.get_meta(conn, "task", "") or ""
        return status, tag, task
    finally:
        conn.close()


def _server_state() -> tuple:
    """(client|None, note): never confuse a busy server with a stopped one."""
    server = team.load_server()
    if not server:
        return None, "сервер не запущен (нет run/server.json)"
    client = team.OpenCode(server["url"], server.get("password"), timeout=20)
    if client.health():
        return client, "ok"
    pid = server.get("pid")
    if pid and team.pid_is_alive(pid):
        return None, f"сервер занят и не отвечает (процесс pid {pid} жив)"
    return None, "сервер не запущен"


def _role_state(client, conn, role: str) -> str:
    """Describe what a role is doing right now by inspecting its live session."""
    session_id = team_db.get_session_id(conn, role)
    if not session_id:
        return "нет сессии"
    if client is None:
        return "живые данные недоступны (сервер не отвечает)"
    try:
        messages = client.messages(session_id)
    except Exception:  # noqa: BLE001
        return "сессию не удалось прочитать"
    if not messages:
        return "ещё не работал"
    info = messages[-1].get("info") or {}
    t = info.get("time") or {}
    activity = t.get("completed") or t.get("created")
    when = time.strftime("%H:%M:%S", time.localtime(activity / 1000)) if activity else "?"
    if info.get("role") == "user":
        return f"ход запускается (промпт {when})"
    if not t.get("completed"):
        return f"идёт ход (с {when})"
    return f"простаивает (последняя активность {when})"


def _live_section(conn) -> str:
    client, note = _server_state()
    lines = ["Сейчас (живое состояние сессий):"]
    if client is None:
        lines.append(f"- opencode: {note}")
    for role in team_db.ROLES:
        lines.append(f"- {role}: {_role_state(client, conn, role)}")
    unconsumed = conn.execute("SELECT COUNT(*) AS n FROM events WHERE consumed=0").fetchone()["n"]
    active = run_control.is_active()
    lines.append(
        f"оркестратор: {'активен' if active else 'не активен'}; "
        f"неразобранных событий: {unconsumed}"
    )
    return "\n".join(lines)


def do_status(conn, args) -> str:
    if not team_db.db_path().exists():
        return (
            "Активного прогона нет.\n"
            f"Оркестратор запущен: {'да' if run_control.is_active() else 'нет'}."
        )
    status, tag, task = _run_status()
    lines = [
        f"run_status={status}",
        f"run_tag={tag}",
        f"задача: {task[:400]}" if task else "задача: (нет)",
        f"оркестратор: {'активен' if run_control.is_active() else 'не активен'}",
        "",
        _live_section(conn),
        "",
        team_db.summary(conn),
        "",
        STATUS_LEGEND,
    ]
    open_q = team_db.open_questions(conn, "human")
    lines.append(f"\nОткрытых вопросов человеку: {len(open_q)}")
    for q in open_q:
        lines.append(f"- q{q['id']} ({q['kind']}): {q['text'][:160]}")
    return "\n".join(lines)


def do_tasks(conn, args) -> str:
    rows = team_db.list_tasks(conn)
    if rows:
        body = "\n".join(
            f"- {r['id']} ({r['worker']}): {r['status']}; цель: {r['goal']}"
            for r in rows
        )
    else:
        body = "Задач пока нет."
    return body + "\n\n" + _live_section(conn) + "\n\n" + STATUS_LEGEND


def do_events(conn, args) -> str:
    limit = max(1, min(int(args.limit or 20), 100))
    rows = team_db.recent_events(conn, limit)
    if not rows:
        return "Событий нет."
    return "\n".join(team_db.format_event_meta(r) for r in rows)


def do_questions(conn, args) -> str:
    rows = team_db.open_questions(conn, "human")
    if not rows:
        return "Открытых вопросов человеку нет."
    return "\n\n".join(
        f"q{q['id']} · {q['kind']} · от {q['from_role']}\n{q['text']}" for q in rows
    )


def do_question(conn, args) -> str:
    if not args.id:
        raise Reject("нужен --id (например q3)")
    question = team_db.get_question(conn, args.id)
    if not question:
        raise Reject(f"вопрос {args.id} не найден")
    return (
        f"q{question['id']} · {question['kind']} · {question['from_role']} → "
        f"{question['to_role']} · status={question['status']}\n\n{question['text']}"
    )


def do_answer(conn, args) -> str:
    if not args.id or not (args.text or "").strip():
        raise Reject("нужны --id и --text")
    qid = team_db.answer_human(conn, args.id, args.text)
    return f"Ответ на q{qid} принят и передан оркестратору."


def do_start(conn, args) -> str:
    task = (args.task or args.text or "").strip()
    if not task:
        raise Reject("нужна формулировка задачи (--task)")
    try:
        result = run_control.start_run(task)
    except run_control.RunBusy:
        return "Прогон уже выполняется. Новый не запущен; предложи оператору /cancel."
    except run_control.RunError as exc:
        raise Reject(str(exc)) from None
    tag = result.get("run_tag") or "(тег появится через пару секунд)"
    return f"Новый прогон запущен (pid {result.get('pid')}, run_tag {tag})."


def do_stop(conn, args) -> str:
    if not run_control.is_active():
        return "Активного прогона нет — останавливать нечего."
    run_control.cancel_run()
    return "Отмена прогона запрошена; текущий шаг агента будет прерван."


def do_tell_controller(conn, args) -> str:
    text = (args.text or "").strip()
    if not text:
        raise Reject("нужен текст указания (--text)")
    if not run_control.is_active():
        raise Reject("нет активного прогона: передать указание контролёру некому")
    if conn is None:
        raise Reject("нет базы прогона")
    phase = team_db.get_phase(conn, "controller")
    if phase is None:
        return "Прогон только запускается. Повторите через несколько секунд."
    if phase == "plan":
        return (
            "Сейчас идёт согласование плана (PLAN). Передайте замечания как ответ на вопрос "
            "человеку (/questions) — контролёр учтёт их при доработке плана."
        )
    team_db.add_event(conn, "human", "inject", {"text": text, "target": "controller"})
    return (
        "Указание поставлено в очередь контролёру. Оно будет доставлено после "
        "текущего шага оркестратора."
    )


def do_models(conn, args) -> str:
    text = model_admin.models_text()
    if not run_control.is_active():
        text += "\n\nАктивного прогона нет; изменения применятся при следующем запуске бота/прогона."
    return text


def do_setmodel(conn, args) -> str:
    target = (args.target or "").strip()
    model = (args.model or "").strip()
    if not target or not model:
        raise Reject("нужны --target и --model")
    profiles = model_admin.expand_targets(target)
    if not profiles:
        raise Reject(f"неизвестная цель «{target}»")
    if not team.parse_model_id(model):
        raise Reject("модель должна быть в формате provider/model")
    ok, detail = model_admin.live_check(model)
    if not ok:
        raise Reject(f"модель не принята: {detail}")
    model_admin.write_config(profiles, model)
    model_admin.mark_pending(profiles, model)
    lines = [
        f"Модель {model} записана для: {', '.join(profiles)}.",
        f"Живая проверка: {detail}.",
    ]
    if model_admin.SECRETARY_PROFILE in profiles:
        lines.append("Секретарь перейдёт на неё со следующего сообщения.")
    if run_control.is_active():
        lines.append(
            "Применение к текущему прогону поставлено в очередь: бот перезагрузит конфиг "
            "в безопасном окне, не останавливая прогон."
        )
    else:
        lines.append("Активного прогона нет; изменение применится при следующем запуске бота/прогона.")
    return "\n".join(lines)


def do_compact(conn, args) -> str:
    thresholds = settings.compact_thresholds()
    client, note = _server_state()
    lines = ["Авто-компактирование контекста (порог по tokens.total; 0 = выкл):"]
    for role in settings.COMPACT_ROLES:
        session_id = None
        if role == "secretary":
            session_id = secretary_session_id()
        elif conn is not None:
            session_id = team_db.get_session_id(conn, role)
        used = "—"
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
        lines.append(f"({note})")
    lines.append(
        "Изменить: setcompact --target {role|all} --tokens {N} (0 = выключить); "
        "применяется к следующему ходу."
    )
    return "\n".join(lines)


def do_setcompact(conn, args) -> str:
    target = (args.target or "").strip()
    if not target or args.tokens is None:
        raise Reject("нужны --target (роль|all) и --tokens (0 = выключить)")
    try:
        roles = settings.set_compact(target, args.tokens)
    except ValueError as exc:
        raise Reject(str(exc)) from None
    thresholds = settings.compact_thresholds()
    return "Порог компактирования обновлён: " + ", ".join(
        f"{role}={settings.format_tokens(thresholds.get(role, 0))}" for role in roles
    )


def do_fallback(conn, args) -> str:
    return model_admin.fallback_text()


def _fallback_where(profiles: list[str]) -> str:
    if profiles == ["global"]:
        return "общая"
    if profiles == list(model_admin.ROLE_PROFILES):
        return "все профили"
    return ", ".join(profiles)


def do_setfallback(conn, args) -> str:
    target = (args.target or "global").strip()
    profiles = model_admin.expand_fallback_targets(target)
    if not profiles:
        raise Reject(f"неизвестная цель «{target}»")
    model = (args.model or "").strip()
    if not model:
        raise Reject("нужен --model (provider/model; off — снять)")
    where = _fallback_where(profiles)
    if model.lower() in ("off", "none", "выкл"):
        if profiles == ["global"]:
            settings.set_fallback(None, args.after)
        else:
            if profiles == list(model_admin.ROLE_PROFILES):
                settings.set_fallback(None, args.after)
            settings.set_fallback(None, args.after, profiles=profiles)
        return f"Запасная модель снята для: {where}."
    if not team.parse_model_id(model):
        raise Reject("модель должна быть в формате provider/model")
    ok, detail = model_admin.live_check(model)
    if not ok:
        raise Reject(f"модель не принята: {detail}")
    kwargs = {} if profiles == ["global"] else {"profiles": profiles}
    try:
        state = settings.set_fallback(model, args.after, **kwargs)
    except ValueError as exc:
        raise Reject(str(exc)) from None
    return (
        f"Запасная модель {model} записана ({detail}) для: {where}.\n"
        f"Переключение: при ошибке или простое {state['after']} с; "
        "после успешного хода следующий запрос снова на основной модели."
    )


def do_result(conn, args) -> str:
    if conn is None:
        return "Финального заключения контролёра пока нет."
    content = team_db.last_final_result(conn)
    if not content:
        return "Финального заключения контролёра пока нет."
    return content


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="assistant_agent.py")
    parser.add_argument("--session", required=True)
    parser.add_argument(
        "action",
        choices=[
            "status",
            "tasks",
            "events",
            "questions",
            "question",
            "answer",
            "start",
            "stop",
            "tell_controller",
            "result",
            "models",
            "setmodel",
            "compact",
            "setcompact",
            "fallback",
            "setfallback",
        ],
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--id")
    parser.add_argument("--text")
    parser.add_argument("--task")
    parser.add_argument("--target")
    parser.add_argument("--model")
    parser.add_argument("--tokens")
    parser.add_argument("--after", type=int)
    args = parser.parse_args(argv)

    expected = secretary_session_id()
    if not expected:
        print(
            "ОТКАЗ: секретарь не инициализирован (запустите tg_bot.py, он создаст сессию)",
            file=sys.stderr,
        )
        return 2
    if args.session != expected:
        print("ОТКАЗ: этот инструмент доступен только сессии секретаря", file=sys.stderr)
        return 2

    handlers = {
        "status": do_status,
        "tasks": do_tasks,
        "events": do_events,
        "questions": do_questions,
        "question": do_question,
        "answer": do_answer,
        "start": do_start,
        "stop": do_stop,
        "tell_controller": do_tell_controller,
        "result": do_result,
        "models": do_models,
        "setmodel": do_setmodel,
        "compact": do_compact,
        "setcompact": do_setcompact,
        "fallback": do_fallback,
        "setfallback": do_setfallback,
    }
    handler = handlers[args.action]

    needs_db = args.action in (
        "tasks",
        "events",
        "questions",
        "question",
        "answer",
        "tell_controller",
    )
    conn = None
    try:
        if needs_db:
            conn = _open_db()
        else:
            conn = team_db.connect(team_db.db_path()) if team_db.db_path().exists() else None
        print(handler(conn, args))
        return 0
    except (Reject, ValueError) as exc:
        print(f"ОТКАЗ: {exc}", file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))