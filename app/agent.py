# -*- coding: utf-8 -*-
"""对话编排：组装上下文 → 流式回复 → 自动摘要 → 自动抽取实体记忆。

上下文策略（不遗忘的关键）:
  1. system = 作品设定 + 实体卡（核心实体常驻 + 语境检索）+ 记忆摘要
  2. 近期消息按 token 预算开窗；被挤出窗口且未被摘要覆盖的消息 → 触发增量摘要
  3. 每轮回复后，后台/同步抽取本轮新事实，合并进实体表（去重限量）
"""
import threading
import traceback

from . import memory, store
from .config import context_cfg, get_provider
from .llm import LLMError, chat_once, stream_chat


class AgentError(Exception):
    pass


def _provider_or_raise(name: str) -> dict:
    try:
        p = get_provider(name)
    except KeyError as e:
        raise AgentError(str(e)) from e
    if (p.get("type") or "openai") != "mock" and not (p.get("api_key") or "").strip() \
            and "ollama" not in (p.get("base_url") or ""):
        raise AgentError(
            f"模型服务「{p.get('label', name)}」未配置 API Key。"
            f"请在 config.json 中填写，或设置对应环境变量后重启。"
        )
    return p


def ensure_summary(session: dict, project: dict, provider: dict, window_start: int,
                   status_cb=None) -> None:
    """把窗口挤出的历史消息增量压缩进记忆摘要。"""
    ctx = context_cfg()
    if not ctx.get("auto_summarize", True):
        return
    pending = memory.uncovered_messages(session, window_start)
    if not pending:
        return
    if status_cb:
        status_cb("正在整理历史摘要…")
    max_chars = int(ctx.get("summary_max_chars", 2000))
    msgs = memory.build_summarize_messages(session.get("summary", ""), pending, max_chars)
    try:
        raw = chat_once(provider, msgs, temperature=0.2, max_tokens=1500, purpose="summarize")
    except LLMError:
        # 摘要失败不阻断对话：直接把窗口起点记为 covered 前先不推进，留待下次重试
        raise
    data = memory.parse_json_object(raw)
    new_summary = (data.get("summary") or "").strip()
    if not new_summary:
        new_summary = session.get("summary", "")
    # 超长时截断保留最新部分
    if len(new_summary) > max_chars * 1.5:
        new_summary = new_summary[-int(max_chars * 1.5):]
    session["summary"] = new_summary
    session["covered"] = window_start


def extract_memory(project: dict, session: dict, provider: dict,
                   user_text: str, assistant_text: str) -> dict:
    """抽取本轮对话中的新事实并合并进实体表。"""
    ctx = context_cfg()
    if not ctx.get("auto_extract", True):
        return {"created": 0, "facts": 0}
    entities = store.load_entities(project["id"])
    msgs = memory.build_extract_messages(project, entities, user_text, assistant_text)
    raw = chat_once(provider, msgs, temperature=0.0, max_tokens=2000, purpose="extract")
    data = memory.parse_json_object(raw)
    updates = data.get("updates") or []
    if not isinstance(updates, list):
        updates = []
    entities, created, facts = memory.merge_updates(entities, updates)
    store.save_entities(project["id"], entities)
    return {"created": created, "facts": facts}


def chat_stream(pid: str, sid: str, user_text: str, provider_name: str,
                mode: str = "chat", status_cb=None):
    """生成器：逐块产出助手回复文本；结束后做摘要与记忆抽取。
    抛出 AgentError/LLMError 表示失败。"""
    project = store.get_project(pid)
    provider = _provider_or_raise(provider_name)
    session = store.get_session(pid, sid)
    ctx = context_cfg()

    # 1. 记录用户消息
    if not session["messages"] and session.get("title") in ("", "新对话"):
        session["title"] = user_text.strip()[:24] or "新对话"
    session["messages"].append({"role": "user", "content": user_text})

    # 2. 组装上下文
    if status_cb:
        status_cb("正在回忆设定…")
    entities = store.load_entities(pid)
    recent = [m["content"] for m in session["messages"][-6:]]
    picked = memory.retrieve_entities(entities, user_text, extra_recent=recent)
    system_prompt = memory.build_system_prompt(project, picked, session.get("summary", ""), mode)
    msgs, window_start = memory.build_messages(session, project, system_prompt, user_text, picked)

    # 3. 被挤出窗口的消息先做增量摘要（失败则退化：不带摘要直接发，不阻断）
    try:
        ensure_summary(session, project, provider, window_start, status_cb)
    except LLMError:
        session["covered"] = max(0, window_start)  # 下次再试；本轮退回重新开窗
        msgs, window_start = memory.build_messages(session, project, system_prompt, user_text, picked)

    # 4. 流式回复
    if status_cb:
        status_cb("正在创作…")
    assistant_parts = []
    try:
        for chunk in stream_chat(provider, msgs, purpose="chat"):
            assistant_parts.append(chunk)
            yield {"type": "delta", "text": chunk}
    except LLMError as e:
        # 已有部分输出也保留
        if assistant_parts:
            partial = "".join(assistant_parts)
            session["messages"].append({"role": "assistant", "content": partial})
            store.save_session(pid, session)
        raise AgentError(str(e)) from e

    assistant_text = "".join(assistant_parts)
    if not assistant_text.strip():
        assistant_text = "（模型返回为空，请检查模型配置。）"
    session["messages"].append({"role": "assistant", "content": assistant_text})
    session["pending_extract"] = True
    store.save_session(pid, session)

    # 5. 自动抽取记忆（同步做，失败不影响已保存的对话）
    extract_info = {"created": 0, "facts": 0}
    if ctx.get("auto_extract", True):
        if status_cb:
            status_cb("正在更新长期记忆…")
        try:
            extract_info = extract_memory(project, session, provider, user_text, assistant_text)
            session["pending_extract"] = False
        except Exception:
            session["pending_extract"] = True  # 留待下轮重试
        store.save_session(pid, session)

    yield {
        "type": "done",
        "title": session.get("title", ""),
        "extract": extract_info,
        "summary_len": len(session.get("summary", "")),
        "entity_count": len(store.load_entities(pid)),
        "window_start": window_start,
        "covered": session.get("covered", 0),
        "history_len": len(session["messages"]),
    }


def run_chat_in_thread(pid: str, sid: str, user_text: str, provider_name: str,
                       mode: str, on_status, on_item, on_error):
    """在线程里跑 chat_stream，把事件回调出去（供 SSE 用）。"""
    def worker():
        try:
            gen = chat_stream(pid, sid, user_text, provider_name, mode, status_cb=on_status)
            for item in gen:
                on_item(item)
            on_item(None)  # 结束信号
        except (AgentError, LLMError, KeyError) as e:
            on_error(str(e))
        except Exception:
            on_error("内部错误：" + traceback.format_exc(limit=3))
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t
