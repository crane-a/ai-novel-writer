# -*- coding: utf-8 -*-
"""数据持久化：项目 / 会话（消息、摘要）/ 实体记忆。全部为 JSON 文件，原子写入。"""
import json
import os
import threading
import time
import uuid

from .config import DATA_DIR

_locks = {}
_locks_guard = threading.Lock()

PROJECTS_DIR = os.path.join(DATA_DIR, "projects")


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        if key not in _locks:
            _locks[key] = threading.Lock()
        return _locks[key]


def _atomic_write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


# ------------------------------------------------------------------ 项目
def project_dir(pid: str) -> str:
    return os.path.join(PROJECTS_DIR, pid)


def list_projects() -> list:
    if not os.path.isdir(PROJECTS_DIR):
        return []
    out = []
    for name in os.listdir(PROJECTS_DIR):
        p = _read(os.path.join(PROJECTS_DIR, name, "project.json"), None)
        if p:
            out.append(p)
    out.sort(key=lambda p: p.get("created_at", 0), reverse=True)
    return out


def get_project(pid: str) -> dict:
    p = _read(os.path.join(project_dir(pid), "project.json"), None)
    if not p:
        raise KeyError(f"项目不存在: {pid}")
    return p


DEFAULT_SETTINGS = {
    "genre": "",        # 题材
    "style": "",        # 文风
    "pov": "",          # 视角/人称
    "world_rules": "",  # 世界观硬规则
    "outline": "",      # 大纲 / 当前进度
    "extra": "",        # 其他要求
}


def create_project(name: str) -> dict:
    pid = _new_id("p")
    now = int(time.time())
    project = {
        "id": pid,
        "name": name or "未命名小说",
        "created_at": now,
        "updated_at": now,
        "settings": dict(DEFAULT_SETTINGS),
    }
    _atomic_write(os.path.join(project_dir(pid), "project.json"), project)
    return project


def update_project(pid: str, patch: dict) -> dict:
    with _lock_for("proj_" + pid):
        p = get_project(pid)
        if "name" in patch and patch["name"]:
            p["name"] = patch["name"]
        if isinstance(patch.get("settings"), dict):
            p["settings"].update(patch["settings"])
        p["updated_at"] = int(time.time())
        _atomic_write(os.path.join(project_dir(pid), "project.json"), p)
        return p


def delete_project(pid: str) -> None:
    import shutil
    with _lock_for("proj_" + pid):
        shutil.rmtree(project_dir(pid), ignore_errors=True)


# ------------------------------------------------------------------ 会话
def _session_path(pid: str, sid: str) -> str:
    return os.path.join(project_dir(pid), "sessions", sid + ".json")


def list_sessions(pid: str) -> list:
    sdir = os.path.join(project_dir(pid), "sessions")
    if not os.path.isdir(sdir):
        return []
    out = []
    for name in os.listdir(sdir):
        if not name.endswith(".json"):
            continue
        s = _read(os.path.join(sdir, name), None)
        if s:
            out.append({
                "id": s["id"],
                "title": s.get("title", "未命名对话"),
                "created_at": s.get("created_at", 0),
                "updated_at": s.get("updated_at", 0),
                "count": len(s.get("messages", [])),
            })
    out.sort(key=lambda s: s["updated_at"], reverse=True)
    return out


def create_session(pid: str, title: str = "新对话") -> dict:
    sid = _new_id("s")
    now = int(time.time())
    session = {
        "id": sid,
        "project_id": pid,
        "title": title,
        "created_at": now,
        "updated_at": now,
        "messages": [],
        "summary": "",
        "covered": 0,       # 已被 summary 覆盖的消息数
        "pending_extract": False,
    }
    _atomic_write(_session_path(pid, sid), session)
    return session


def get_session(pid: str, sid: str) -> dict:
    s = _read(_session_path(pid, sid), None)
    if not s:
        raise KeyError(f"会话不存在: {sid}")
    s.setdefault("summary", "")
    s.setdefault("covered", 0)
    s.setdefault("pending_extract", False)
    return s


def save_session(pid: str, session: dict) -> None:
    session["updated_at"] = int(time.time())
    _atomic_write(_session_path(pid, sid_of(session)), session)


def sid_of(session: dict) -> str:
    return session["id"]


def delete_session(pid: str, sid: str) -> None:
    with _lock_for(f"sess_{pid}_{sid}"):
        try:
            os.remove(_session_path(pid, sid))
        except FileNotFoundError:
            pass


def session_lock(pid: str, sid: str) -> threading.Lock:
    return _lock_for(f"sess_{pid}_{sid}")


# ------------------------------------------------------------------ 实体记忆
def _entities_path(pid: str) -> str:
    return os.path.join(project_dir(pid), "entities.json")


def load_entities(pid: str) -> list:
    data = _read(_entities_path(pid), {"entities": []})
    return data.get("entities", [])


def save_entities(pid: str, entities: list) -> None:
    _atomic_write(_entities_path(pid), {"entities": entities})
