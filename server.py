#!/usr/bin/env python3
"""Офис агентов: локальная страница со всеми запущенными сессиями Claude Code.

Только стандартная библиотека. Слушает 127.0.0.1, наружу не публикуется.
Работает на macOS, Linux и Windows; что умеет терминальная часть на каждой
системе, описано в разделе «подключение к терминалу» ниже.
Запуск: python3 server.py [--port 7717] [--open]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECTS = os.path.expanduser("~/.claude/projects")
IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
CLAUDE = shutil.which("claude") or os.path.expanduser(
    "~/.local/bin/claude.exe" if IS_WIN else "~/.local/bin/claude")
TOKEN = secrets.token_urlsafe(24)
# Одноразовые коды для ссылок, которые уходят в аргументы чужого процесса (браузера):
# аргументы видны другим пользователям машины, поэтому сам токен туда не кладем.
_boot_codes: dict[str, float] = {}
_boot_lock = threading.Lock()


def new_boot_code() -> str:
    code = secrets.token_urlsafe(24)
    with _boot_lock:
        _boot_codes[code] = time.time() + 60
    return code


def redeem_boot_code(code: str) -> bool:
    """Код действует один раз и не дольше минуты."""
    with _boot_lock:
        expires = _boot_codes.pop(code, 0)
    drop_launch_files()
    return time.time() < expires


_launch_dirs: list[str] = []


def launch_page(base: str) -> str:
    """Адрес для браузера, в котором нет секретов.

    Код запуска лежит в файле, доступном только владельцу, а браузеру в аргументы
    уходит лишь путь к этому файлу. Файл удаляется после входа или через минуту.
    """
    folder = tempfile.mkdtemp(prefix="agent-office-")          # права 0700
    path = os.path.join(folder, "open.html")
    target = json.dumps(f"{base}#boot={new_boot_code()}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"<!DOCTYPE html><meta charset=utf-8><title>Офис агентов</title>"
                f"<script>location.replace({target})</script>")
    _launch_dirs.append(folder)
    threading.Timer(60, drop_launch_files).start()
    return "file://" + urllib.request.pathname2url(path) if IS_WIN else "file://" + urllib.parse.quote(path)


def drop_launch_files() -> None:
    while _launch_dirs:
        shutil.rmtree(_launch_dirs.pop(), ignore_errors=True)
TAIL_BYTES = 1_500_000
SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BG_ID_RE = re.compile(r"^[0-9a-f]{8}$")
TAG_RE = re.compile(
    r"<(system-reminder|local-command-caveat|command-message|command-args|"
    r"local-command-stdout|task-notification)>.*?</\1>",
    re.S,
)
CMD_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)

NAMES_FILE = os.path.expanduser("~/.config/agent-office/names.json")
_names_lock = threading.Lock()
_lock = threading.Lock()
_sessions_cache: tuple[float, list] = (0.0, [])
_feed_cache: dict[str, tuple[tuple, list]] = {}
_ctx_cache: dict[str, int] = {}          # sid -> сколько токенов контекста занято в последнем ходе
_links_cache: dict[str, list] = {}       # sid -> [(время, адрес или имя собеседника)]
PEER_IN_RE = re.compile(r'<cross-session-message from="([^"]*)"(?: from-name="([^"]*)")?')
SOCK_RE = re.compile(r"/(\d+)\.sock$")
TALK_WINDOW = 10 * 60                    # сколько секунд после сообщения агенты «на встрече»
SUBAGENT_WINDOW = 15 * 60
_path_cache: dict[str, str] = {}


def run(cmd: list[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return ""


# ---------- свои названия сессий и групп ----------

def load_names() -> dict:
    try:
        with open(NAMES_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError):
        d = {}
    return {"sessions": dict(d.get("sessions") or {}), "groups": dict(d.get("groups") or {})}


def save_names(d: dict) -> None:
    os.makedirs(os.path.dirname(NAMES_FILE), exist_ok=True)
    tmp = NAMES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, NAMES_FILE)


def session_key(raw: dict) -> str:
    """Ключ, который переживает /clear: id фоновой сессии или pid с временем запуска."""
    if raw.get("kind") == "background" and raw.get("id"):
        return f"bg:{raw['id']}"
    return f"pid:{raw.get('pid')}:{raw.get('startedAt')}"


def set_name(kind: str, key: str, name: str) -> tuple[int, dict]:
    global _sessions_cache
    name = " ".join("".join(ch for ch in name if ch.isprintable()).split())[:80]
    if kind not in ("session", "group") or not key or len(key) > 600:
        return 400, {"error": "Не понял, что переименовать."}
    with _names_lock:
        d = load_names()
        book = d["sessions" if kind == "session" else "groups"]
        if name:
            book[key] = {"name": name, "seen": time.time()} if kind == "session" else name
        else:
            book.pop(key, None)
        cutoff = time.time() - 30 * 86400        # забываем названия давно закрытых сессий
        d["sessions"] = {k: v for k, v in d["sessions"].items() if v.get("seen", 0) > cutoff}
        try:
            save_names(d)
        except OSError as e:
            return 500, {"error": f"Не удалось сохранить: {e}"}
    with _lock:
        _sessions_cache = (0.0, [])
    return 200, {"ok": True}


def touch_names(keys: set) -> None:
    """Раз в сутки отмечаем, что названная сессия еще жива."""
    with _names_lock:
        d = load_names()
        stale = [k for k in keys if k in d["sessions"] and time.time() - d["sessions"][k].get("seen", 0) > 86400]
        if not stale:
            return
        for k in stale:
            d["sessions"][k]["seen"] = time.time()
        try:
            save_names(d)
        except OSError:
            pass


# ---------- заполнение контекста («возраст» агента) ----------

_window_cache: tuple[float, int] = (0.0, 0)


def context_limit(used: int) -> int:
    """Размер окна контекста: AGENT_OFFICE_CONTEXT, затем autoCompactWindow из настроек Claude Code."""
    global _window_cache
    env = os.environ.get("AGENT_OFFICE_CONTEXT", "")
    if env.isdigit():
        return int(env)
    ts, cached = _window_cache
    if time.time() - ts > 60:
        cached = 0
        try:
            with open(os.path.expanduser("~/.claude/settings.json"), encoding="utf-8") as f:
                found = re.findall(r'"autoCompactWindow"\s*:\s*(\d+)', f.read())
            cached = max(map(int, found)) if found else 0
        except OSError:
            pass
        _window_cache = (time.time(), cached)
    # без настройки считаем окно в 200 тыс., пока сессия сама не показала, что оно больше
    return cached or (1_000_000 if used > 200_000 else 200_000)


# ---------- сессии ----------

def list_sessions() -> list[dict]:
    global _sessions_cache
    with _lock:
        ts, cached = _sessions_cache
        if time.time() - ts < 2:
            return cached
    try:
        raw = json.loads(run([CLAUDE, "agents", "--json"]) or "[]")
    except json.JSONDecodeError:
        raw = []
    out = []
    names = load_names()
    ttys = process_ttys([str(s.get("pid") or "") for s in raw])
    for s in raw:
        sid = s.get("sessionId") or ""
        if not SID_RE.match(sid):
            continue
        kind = s.get("kind") or "interactive"
        state = s.get("state") or s.get("status") or "unknown"
        if state == "busy":
            state = "working"
        feed = read_feed(sid)
        cwd = s.get("cwd") or ""
        key = session_key(s)
        orig = s.get("name") or sid[:8]
        folder = os.path.basename(cwd.rstrip("/\\")) or cwd
        reachable = terminal_for(ttys.get(str(s.get("pid") or ""))) is not None
        alias = (names["sessions"].get(key) or {}).get("name")
        out.append({
            "sessionId": sid,
            "key": key,
            "name": alias or orig,
            "origName": orig if alias else None,
            "cwd": cwd,
            "project": names["groups"].get(cwd) or folder,
            "folder": folder if names["groups"].get(cwd) else None,
            "kind": kind,
            "state": state,
            "startedAt": s.get("startedAt"),
            "lastAt": feed[-1]["ts"] if feed else None,
            "now": feed[-1]["text"][:160] if feed else "",
            "nowRole": feed[-1]["role"] if feed else "",
            "canFocus": kind == "background" or reachable,
            "canSend": kind == "interactive" and reachable and state in ("idle", "working"),
            "hint": NO_TERMINAL_HINT if kind == "interactive" and not reachable else None,
            "subagents": subagents(sid),
            "context": _ctx_cache.get(sid, 0),
            "contextLimit": context_limit(_ctx_cache.get(sid, 0)),
        })
    out.extend(codex_sessions(names))
    touch_names({s["key"] for s in out})
    resolve_parents(out)
    resolve_talks(out, raw)
    with _lock:
        _sessions_cache = (time.time(), out)
        _raw_by_sid.clear()
        _raw_by_sid.update({s["sessionId"]: s for s in raw if s.get("sessionId")})
    return out


_raw_by_sid: dict[str, dict] = {}


def raw_session(sid: str) -> dict | None:
    list_sessions()
    with _lock:
        return _raw_by_sid.get(sid)


# ---------- сессии Codex (только просмотр) ----------
#
# У Codex нет списка запущенных сессий, поэтому «в офисе» считаются те, чей журнал
# менялся за последние CODEX_HOURS часов. Перейти к такой сессии или написать ей
# из офиса нельзя, расход токенов Codex в счетчик не входит.

CODEX_HOME = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
CODEX_HOURS = float(os.environ.get("AGENT_OFFICE_CODEX_HOURS") or 2)
CODEX_HINT = "Это сессия Codex: офис ее только показывает, перейти к ней или написать ей отсюда нельзя."
_codex_cache: dict[str, tuple[tuple, dict]] = {}
_codex_paths: dict[str, str] = {}
_codex_titles: tuple[float, dict] = (0.0, {})


def codex_titles() -> dict[str, str]:
    global _codex_titles
    path = os.path.join(CODEX_HOME, "session_index.jsonl")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    if mtime != _codex_titles[0]:
        out = {}
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                        out[str(d.get("id"))] = str(d.get("thread_name") or "")
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
        _codex_titles = (mtime, out)
    return _codex_titles[1]


def codex_text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(b.get("text") or "") for b in content or [] if isinstance(b, dict)).strip()


def parse_codex(path: str) -> dict | None:
    try:
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size)
        hit = _codex_cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        with open(path, "rb") as f:
            meta = (json.loads(f.readline()).get("payload") or {})
            if st.st_size > TAIL_BYTES:
                f.seek(st.st_size - TAIL_BYTES)
                f.readline()
            data = f.read()
    except (OSError, json.JSONDecodeError, AttributeError):
        return None
    sid = str(meta.get("id") or meta.get("session_id") or "")
    if not SID_RE.match(sid):
        return None
    cwd, last_task, items = str(meta.get("cwd") or ""), "", []
    ctx = window = 0
    for line in data.splitlines():
        if len(line) > 300_000 or not (b"response_item" in line or b"task_" in line
                                       or b"turn_context" in line or b"token_count" in line):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind, p, ts = d.get("type"), d.get("payload") or {}, d.get("timestamp")
        if not isinstance(p, dict):
            continue
        if kind == "turn_context" and p.get("cwd"):
            cwd = str(p["cwd"])
        elif kind == "event_msg" and p.get("type") in ("task_started", "task_complete"):
            last_task = p["type"]
            if str(p.get("model_context_window") or "").isdigit():
                window = int(p["model_context_window"])
        elif kind == "event_msg" and p.get("type") == "token_count":
            info = p.get("info") if isinstance(p.get("info"), dict) else {}
            last = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
            if isinstance(last.get("input_tokens"), int):
                ctx = last["input_tokens"]
            if isinstance(info.get("model_context_window"), int):
                window = info["model_context_window"]
        elif kind == "response_item":
            t = p.get("type")
            if t == "message" and p.get("role") in ("user", "assistant"):
                text = codex_text(p.get("content"))
                if text and not (p["role"] == "user" and text.lstrip().startswith("<")):
                    items.append({"role": p["role"], "text": text[:4000], "ts": ts})
            elif t in ("function_call", "custom_tool_call"):
                arg = str(p.get("arguments") or p.get("input") or "").strip()
                first = arg.splitlines()[0][:200] if arg else ""
                items.append({"role": "tool", "text": f"{p.get('name') or 'tool'}: {first}" if first else str(p.get("name")), "ts": ts})
    out = {"id": sid, "cwd": cwd, "started": meta.get("timestamp"), "mtime": st.st_mtime,
           "running": last_task == "task_started", "items": items[-120:],
           "context": ctx, "window": window}
    _codex_cache[path] = (key, out)
    return out


def codex_sessions(names: dict) -> list[dict]:
    out, now = [], time.time()
    titles = codex_titles()
    alive = set()
    for path in glob.iglob(os.path.join(CODEX_HOME, "sessions", "**", "rollout-*.jsonl"), recursive=True):
        try:
            if now - os.path.getmtime(path) > CODEX_HOURS * 3600:
                continue
        except OSError:
            continue
        c = parse_codex(path)
        if not c:
            continue
        alive.add(path)
        sid, cwd, feed = c["id"], c["cwd"], c["items"]
        _codex_paths[sid] = path
        key = "codex:" + sid
        orig = titles.get(sid) or "Codex " + sid[:8]
        folder = os.path.basename(cwd.rstrip("/\\")) or cwd or "codex"
        alias = (names["sessions"].get(key) or {}).get("name")
        try:
            started = int(datetime.fromisoformat(str(c["started"]).replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            started = int(c["mtime"] * 1000)
        out.append({
            "sessionId": sid, "key": key, "name": alias or orig, "origName": orig if alias else None,
            "cwd": cwd, "project": names["groups"].get(cwd) or folder,
            "folder": folder if names["groups"].get(cwd) else None,
            "kind": "codex",
            # долгая команда может молчать, поэтому «работает» держим 10 минут после последней записи
            "state": "working" if c["running"] and now - c["mtime"] < 600 else "idle",
            "startedAt": started,
            "lastAt": feed[-1]["ts"] if feed else None,
            "now": feed[-1]["text"][:160] if feed else "", "nowRole": feed[-1]["role"] if feed else "",
            "canFocus": False, "canSend": False, "hint": CODEX_HINT, "subagents": [],
            "context": c["context"], "contextLimit": c["window"] or 258_400,
        })
    for path in set(_codex_cache) - alive:
        del _codex_cache[path]
    for sid in [k for k, v in _codex_paths.items() if v not in alive]:
        del _codex_paths[sid]
    return out


# ---------- кто кого запустил ----------

SAME_SESSION = ("clear", "compact", "resume")    # та же сессия под новым id
_derived_cache: dict[str, tuple[float, list]] = {}
_pid_cache: tuple[float, dict] = (0.0, {})


def derived_from(sid: str, live: bool) -> list[tuple[str, str]]:
    """Записи derived-from из журнала: [(id прежней сессии, каким образом)]."""
    hit = _derived_cache.get(sid)
    if hit and (not live or time.time() - hit[0] < 300):
        return hit[1]
    out: list[tuple[str, str]] = []
    path = transcript_path(sid)
    if path:
        try:
            with open(path, "rb") as f:
                for line in f:
                    if b'"type":"derived-from"' not in line:
                        continue
                    try:
                        for x in json.loads(line).get("sessions") or []:
                            t = (str(x.get("id")), str(x.get("via")))
                            if t not in out:
                                out.append(t)
                    except (json.JSONDecodeError, AttributeError):
                        pass
        except OSError:
            pass
    _derived_cache[sid] = (time.time(), out)
    return out


def lineage(sid: str, follow: tuple) -> tuple[set, list]:
    """Все прежние id этой сессии и id сессий, от которых она была ответвлена."""
    ids, spawns, queue = {sid}, [], [sid]
    while queue and len(ids) < 200:
        cur = queue.pop(0)
        for old, via in derived_from(cur, cur == sid):
            if via in follow:
                if old not in ids:
                    ids.add(old)
                    queue.append(old)
            elif via not in SAME_SESSION and old not in spawns:
                spawns.append(old)
    return ids, spawns


def resolve_parents(sessions: list[dict]) -> None:
    identity = {s["sessionId"]: lineage(s["sessionId"], SAME_SESSION)[0] for s in sessions}
    for s in sessions:
        s["parent"], s["orphan"] = None, False
        spawns = lineage(s["sessionId"], ("clear", "compact"))[1]
        if not spawns:
            continue
        # родитель: живая сессия, в чьей истории есть исходный id и которая запущена раньше
        cands = [p for p in sessions if p is not s
                 and identity[p["sessionId"]] & set(spawns)
                 and (p.get("startedAt") or 0) < (s.get("startedAt") or 0)]
        if cands:
            s["parent"] = max(cands, key=lambda p: p.get("startedAt") or 0)["sessionId"]
        else:
            s["orphan"] = True


def subagents(sid: str) -> list[dict]:
    path = transcript_path(sid)
    if not path:
        return []
    out = []
    now = time.time()
    for meta in glob.glob(os.path.join(path[:-6], "subagents", "agent-*.meta.json")):
        log = meta[:-10] + ".jsonl"
        try:
            mtime = os.path.getmtime(log)
            if now - mtime > SUBAGENT_WINDOW:
                continue
            with open(meta, encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        out.append({
            "id": os.path.basename(log)[6:-6],
            "name": str(m.get("name") or m.get("agentType") or "агент")[:60],
            "description": str(m.get("description") or "")[:140],
            "active": not m.get("finished") and now - mtime < 180,
            "at": mtime,
        })
    out.sort(key=lambda a: a["at"])
    return out[-8:]


def pid_sessions() -> dict[str, str]:
    """pid процесса -> sessionId, из реестра ~/.claude/sessions."""
    global _pid_cache
    ts, cached = _pid_cache
    if time.time() - ts < 5:
        return cached
    out = {}
    for p in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            out[str(d.get("pid"))] = str(d.get("sessionId"))
        except (OSError, json.JSONDecodeError):
            pass
    _pid_cache = (time.time(), out)
    return out


def resolve_talks(sessions: list[dict], raw: list[dict]) -> None:
    by_pid = pid_sessions()
    live = {s["sessionId"] for s in sessions}
    by_name: dict[str, str] = {}
    for r in raw:
        for key in (r.get("name"), r.get("id")):
            if key:
                by_name[str(key)] = r.get("sessionId")
    talks: dict[str, set] = {sid: set() for sid in live}
    now = time.time()
    for s in sessions:
        sid = s["sessionId"]
        for ts, addr, name in _links_cache.get(sid, []):
            try:
                age = now - datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if age > TALK_WINDOW:
                continue
            m = SOCK_RE.search(addr or "")
            peer = (by_pid.get(m.group(1)) if m else None) or by_name.get(addr) or by_name.get(name)
            if peer in live and peer != sid:
                talks[sid].add(peer)
                talks[peer].add(sid)
    for s in sessions:
        s["talks"] = sorted(talks[s["sessionId"]])


# ---------- журнал ----------

def transcript_path(sid: str) -> str | None:
    p = _path_cache.get(sid)
    if p and os.path.exists(p):
        return p
    hits = glob.glob(os.path.join(PROJECTS, "*", sid + ".jsonl"))
    if not hits:
        return None
    _path_cache[sid] = hits[0]
    return hits[0]


def tool_summary(name: str, inp: dict) -> str:
    if not isinstance(inp, dict):
        return name
    for key in ("description", "command", "file_path", "pattern", "query",
                "skill", "url", "prompt", "path"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            return f"{name}: {v.strip().splitlines()[0][:200]}"
    return name


def clean_user_text(text: str) -> str:
    m = CMD_NAME_RE.search(text)
    text = TAG_RE.sub("", text)
    text = CMD_NAME_RE.sub("", text).strip()
    if not text and m:
        return m.group(1).strip()
    return text


def read_feed(sid: str) -> list[dict]:
    if sid in _codex_paths:
        return (parse_codex(_codex_paths[sid]) or {}).get("items", [])
    path = transcript_path(sid)
    if not path:
        return []
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_mtime_ns, st.st_size)
    hit = _feed_cache.get(sid)
    if hit and hit[0] == key:
        return hit[1]
    with open(path, "rb") as f:
        if st.st_size > TAIL_BYTES:
            f.seek(st.st_size - TAIL_BYTES)
            f.readline()  # обрезанная строка
        data = f.read()
    items: list[dict] = []
    links: list[tuple] = []
    ctx = 0
    for line in data.splitlines():
        if b'"type":"user"' not in line and b'"type":"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        role = d.get("type")
        if role not in ("user", "assistant") or d.get("isSidechain"):
            continue
        ts = d.get("timestamp")
        content = (d.get("message") or {}).get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for b in content or []:              # сообщения между сессиями
            if not isinstance(b, dict):
                continue
            if role == "user" and b.get("type") == "text":
                for addr, name in PEER_IN_RE.findall(b.get("text") or ""):
                    links.append((ts, addr, name))
            elif role == "assistant" and b.get("type") == "tool_use" and b.get("name") == "SendMessage":
                to = (b.get("input") or {}).get("to")
                if isinstance(to, str):
                    links.append((ts, to, to))
        if role == "assistant":
            u = (d.get("message") or {}).get("usage") or {}
            used = sum(int(u.get(k) or 0) for k in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if used:
                ctx = used
        if d.get("isMeta"):
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                text = b.get("text") or ""
                if role == "user":
                    text = clean_user_text(text)
                if text.strip():
                    items.append({"role": role, "text": text.strip()[:4000], "ts": ts})
            elif b.get("type") == "tool_use" and role == "assistant":
                items.append({
                    "role": "tool",
                    "text": tool_summary(b.get("name") or "tool", b.get("input")),
                    "ts": ts,
                })
    items = items[-120:]
    _links_cache[sid] = links[-40:]
    _ctx_cache[sid] = ctx
    _feed_cache[sid] = (key, items)
    return items


# ---------- расход токенов ----------

# Цены API, $ за млн токенов: (ввод, чтение кеша, вывод). Запись в кеш стоит
# 1.25x ввода на 5 минут и 2x на час. Источник:
# https://platform.claude.com/docs/en/about-claude/pricing (сверено 2026-12-28).
PRICES = {
    "claude-fable-5-2": (8, 0.20, 40), "claude-mythos-5-2": (8, 0.20, 40),
    "claude-fable-5-1": (10, 0.25, 50), "claude-mythos-5-1": (10, 0.25, 50),
    "claude-fable-5": (10, 1, 50), "claude-mythos-5": (10, 1, 50),
    "claude-opus-5-6": (4, 0.20, 20), "claude-opus-5-5": (4, 0.20, 20),
    "claude-opus-5": (5, 0.50, 25), "claude-opus-4-8": (5, 0.50, 25),
    "claude-opus-4-7": (5, 0.50, 25), "claude-opus-4-6": (5, 0.50, 25),
    "claude-opus-4-5": (5, 0.50, 25),
    "claude-sonnet-5-6": (2, 0.10, 10), "claude-sonnet-5-5": (2, 0.10, 10),
    "claude-sonnet-5": (2, 0.20, 10), "claude-sonnet-4-6": (3, 0.30, 15),
    "claude-haiku-5-5": (0.10, 0.01, 0.50), "claude-haiku-4-5": (1, 0.10, 5),
}
HAIKU_55_LONG = (0.50, 0.05, 2.50)          # промпт длиннее 100 тыс. токенов
FAST_MODELS = ("claude-fable-5-2", "claude-mythos-5-2", "claude-opus-5-6",
               "claude-opus-5-5", "claude-opus-5")
_PRICE_KEYS = sorted(PRICES, key=len, reverse=True)
_usage_files: dict[str, tuple[tuple, dict]] = {}
_usage_cache: tuple[float, dict] = (0.0, {})
_usage_lock = threading.Lock()


def message_cost(model: str, u: dict) -> tuple[int, int, int, int, float, bool]:
    """(ввод, вывод, запись кеша, чтение кеша, $, цена известна)."""
    inp = u.get("input_tokens") or 0
    out = u.get("output_tokens") or 0
    cw = u.get("cache_creation_input_tokens") or 0
    cr = u.get("cache_read_input_tokens") or 0
    key = next((k for k in _PRICE_KEYS if model.startswith(k)), None)
    if not key:
        return inp, out, cw, cr, 0.0, False
    p_in, p_cr, p_out = PRICES[key]
    if key == "claude-haiku-5-5" and inp + cw + cr > 100_000:
        p_in, p_cr, p_out = HAIKU_55_LONG
    if u.get("speed") == "fast" and key in FAST_MODELS:
        p_in, p_cr, p_out = p_in * 2, p_cr * 2, p_out * 2
    split = u.get("cache_creation") or {}
    cw_1h = split.get("ephemeral_1h_input_tokens")
    cw_1h = cw if cw_1h is None and not split else (cw_1h or 0)
    cw_5m = max(cw - cw_1h, 0)
    usd = (inp * p_in + cw_5m * p_in * 1.25 + cw_1h * p_in * 2
           + cr * p_cr + out * p_out) / 1e6
    if u.get("inference_geo") == "us":
        usd *= 1.1
    return inp, out, cw, cr, usd, True


def scan_usage_file(path: str) -> dict:
    """id сообщения -> (время, ввод, вывод, запись кеша, чтение кеша, $, цена известна)."""
    out: dict[str, tuple] = {}
    try:
        f = open(path, "rb")
    except OSError:
        return out
    with f:
        for line in f:
            if b'"usage"' not in line or b'"type":"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
                m = d.get("message") or {}
                u = m.get("usage")
                model = m.get("model") or ""
                if not u or not m.get("id") or model.startswith("<"):
                    continue
                ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, AttributeError, TypeError):
                continue
            out[m["id"]] = (ts, *message_cost(model, u))   # последняя строка итоговая
    return out


def usage_summary() -> dict:
    global _usage_cache
    with _usage_lock:
        ts, cached = _usage_cache
        if cached and time.time() - ts < 60:
            return cached
        horizon = time.time() - 32 * 86400
        seen: dict[str, tuple] = {}
        alive = set()
        for path in glob.iglob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < horizon:
                continue
            alive.add(path)
            key = (st.st_mtime_ns, st.st_size)
            hit = _usage_files.get(path)
            if not hit or hit[0] != key:
                hit = (key, scan_usage_file(path))
                _usage_files[path] = hit
            seen.update(hit[1])
        for path in set(_usage_files) - alive:
            del _usage_files[path]
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        starts = {"day": midnight.timestamp(),
                  "week": (midnight - timedelta(days=6)).timestamp(),
                  "month": (midnight - timedelta(days=29)).timestamp()}
        res = {k: {"input": 0, "output": 0, "cacheWrite": 0, "cacheRead": 0,
                   "usd": 0.0, "unpriced": 0} for k in starts}
        for ts_m, inp, out, cw, cr, usd, priced in seen.values():
            for k, start in starts.items():
                if ts_m >= start:
                    r = res[k]
                    r["input"] += inp; r["output"] += out
                    r["cacheWrite"] += cw; r["cacheRead"] += cr
                    r["usd"] += usd
                    if not priced:
                        r["unpriced"] += inp + out + cw + cr
        for r in res.values():
            r["total"] = r["input"] + r["output"] + r["cacheWrite"] + r["cacheRead"]
            r["usd"] = round(r["usd"], 2)
        _usage_cache = (time.time(), res)
        return res


# ---------- подключение к терминалу ----------
#
# macOS:   iTerm2 через AppleScript (или tmux, если сессия запущена в нем).
# Linux:   tmux: переход к панели, ввод текста, Esc. Новые окна открываются в
#          найденном эмуляторе терминала или новым окном tmux.
# Windows: ввести текст в чужую консоль нельзя, поэтому сессии только читаются;
#          новые сессии открываются в новом окне консоли.

FOCUS_SCRIPT = '''
on run argv
  set targetTty to item 1 of argv
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if tty of s is targetTty then
            select w
            select t
            select s
            activate
            return "ok"
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return "notfound"
end run
'''

SEND_SCRIPT = '''
on run argv
  set targetTty to item 1 of argv
  set msg to item 2 of argv
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if tty of s is targetTty then
            tell s to write text msg newline NO
            delay 0.4
            tell s to write text (ASCII character 13) newline NO
            return "ok"
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return "notfound"
end run
'''

NEW_TERM_SCRIPT = '''
on run argv
  tell application "iTerm2"
    activate
    set w to (create window with default profile)
    tell current session of w to write text (item 1 of argv)
  end tell
  return "ok"
end run
'''

# Текст и Enter уходят двумя отдельными нажатиями: если послать их разом,
# интерфейс Claude Code считает это вставкой и не отправляет сообщение.
INTERRUPT_SCRIPT = SEND_SCRIPT.replace(
    "tell s to write text msg newline NO", "tell s to write text (ASCII character 27) newline NO").replace(
    "            delay 0.4\n            tell s to write text (ASCII character 13) newline NO\n", "")


def osa(script: str, *args: str) -> str:
    try:
        r = subprocess.run(["osascript", "-e", script, *args],
                           capture_output=True, text=True, timeout=15)
    except (subprocess.SubprocessError, OSError) as e:
        return f"error: {e}"
    return r.stdout.strip() if r.returncode == 0 else f"error: {r.stderr.strip()}"


def call(cmd: list[str]) -> str:
    """Запускает команду, возвращает "ok" или "error: ..."."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (subprocess.SubprocessError, OSError) as e:
        return f"error: {e}"
    return "ok" if r.returncode == 0 else f"error: {(r.stderr or r.stdout).strip()[:300]}"


NO_TERMINAL_HINT = (
    "На Windows офис не может вводить текст в окно чужой консоли, поэтому сессию можно "
    "только читать. Чтобы писать агентам, запускайте Claude Code в WSL внутри tmux."
    if IS_WIN else
    "Офис не нашел терминал этой сессии. Чтобы писать агенту и переходить к нему, "
    "запускайте сессию внутри tmux.")
_tmux_cache: tuple[float, dict] = (0.0, {})


def process_ttys(pids: list[str]) -> dict[str, str]:
    """pid -> устройство терминала (/dev/ttys009, /dev/pts/3). На Windows пусто."""
    pids = [p for p in pids if p.isdigit()]
    if IS_WIN or not pids:
        return {}
    out = {}
    for line in run(["ps", "-o", "pid=,tty=", "-p", ",".join(pids)]).splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] not in ("?", "??", "-"):
            out[parts[0]] = "/dev/" + parts[1]
    return out


def tmux_panes() -> dict[str, str]:
    """Устройство терминала -> id панели tmux."""
    global _tmux_cache
    ts, cached = _tmux_cache
    if time.time() - ts < 3:
        return cached
    out = {}
    if shutil.which("tmux"):
        for line in run(["tmux", "list-panes", "-a", "-F", "#{pane_tty}\t#{pane_id}"]).splitlines():
            tty, _, pane = line.partition("\t")
            if tty and pane:
                out[tty] = pane
    _tmux_cache = (time.time(), out)
    return out


def terminal_for(tty: str | None) -> tuple[str, str] | None:
    """Как добраться до терминала сессии: ("tmux", панель) или ("iterm", tty)."""
    if not tty:
        return None
    pane = tmux_panes().get(tty)
    if pane:
        return "tmux", pane
    return ("iterm", tty) if IS_MAC else None


def session_terminal(raw: dict) -> tuple[str, str] | None:
    pid = str(raw.get("pid") or "")
    return terminal_for(process_ttys([pid]).get(pid))


LINUX_TERMINALS = [("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]), ("konsole", ["-e"]),
                   ("xfce4-terminal", ["-x"]), ("kitty", []), ("alacritty", ["-e"]),
                   ("wezterm", ["start", "--"]), ("foot", []), ("xterm", ["-e"])]


def open_terminal(cwd: str, argv: list[str]) -> str:
    """Запускает команду в новом окне терминала."""
    try:
        if IS_MAC:
            return osa(NEW_TERM_SCRIPT, f"cd {shlex.quote(cwd)} && {shlex.join(argv)}")
        if IS_WIN:
            subprocess.Popen(argv, cwd=cwd, creationflags=subprocess.CREATE_NEW_CONSOLE)
            return "ok"
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            for name, flag in LINUX_TERMINALS:
                exe = shutil.which(name)
                if exe:
                    subprocess.Popen([exe, *flag, *argv], cwd=cwd, start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                    return "ok"
        if tmux_panes():                         # без графики: новое окно в работающем tmux
            # папку передаем внутри команды: значение -c tmux разбирает как свой формат
            return call(["tmux", "new-window", f"cd {shlex.quote(cwd)} && exec {shlex.join(argv)}"])
    except OSError as e:
        return f"error: {e}"
    return "noterm"


def explain(result: str) -> tuple[int, dict]:
    if result == "ok":
        return 200, {"ok": True}
    if result == "notfound":
        return 409, {"error": "Вкладка этой сессии не найдена в iTerm2."}
    if result == "noterm":
        return 409, {"error": "Не нашел, где открыть окно терминала: нет ни графического "
                              "терминала, ни работающего tmux."}
    hint = ("iTerm2 не ответил. Возможно, нужно разрешить управление iTerm2 в Настройки → "
            "Конфиденциальность → Автоматизация. " if IS_MAC else "Терминал не ответил. ")
    return 500, {"error": hint + result}


def focus(sid: str) -> tuple[int, dict]:
    raw = raw_session(sid)
    if not raw:
        return 404, {"error": "Сессия уже завершилась."}
    if raw.get("kind") == "background":
        bg = str(raw.get("id") or "")
        if not BG_ID_RE.match(bg):
            return 409, {"error": "У фоновой сессии нет короткого id."}
        cwd = raw.get("cwd") if os.path.isdir(str(raw.get("cwd"))) else os.path.expanduser("~")
        return explain(open_terminal(cwd, [CLAUDE, "attach", bg]))
    term = session_terminal(raw)
    if not term:
        return 409, {"error": NO_TERMINAL_HINT}
    if term[0] == "tmux":
        call(["tmux", "switch-client", "-t", term[1]])   # не сработает без подключенного клиента
        call(["tmux", "select-window", "-t", term[1]])
        return explain(call(["tmux", "select-pane", "-t", term[1]]))
    return explain(osa(FOCUS_SCRIPT, term[1]))


def send(sid: str, text: str) -> tuple[int, dict]:
    text = "".join(ch for ch in text if ch.isprintable() or ch.isspace())
    text = " ".join(text.split())
    if text.startswith("!"):
        return 400, {"error": "Сообщения с «!» в начале со страницы не отправляются: "
                              "это запуск команды в оболочке."}
    if not text:
        return 400, {"error": "Пустое сообщение."}
    if len(text) > 4000:
        return 400, {"error": "Слишком длинное сообщение."}
    raw = raw_session(sid)
    if not raw:
        return 404, {"error": "Сессия уже завершилась."}
    state = raw.get("state") or raw.get("status")
    if raw.get("kind") == "background" or state not in ("idle", "busy", "working"):
        return 409, {"error": "Сюда нельзя писать со страницы: откройте сессию в терминале."}
    term = session_terminal(raw)
    if not term:
        return 409, {"error": NO_TERMINAL_HINT}
    if term[0] == "tmux":
        result = call(["tmux", "send-keys", "-t", term[1], "-l", "--", text])
        if result == "ok":
            time.sleep(0.4)                      # иначе текст и Enter придут как одна вставка
            result = call(["tmux", "send-keys", "-t", term[1], "Enter"])
        return explain(result)
    return explain(osa(SEND_SCRIPT, term[1], text))


def interrupt(sid: str) -> tuple[int, dict]:
    """Esc в терминал сессии: прервать текущий ход."""
    raw = raw_session(sid)
    if not raw:
        return 404, {"error": "Сессия уже завершилась."}
    if raw.get("kind") == "background":
        return 409, {"error": "Фоновую сессию со страницы не прервать: откройте ее в терминале."}
    term = session_terminal(raw)
    if not term:
        return 409, {"error": NO_TERMINAL_HINT}
    if term[0] == "tmux":
        return explain(call(["tmux", "send-keys", "-t", term[1], "Escape"]))
    return explain(osa(INTERRUPT_SCRIPT, term[1], ""))


def new_session(cwd: str, mode: str, name: str, prompt: str) -> tuple[int, dict]:
    """Новая сессия: в фоне (claude --bg) или в новом окне терминала."""
    global _sessions_cache
    clean = lambda t, n: " ".join("".join(ch for ch in t if ch.isprintable() or ch.isspace()).split())[:n]
    name, prompt = clean(name, 80), clean(prompt, 4000)
    cwd = os.path.expanduser(cwd.strip())
    if not os.path.isabs(cwd) or not os.path.isdir(cwd):
        return 400, {"error": "Такой папки нет. Нужен полный путь к существующей папке."}
    if name.startswith("-") or prompt.startswith("-"):
        return 400, {"error": "Название и задача не могут начинаться с дефиса."}
    if IS_WIN and CLAUDE.lower().endswith((".cmd", ".bat")) and re.search(r'["%&|<>^!]', name + prompt):
        # аргументы .cmd-файла разбирает cmd.exe, эти знаки в них небезопасны
        return 400, {"error": "claude установлен как .cmd, поэтому в названии и задаче нельзя "
                              "использовать знаки \" % & | < > ^ !"}
    args = (["-n", name] if name else []) + ([prompt] if prompt else [])
    if mode == "bg":
        if not prompt:
            return 400, {"error": "Фоновой сессии нужна задача."}
        try:
            r = subprocess.run([CLAUDE, "--bg", *args], cwd=cwd, capture_output=True, text=True,
                               timeout=60, stdin=subprocess.DEVNULL)
        except (subprocess.SubprocessError, OSError) as e:
            return 500, {"error": f"Не удалось запустить: {e}"}
        out = (r.stdout + r.stderr).strip()
        if r.returncode != 0:
            return 500, {"error": out[-400:] or "claude --bg завершился с ошибкой."}
        result = (200, {"ok": True, "note": out[-200:]})
    elif mode == "term":
        result = explain(open_terminal(cwd, [CLAUDE, *args]))
    else:
        return 400, {"error": "Неизвестный способ запуска."}
    with _lock:
        _sessions_cache = (0.0, [])
    return result


# ---------- криокамера: закрытые сессии ----------

CRYO_DAYS = 30
CRYO_LIMIT = 80
CWD_RE = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')
_cryo_cache: dict[str, tuple[tuple, dict]] = {}


def cryo_entry(path: str, st: os.stat_result) -> dict | None:
    key = (st.st_mtime_ns, st.st_size)
    hit = _cryo_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(path, "rb") as f:
            head = f.read(200_000)
            if st.st_size > 500_000:
                f.seek(st.st_size - 300_000)
                f.readline()
                tail = f.read()
            else:
                tail = head + f.read()
    except OSError:
        return None
    title = prompt = ""
    for line in tail.splitlines():
        if b'"type":"ai-title"' in line or b'"type":"last-prompt"' in line:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            title = str(d.get("aiTitle") or title)
            prompt = str(d.get("lastPrompt") or prompt)
    m = CWD_RE.search(tail) or CWD_RE.search(head)
    try:
        cwd = json.loads(b'"' + m.group(1) + b'"') if m else ""
    except json.JSONDecodeError:
        cwd = ""
    name = " ".join((title or prompt).split())[:90]
    out = None
    if name and cwd:                             # пустые заготовки без разговора не показываем
        out = {"sessionId": os.path.basename(path)[:-6], "name": name, "cwd": cwd,
               "project": os.path.basename(cwd.rstrip("/\\")) or cwd,
               "lastAt": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat()}
    _cryo_cache[path] = (key, out)
    return out


def cryo_sessions() -> list[dict]:
    """Недавние закрытые сессии Claude Code: те, чьи журналы есть, а процесса уже нет."""
    live = {s["sessionId"] for s in list_sessions()}
    names = load_names()
    files = []
    horizon = time.time() - CRYO_DAYS * 86400
    for path in glob.iglob(os.path.join(PROJECTS, "*", "*.jsonl")):
        sid = os.path.basename(path)[:-6]
        if sid in live or not SID_RE.match(sid):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime >= horizon:
            files.append((st.st_mtime, path, st))
    files.sort(reverse=True)
    out = []
    for _, path, st in files:
        e = cryo_entry(path, st)
        if e:
            out.append({**e, "project": names["groups"].get(e["cwd"]) or e["project"]})
            if len(out) >= CRYO_LIMIT:
                break
    return out


def wake(sid: str) -> tuple[int, dict]:
    """Разбудить закрытую сессию: claude --resume в новом окне терминала."""
    global _sessions_cache
    if raw_session(sid):
        return 409, {"error": "Эта сессия уже запущена."}
    path = transcript_path(sid)
    if not path:
        return 404, {"error": "Журнал этой сессии не найден."}
    try:
        entry = cryo_entry(path, os.stat(path))
    except OSError:
        entry = None
    cwd = entry["cwd"] if entry else ""
    if not os.path.isdir(cwd):
        return 409, {"error": "Папки этой сессии больше нет: " + (cwd or "неизвестно")}
    result = explain(open_terminal(cwd, [CLAUDE, "--resume", sid]))
    with _lock:
        _sessions_cache = (0.0, [])
    return result


# ---------- играет ли музыка ----------

PLAYER_SCRIPT = '''
on run argv
  tell application (item 1 of argv)
    if (player state as string) is "playing" then return (artist of current track) & " – " & (name of current track)
  end tell
  return ""
end run
'''
_music_cache: tuple[float, dict] = (0.0, {"playing": False, "title": None})


def music_state() -> dict:
    """Играет ли сейчас музыка. Плеер не запускаем: спрашиваем только уже открытый."""
    global _music_cache
    ts, cached = _music_cache
    if time.time() - ts < 3:
        return cached
    state = {"playing": False, "title": None}
    if IS_MAC:
        for app in ("Spotify", "Music"):
            if run(["pgrep", "-x", app], timeout=3).strip():
                title = osa(PLAYER_SCRIPT, app)
                if title and not title.startswith("error:"):
                    state = {"playing": True, "title": title[:120]}
                    break
        if not state["playing"]:
            # любой другой звук (видео в браузере): системная отметка о выводе звука без микрофона
            for line in run(["pmset", "-g", "assertions"], timeout=3).splitlines():
                if "Resources:" in line and "audio-out" in line and "audio-in" not in line:
                    state["playing"] = True
    elif not IS_WIN:
        if shutil.which("playerctl"):
            if run(["playerctl", "status"], timeout=3).strip() == "Playing":
                title = run(["playerctl", "metadata", "--format", "{{artist}} – {{title}}"], timeout=3).strip()
                state = {"playing": True, "title": title[:120] or None}
        elif shutil.which("pactl"):
            state["playing"] = "Corked: no" in run(["pactl", "list", "sink-inputs"], timeout=3)
    _music_cache = (time.time(), state)
    return state


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "AgentOffice"
    timeout = 15                                   # не держим соединения, которые молчат

    def log_message(self, *a):  # тихо
        pass

    def reply(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def json(self, code: int, obj):
        self.reply(code, json.dumps(obj, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def body(self, limit: int = 20000) -> dict | None:
        """JSON из тела запроса; None, если длина или содержимое не в порядке."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= limit:
                return None
            d = json.loads(self.rfile.read(n) or b"{}")
            return d if isinstance(d, dict) else None
        except (ValueError, OSError):
            return None

    def host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def api_ok(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-Office-Token", ""), TOKEN)

    def do_GET(self):
        if not self.host_ok():
            return self.json(403, {"error": "bad host"})
        path = self.path.split("?")[0]
        if path == "/":
            with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                html = f.read()
            return self.reply(200, html.encode(), "text/html; charset=utf-8")
        if not path.startswith("/api/"):
            return self.json(404, {"error": "not found"})
        if not self.api_ok():
            return self.json(403, {"error": "bad token"})
        if path == "/api/sessions":
            return self.json(200, list_sessions())
        if path == "/api/usage":
            return self.json(200, usage_summary())
        if path == "/api/music":
            return self.json(200, music_state())
        if path == "/api/cryo":
            return self.json(200, cryo_sessions())
        m = re.match(r"^/api/sessions/([0-9a-f-]{36})/feed$", path)
        if m and SID_RE.match(m.group(1)):
            return self.json(200, read_feed(m.group(1))[-60:])
        self.json(404, {"error": "not found"})

    def do_POST(self):
        if not self.host_ok():
            return self.json(403, {"error": "forbidden"})
        body = self.body(2000 if self.path == "/api/boot" else 20000)
        if body is None:
            return self.json(400, {"error": "bad request body"})
        text = lambda key: str(body.get(key) or "")
        if self.path == "/api/boot":                # обмен одноразового кода на токен
            if redeem_boot_code(text("code")):
                return self.json(200, {"token": TOKEN})
            return self.json(403, {"error": "Ссылка уже использована или устарела."})
        if not self.api_ok():
            return self.json(403, {"error": "forbidden"})
        if self.path == "/api/names":
            return self.json(*set_name(text("type"), text("key"), text("name")))
        if self.path == "/api/sessions/new":
            return self.json(*new_session(text("cwd"), text("mode"), text("name"), text("prompt")))
        m = re.match(r"^/api/sessions/([0-9a-f-]{36})/(focus|send|interrupt|wake)$", self.path)
        if not m or not SID_RE.match(m.group(1)):
            return self.json(404, {"error": "not found"})
        sid, action = m.groups()
        if action == "focus":
            return self.json(*focus(sid))
        if action == "interrupt":
            return self.json(*interrupt(sid))
        if action == "wake":
            return self.json(*wake(sid))
        self.json(*send(sid, text("text")))


def find_app_browser() -> str | None:
    """Браузер на движке Chromium, который умеет открывать страницу отдельным окном (--app)."""
    if IS_MAC:
        paths = [f"/Applications/{n}.app/Contents/MacOS/{n}" for n in
                 ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium")]
    elif IS_WIN:
        roots = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")]
        paths = [os.path.join(r, sub) for r in roots if r for sub in
                 (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")]
    else:
        paths = []
    for p in paths:
        if os.path.isfile(p):
            return p
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "microsoft-edge", "brave-browser", "msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def main():
    ap = argparse.ArgumentParser(description="Офис агентов Claude Code")
    ap.add_argument("--port", type=int, default=int(os.environ.get("AGENT_OFFICE_PORT", 7717)))
    ap.add_argument("--open", action="store_true", help="открыть страницу в браузере")
    ap.add_argument("--window", action="store_true",
                    help="открыть офис отдельным окном (Chrome, Edge или Chromium в режиме приложения)")
    ap.add_argument("--exit-with-parent", action="store_true",
                    help="завершиться, когда исчезнет запустивший процесс (для приложения)")
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    # Токен уходит только тому, кто запустил сервер: во фрагменте ссылки,
    # который браузер на сервер не отправляет.
    url = f"http://127.0.0.1:{srv.server_address[1]}/#{TOKEN}"
    print(f"Офис агентов: {url}", flush=True)
    base = url.split("#")[0]
    if args.window:
        browser = find_app_browser()
        if browser:
            subprocess.Popen([browser, f"--app={launch_page(base)}", "--window-size=1320,860"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            print("Не нашел Chrome, Edge или Chromium: открываю в обычном браузере.", flush=True)
            webbrowser.open(launch_page(base))
    elif args.open:
        webbrowser.open(launch_page(base))
    if args.exit_with_parent:
        parent = os.getppid()

        def watch():
            while os.getppid() == parent:
                time.sleep(2)
            os._exit(0)

        threading.Thread(target=watch, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
