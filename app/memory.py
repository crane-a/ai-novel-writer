# -*- coding: utf-8 -*-
"""记忆核心：实体（人物/地点/势力/物品/规则/情节）的存储、合并、检索，
以及上下文组装（系统提示 + 摘要 + 实体卡 + 近期消息窗口）。"""
import json
import re
import time

from . import store
from .config import context_cfg

ENTITY_TYPES = {
    "character": "人物",
    "location": "地点",
    "faction": "势力",
    "item": "物品",
    "rule": "规则",
    "plot": "情节",
}

MAX_FACTS_PER_ENTITY = 40
MAX_ENTITIES = 600

_CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def est_tokens(text: str) -> int:
    """粗略 token 估算：CJK 字符按 1，其余按 4 字符 1 token。"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    return int(cjk + (len(text) - cjk) / 4)


# ------------------------------------------------------------------ 实体 CRUD
def _norm(name: str) -> str:
    return (name or "").strip().lower()


def find_entity(entities: list, name: str, aliases=None) -> dict:
    key = _norm(name)
    alias_keys = {_norm(a) for a in (aliases or []) if a}
    for e in entities:
        if _norm(e["name"]) == key:
            return e
        if key and key in {_norm(a) for a in e.get("aliases", [])}:
            return e
        if alias_keys and alias_keys & {_norm(e["name"])} | alias_keys & {_norm(a) for a in e.get("aliases", [])}:
            return e
    return None


def merge_updates(entities: list, updates: list) -> tuple:
    """把 LLM 抽取的更新合并进实体表。返回 (entities, created, facts_added)。"""
    created = 0
    facts_added = 0
    for u in updates or []:
        if not isinstance(u, dict):
            continue
        etype = u.get("type") if u.get("type") in ENTITY_TYPES else "character"
        name = (u.get("name") or "").strip()
        if not name:
            continue
        ent = find_entity(entities, name, u.get("aliases"))
        if ent is None:
            if len(entities) >= MAX_ENTITIES:
                continue
            ent = {
                "id": store._new_id("e"),
                "type": etype,
                "name": name,
                "aliases": [],
                "core": bool(u.get("core")),
                "summary": "",
                "facts": [],
                "created_at": int(time.time()),
                "updated_at": int(time.time()),
            }
            entities.append(ent)
            created += 1
        # 合并别名
        for a in u.get("aliases") or []:
            a = (a or "").strip()
            if a and a != ent["name"] and a not in ent["aliases"]:
                ent["aliases"].append(a)
        if u.get("core"):
            ent["core"] = True
        if u.get("summary"):
            ent["summary"] = str(u["summary"]).strip()[:500]
        if not u.get("summary") and not ent.get("summary"):
            ent["summary"] = str(u.get("summary") or "").strip()
        # 合并事实（去重、限量）
        existing = {f.strip().lower() for f in ent.get("facts", [])}
        for fact in u.get("facts") or []:
            fact = str(fact).strip()
            if not fact or fact.lower() in existing:
                continue
            if len(ent["facts"]) >= MAX_FACTS_PER_ENTITY:
                ent["facts"].pop(0)
            ent["facts"].append(fact[:300])
            existing.add(fact.lower())
            facts_added += 1
        ent["updated_at"] = int(time.time())
    return entities, created, facts_added


# ------------------------------------------------------------------ 检索
def _score_entity(ent: dict, probe: str) -> int:
    if not probe:
        return 0
    score = 0
    for token in [ent["name"]] + ent.get("aliases", []):
        if token and token in probe:
            score += 3 + probe.count(token)
    return score


def retrieve_entities(entities: list, probe: str, extra_recent: list = None) -> list:
    """返回应注入上下文的实体列表：核心实体 + 与当前语境相关的实体。"""
    if not entities:
        return []
    ctx = context_cfg()
    k = int(ctx.get("retrieve_entities", 8))
    recent_text = probe + " " + " ".join(extra_recent or [])

    scored = []
    for e in entities:
        s = _score_entity(e, probe) * 2 + _score_entity(e, recent_text)
        # 近期更新的实体加权
        if e.get("updated_at", 0) > time.time() - 3 * 86400:
            s += 1
        if e.get("core"):
            s += 1
        scored.append((s, e))
    scored.sort(key=lambda x: (-x[0], -x[1].get("updated_at", 0)))

    picked = [e for s, e in scored if e.get("core")]
    core_count = len(picked)
    for s, e in scored:
        if e in picked:
            continue
        if s > 0:
            picked.append(e)
        if len(picked) >= k + core_count:
            break
    # 保序：核心在前（数量上限已在上面的循环中控制为 k + 核心数）
    picked.sort(key=lambda e: (0 if e.get("core") else 1, -e.get("updated_at", 0)))
    return picked


def render_entity_card(e: dict) -> str:
    etype = ENTITY_TYPES.get(e.get("type"), "设定")
    head = f"【{etype}】{e['name']}"
    if e.get("aliases"):
        head += f"（别名：{'、'.join(e['aliases'][:5])}）"
    if e.get("core"):
        head += " ★核心"
    lines = [head]
    if e.get("summary"):
        lines.append(f"概述：{e['summary']}")
    for f in e.get("facts", [])[-12:]:
        lines.append(f"- {f}")
    return "\n".join(lines)


# ------------------------------------------------------------------ 提示词
def build_system_prompt(project: dict, entities: list, summary: str, mode: str) -> str:
    s = project.get("settings", {})
    parts = []
    parts.append(
        "你是长篇小说的创作引擎兼写作伙伴，与作者长期协作。"
        "你拥有跨对话的长期记忆：下方的「设定」「人物与设定卡」「记忆摘要」都是已确定的既定事实，"
        "必须始终遵守，绝不能遗忘、改写或与之矛盾。"
    )

    info = []
    if s.get("genre"):
        info.append(f"题材：{s['genre']}")
    if s.get("style"):
        info.append(f"文风：{s['style']}")
    if s.get("pov"):
        info.append(f"视角/人称：{s['pov']}")
    if info:
        parts.append("# 作品设定\n" + "\n".join(info))

    if s.get("world_rules"):
        parts.append("# 世界观硬规则（不可违背）\n" + s["world_rules"].strip())
    if s.get("outline"):
        parts.append("# 大纲与当前进度\n" + s["outline"].strip())
    if s.get("extra"):
        parts.append("# 其他要求\n" + s["extra"].strip())

    if entities:
        cards = "\n\n".join(render_entity_card(e) for e in entities)
        parts.append("# 人物与设定卡（长期记忆，视为事实）\n" + cards)

    if summary.strip():
        parts.append("# 记忆摘要（更早对话的压缩记录，视为事实）\n" + summary.strip())

    rules = [
        "- 人物的性格、能力、关系、状态必须与设定卡和摘要保持一致，任何回复都不得与其冲突。",
        "- 设定卡/摘要中没有的信息，按最合理推断延续，不要凭空发明与已有设定矛盾的内容。",
        "- 若信息不足以判断，先给出最可能的延续，并用一句话说明你的假设。",
        "- 不要复述设定卡，直接进入对话或创作。",
    ]
    if mode == "write":
        rules += [
            "- 当前为【续写模式】：只输出小说正文本身，不要输出解释、点评或标题之外的元讨论。",
            "- 严格贴合既定文风与视角，承接上文直接续写。",
        ]
    else:
        rules += [
            "- 当前为【讨论模式】：正常对话，与作者讨论剧情、人物、设定，可以给建议、可以提问，语气自然。",
        ]
    parts.append("# 规则\n" + "\n".join(rules))
    return "\n\n".join(parts)


EXTRACT_SYSTEM = """你是小说记忆整理器。根据给出的对话片段，抽取需要长期记住的设定信息，输出 JSON（不要输出其他文字）。

输出格式：
{"updates": [{"type": "character|location|faction|item|rule|plot", "name": "名称", "aliases": ["别名"], "core": true/false, "summary": "一句话概述", "facts": ["具体事实"]}]

要求：
- type 可选值：character人物 / location 地点 / faction 势力 / item 物品 / rule 规则设定 / plot 情节
- 只抽取确定成立的信息：人物外貌/性格/能力/关系/状态、地点特征、势力、关键物品、已确认的规则、已发生的剧情事实、明确的伏笔。
- 不要抽取临时讨论、假设、作者的犹豫；不要抽取将被推翻的内容。
- core 表示主角/核心设定（会长期影响剧情），普通配角为 false。
- facts 每条要具体、可独立成立（如「林晚左眼失明，是幼年火灾所致」）。
- 同一信息不要重复输出；没有新信息时输出 {"updates": []}。"""


def build_extract_messages(project: dict, entities: list, user_text: str, assistant_text: str) -> list:
    known = [
        f"- {e['type']}:{e['name']}" + (f" / {'、'.join(e['aliases'])}" if e.get("aliases") else "")
        for e in entities[:80]
    ]
    known_block = "\n".join(known) if known else "（暂无）"
    dialogue = f"【作者】{user_text[:3000]}\n【助手】{assistant_text[:3000]}"
    return [
        {"role": "system", "content": EXTRACT_SYSTEM},
        {"role": "user", "content":
            f"作品：{project.get('name','')}\n\n已有实体（避免重复创建）：\n{known_block}\n\n"
            f"对话片段：\n{dialogue}"},
    ]


SUMMARIZE_SYSTEM = """你是小说记忆整理器。把给定的历史对话压缩进已有的记忆摘要，输出 JSON（不要输出其他文字）。

输出格式：{"summary": "新的完整摘要"}

要求：
- 保留：剧情进展、人物关系与状态变化、重要决定、已确认的设定、伏笔、未解决的冲突。
- 丢弃：寒暄、重复、已被推翻的讨论细节。
- 摘要是给后续创作看的事实清单，用简洁的条目式中文，长度不要超过既定上限。
- 与已有摘要合并去重，不要丢失旧摘要里仍然有效的信息。"""


def build_summarize_messages(old_summary: str, new_msgs: list, max_chars: int) -> list:
    lines = []
    for m in new_msgs:
        who = "作者" if m["role"] == "user" else "助手"
        lines.append(f"[{who}] {m['content'][:1500]}")
    return [
        {"role": "system", "content": SUMMARIZE_SYSTEM},
        {"role": "user", "content":
            f"摘要长度上限：约 {max_chars} 字。\n\n"
            f"已有摘要：\n{old_summary or '（无）'}\n\n"
            f"需要并入的新对话：\n" + "\n".join(lines)},
    ]


def parse_json_object(text: str) -> dict:
    """从 LLM 输出中尽力解析出 JSON 对象。"""
    if not text:
        return {}
    text = text.strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


# ------------------------------------------------------------------ 上下文组装
def build_messages(session: dict, project: dict, system_prompt: str,
                   user_text: str, entities: list) -> list:
    """组装发送给模型的消息列表：system + 摘要已覆盖之外的近期消息窗口 + 当前输入。
    返回 (messages, window_start)。window_start 为窗口起始下标（其之前的消息未直接发送）。"""
    ctx = context_cfg()
    budget = int(ctx.get("max_input_tokens", 6000))
    keep_min = int(ctx.get("keep_recent_min", 4))

    history = session.get("messages", [])
    # 窗口起点：摘要已覆盖的位置之后
    start = max(0, int(session.get("covered", 0)))

    sys_tok = est_tokens(system_prompt)
    cur_tok = est_tokens(user_text) + 8
    avail = budget - sys_tok - cur_tok

    # 从最新往回装，直到预算耗尽（至少保留 keep_min 条）
    end = len(history)
    used = 0
    i = end
    while i > start:
        m = history[i - 1]
        cost = est_tokens(m.get("content", "")) + 8
        if used + cost > avail and (end - i) >= keep_min:
            break
        used += cost
        i -= 1
    window_start = max(i, start)
    # 若连 keep_min 条都装不下，也至少装 keep_min 条最新的
    if end - window_start < keep_min:
        window_start = max(start, end - keep_min)

    msgs = [{"role": "system", "content": system_prompt}]
    for m in history[window_start:]:
        if m.get("role") in ("user", "assistant") and m.get("content"):
            msgs.append({"role": m["role"], "content": m["content"]})
    msgs.append({"role": "user", "content": user_text})
    return msgs, window_start


def uncovered_messages(session: dict, window_start: int) -> list:
    """尚未被摘要覆盖、且即将被窗口挤出的历史消息。"""
    history = session.get("messages", [])
    covered = int(session.get("covered", 0))
    return history[covered:window_start]
