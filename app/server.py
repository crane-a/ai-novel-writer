# -*- coding: utf-8 -*-
"""HTTP 服务：标准库 ThreadingHTTPServer，SSE 流式对话 + REST API。"""
import json
import os
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import agent, memory, store
from .agent import AgentError
from .config import (CONFIG_PATH, context_cfg, default_provider_name,
                     load_config, save_config)
from .llm import LLMError, chat_once

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def _json(obj, code=200):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return code, "application/json; charset=utf-8", body


def _err(msg, code=400):
    return _json({"error": str(msg)}, code)


def _mask_providers():
    cfg = load_config(force=True)
    out = {}
    for name, p in cfg.get("providers", {}).items():
        q = dict(p)
        key = q.get("api_key") or ""
        q["api_key"] = (key[:6] + "…" + key[-4:]) if len(key) > 12 else ("已设置" if key else "")
        q["has_key"] = bool(key)
        out[name] = q
    return out


class Api:
    """路由处理器：handle(method, path, query, body) -> (code, ctype, bytes)"""

    # ---------------- state
    def get_state(self, q, b):
        projects = store.list_projects()
        cfg = load_config(force=True)
        return _json({
            "projects": projects,
            "providers": _mask_providers(),
            "default_provider": default_provider_name(),
            "context": context_cfg(),
            "config_path": CONFIG_PATH,
        })

    # ---------------- projects
    def create_project(self, q, b):
        name = (b.get("name") or "").strip() or "未命名小说"
        p = store.create_project(name)
        return _json({"project": p})

    def get_project(self, q, b, pid):
        try:
            p = store.get_project(pid)
        except KeyError as e:
            return _err(e, 404)
        return _json({
            "project": p,
            "sessions": store.list_sessions(pid),
            "entities": store.load_entities(pid),
        })

    def update_project(self, q, b, pid):
        try:
            p = store.update_project(pid, b)
        except KeyError as e:
            return _err(e, 404)
        return _json({"project": p})

    def delete_project(self, q, b, pid):
        store.delete_project(pid)
        return _json({"ok": True})

    # ---------------- sessions
    def create_session(self, q, b, pid):
        s = store.create_session(pid, (b.get("title") or "").strip() or "新对话")
        return _json({"session": s})

    def get_session(self, q, b, pid, sid):
        try:
            s = store.get_session(pid, sid)
        except KeyError as e:
            return _err(e, 404)
        return _json({"session": s, "entities": store.load_entities(pid)})

    def delete_session(self, q, b, pid, sid):
        store.delete_session(pid, sid)
        return _json({"ok": True})

    def update_session(self, q, b, pid, sid):
        lock = store.session_lock(pid, sid)
        with lock:
            try:
                s = store.get_session(pid, sid)
            except KeyError as e:
                return _err(e, 404)
            if "summary" in b:
                s["summary"] = str(b["summary"])
            if "title" in b and b["title"]:
                s["title"] = str(b["title"])[:60]
            if "messages" in b and isinstance(b["messages"], list):
                s["messages"] = b["messages"]
            if "covered" in b:
                s["covered"] = int(b["covered"])
            store.save_session(pid, s)
        return _json({"ok": True})

    # ---------------- entities
    def update_entities(self, q, b, pid):
        """手动增删改实体：{op:add|update|delete, entity:{...}} 或 {entities:[...]}"""
        if isinstance(b.get("entities"), list):
            store.save_entities(pid, b["entities"])
            return _json({"ok": True, "entities": store.load_entities(pid)})
        op = b.get("op")
        ent = b.get("entity") or {}
        entities = store.load_entities(pid)
        if op == "delete":
            entities = [e for e in entities if e["id"] != ent.get("id")]
        else:
            entities, _, _ = memory.merge_updates(entities, [ent])
        store.save_entities(pid, entities)
        return _json({"ok": True, "entities": entities})

    # ---------------- 手动触发记忆整理
    def run_maintenance(self, q, b, pid, sid):
        """立即执行：增量摘要 + 对最近一轮对话补抽记忆。"""
        project = store.get_project(pid)
        provider_name = b.get("provider") or default_provider_name()
        provider = agent._provider_or_raise(provider_name)
        session = store.get_session(pid, sid)
        msgs = session.get("messages", [])
        result = {"summary": False, "extract": {"created": 0, "facts": 0}}

        if session.get("covered", 0) < len(msgs):
            window_start = len(msgs)  # 全部并入摘要
            try:
                agent.ensure_summary(session, project, provider, window_start,
                                     status_cb=lambda s: None)
                store.save_session(pid, session)
                result["summary"] = True
            except (LLMError, AgentError) as e:
                result["summary_error"] = str(e)

        # 补抽最近一轮
        last_user = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
        last_asst = next((m["content"] for m in reversed(msgs) if m["role"] == "assistant"), "")
        if last_user and last_asst:
            try:
                result["extract"] = agent.extract_memory(project, session, provider,
                                                         last_user, last_asst)
                session["pending_extract"] = False
                store.save_session(pid, session)
            except (LLMError, AgentError) as e:
                result["extract_error"] = str(e)
        return _json(result)

    # ---------------- config
    def update_config(self, q, b):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if "default_provider" in b:
            raw["default_provider"] = b["default_provider"]
        if "context" in b and isinstance(b["context"], dict):
            raw.setdefault("context", {}).update(b["context"])
        if "providers" in b and isinstance(b["providers"], dict):
            for name, p in b["providers"].items():
                cur = raw.setdefault("providers", {}).setdefault(name, {})
                for k, v in p.items():
                    if k == "api_key" and (v is None or str(v).endswith("…") or v == "已设置"):
                        continue  # 掩码值不回写
                    if v == "" and k == "api_key":
                        continue
                    cur[k] = v
        save_config(raw)
        load_config(force=True)
        return _json({"ok": True, "providers": _mask_providers()})

    def test_provider(self, q, b):
        name = b.get("provider") or default_provider_name()
        try:
            p = agent._provider_or_raise(name)
            text = chat_once(p, [{"role": "user", "content": "只回复两个字：正常"}],
                             max_tokens=16, purpose="test")
            return _json({"ok": True, "reply": text.strip()[:80]})
        except (LLMError, AgentError, KeyError) as e:
            return _json({"ok": False, "error": str(e)})

    # ---------------- export
    def export_session(self, q, b, pid, sid):
        try:
            p = store.get_project(pid)
            s = store.get_session(pid, sid)
        except KeyError as e:
            return _err(e, 404)
        lines = [f"# {p['name']} · {s.get('title','')}", ""]
        if s.get("summary"):
            lines += ["## 记忆摘要", s["summary"], ""]
        for m in s.get("messages", []):
            who = "作者" if m["role"] == "user" else "助手"
            lines += [f"**{who}**：", m["content"], ""]
        body = "\n".join(lines).encode("utf-8")
        fname = urllib.parse.quote(f"{p['name']}-{s.get('title','对话')}.md")
        return 200, "text/markdown; charset=utf-8", body, \
            {"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"}

    # ---------------- 静态文件
    def static(self, path):
        if path == "/":
            path = "/index.html"
        fp = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not fp.startswith(os.path.normpath(STATIC_DIR)):
            return _err("forbidden", 403)
        if not os.path.isfile(fp):
            return _err("not found", 404)
        ctype = "text/plain; charset=utf-8"
        low = fp.lower()
        if low.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif low.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif low.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif low.endswith(".svg"):
            ctype = "image/svg+xml"
        with open(fp, "rb") as f:
            return 200, ctype, f.read()


API = Api()

# 路由表：(method, regex, handler_name, 参数组)
ROUTES = [
    ("GET",    r"^/api/state$", "get_state", ()),
    ("POST",   r"^/api/projects$", "create_project", ()),
    ("GET",    r"^/api/projects/(?P<pid>[\w-]+)$", "get_project", ("pid",)),
    ("PUT",    r"^/api/projects/(?P<pid>[\w-]+)$", "update_project", ("pid",)),
    ("DELETE", r"^/api/projects/(?P<pid>[\w-]+)$", "delete_project", ("pid",)),
    ("POST",   r"^/api/projects/(?P<pid>[\w-]+)/sessions$", "create_session", ("pid",)),
    ("GET",    r"^/api/projects/(?P<pid>[\w-]+)/sessions/(?P<sid>[\w-]+)$", "get_session", ("pid", "sid")),
    ("PUT",    r"^/api/projects/(?P<pid>[\w-]+)/sessions/(?P<sid>[\w-]+)$", "update_session", ("pid", "sid")),
    ("DELETE", r"^/api/projects/(?P<pid>[\w-]+)/sessions/(?P<sid>[\w-]+)$", "delete_session", ("pid", "sid")),
    ("POST",   r"^/api/projects/(?P<pid>[\w-]+)/sessions/(?P<sid>[\w-]+)/maintenance$", "run_maintenance", ("pid", "sid")),
    ("POST",   r"^/api/projects/(?P<pid>[\w-]+)/entities$", "update_entities", ("pid",)),
    ("GET",    r"^/api/projects/(?P<pid>[\w-]+)/export/(?P<sid>[\w-]+)$", "export_session", ("pid", "sid")),
    ("PUT",    r"^/api/config$", "update_config", ()),
    ("POST",   r"^/api/providers/test$", "test_provider", ()),
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "NovelWriter/1.0"

    def log_message(self, fmt, *args):
        if "/api/chat" in (args[0] if args else ""):
            return  # 静默聊天轮询噪音
        super().log_message(fmt, *args)

    def handle_error(self, request, client_address):
        """忽略浏览器断开连接等常见噪音。"""
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    # -------- 基础
    def _send(self, code, ctype, body: bytes, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _route(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        body = self._read_body() if method in ("POST", "PUT", "DELETE") else {}

        # 聊天走 SSE
        if method == "POST" and path == "/api/chat":
            return self._handle_chat(body)

        for m, pattern, name, argnames in ROUTES:
            if m != method:
                continue
            match = re.match(pattern, path)
            if match:
                fn = getattr(API, name)
                kwargs = {k: match.group(k) for k in argnames}
                try:
                    result = fn(query, body, **kwargs)
                except (AgentError, LLMError) as e:
                    result = _err(str(e), 400)
                except KeyError as e:
                    result = _err(str(e), 404)
                except Exception as e:  # noqa: BLE001
                    result = _err(f"服务器错误: {e}", 500)
                if len(result) == 4:
                    code, ctype, b, extra = result
                    self._send(code, ctype, b, extra)
                else:
                    code, ctype, b = result
                    self._send(code, ctype, b)
                return True

        if method == "GET":
            result = API.static(path)
            code, ctype, b = result
            self._send(code, ctype, b)
            return True

        self._send(*_err("not found", 404))
        return True

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # -------- SSE 聊天
    def _handle_chat(self, body):
        pid = body.get("pid") or ""
        sid = body.get("sid") or ""
        text = (body.get("text") or "").strip()
        provider = body.get("provider") or ""
        mode = body.get("mode") or "chat"
        if not pid or not sid or not text:
            self._send(*_err("缺少 pid/sid/text"))
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        done = threading.Event()

        def emit(obj):
            if done.is_set():
                return
            try:
                data = json.dumps(obj, ensure_ascii=False)
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                done.set()

        def on_status(s):
            emit({"type": "status", "text": s})

        def on_item(item):
            if item is None:
                emit({"type": "end"})
                done.set()
                return
            emit(item)

        def on_error(msg):
            emit({"type": "error", "message": msg})
            done.set()

        try:
            worker = agent.run_chat_in_thread(pid, sid, text, provider, mode,
                                              on_status, on_item, on_error)
            worker.join()  # 等待对话流水线全部结束（含摘要与记忆抽取）
            if not done.is_set():
                emit({"type": "end"})
        except (BrokenPipeError, ConnectionResetError, OSError):
            done.set()


def main():
    cfg = load_config(force=True)
    host = cfg["server"].get("host", "127.0.0.1")
    port = int(cfg["server"].get("port", 8765))
    os.makedirs(store.DATA_DIR, exist_ok=True)

    # 首次启动自动建一个示例项目
    if not store.list_projects():
        p = store.create_project("我的小说")
        store.create_session(p["id"])

    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"小说写作框架已启动: http://{host}:{port}")
    print(f"配置文件: {CONFIG_PATH}")
    print("按 Ctrl+C 停止")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
