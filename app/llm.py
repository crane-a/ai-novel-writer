# -*- coding: utf-8 -*-
"""LLM 适配层：统一以流式方式调用不同服务的 API。

支持三类适配器:
  - openai     OpenAI 兼容 /chat/completions (DeepSeek, Kimi, 智谱, 通义, Ollama...)
  - anthropic  Anthropic /v1/messages
  - google     Google Gemini streamGenerateContent
  - mock       离线测试
"""
import json
import urllib.error
import urllib.request


class LLMError(Exception):
    pass


def _read_error_body(resp) -> str:
    try:
        body = resp.read().decode("utf-8", "replace")
    except Exception:
        return ""
    return body[:800]


def _http_post(url: str, headers: dict, payload: dict, timeout: int = 300):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = _read_error_body(e)
        raise LLMError(f"HTTP {e.code} {e.reason}: {detail}") from e
    except urllib.error.URLError as e:
        raise LLMError(f"网络错误: {e.reason}") from e


def _iter_sse(resp):
    """逐行产出 SSE 的 data 载荷。"""
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        yield data


# ---------------------------------------------------------------- openai 兼容
def _stream_openai(cfg: dict, messages: list, temperature, max_tokens, purpose: str):
    base = (cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    url = base + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    key = cfg.get("api_key") or ""
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = {
        "model": cfg.get("model") or "",
        "messages": messages,
        "stream": True,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    resp = _http_post(url, headers, payload)
    with resp:
        for data in _iter_sse(resp):
            try:
                j = json.loads(data)
            except json.JSONDecodeError:
                continue
            if j.get("error"):
                raise LLMError(str(j["error"]))
            choices = j.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            text = delta.get("content")
            if text:
                yield text


# ---------------------------------------------------------------- anthropic
def _stream_anthropic(cfg: dict, messages: list, temperature, max_tokens, purpose: str):
    base = (cfg.get("base_url") or "https://api.anthropic.com/v1").rstrip("/")
    url = base + "/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": cfg.get("api_key") or "",
        "anthropic-version": "2023-06-01",
    }
    system_parts = [m["content"] for m in messages if m["role"] == "system"]
    chat_msgs = [
        {"role": m["role"], "content": m["content"]}
        for m in messages
        if m["role"] in ("user", "assistant")
    ]
    payload = {
        "model": cfg.get("model") or "",
        "messages": chat_msgs,
        "system": "\n\n".join(system_parts),
        "stream": True,
        "temperature": temperature,
        "max_tokens": max_tokens or 4096,
    }
    resp = _http_post(url, headers, payload)
    with resp:
        for data in _iter_sse(resp):
            try:
                j = json.loads(data)
            except json.JSONDecodeError:
                continue
            if j.get("type") == "error":
                raise LLMError(str(j.get("error")))
            if j.get("type") == "content_block_delta":
                text = (j.get("delta") or {}).get("text")
                if text:
                    yield text


# ---------------------------------------------------------------- google
def _stream_google(cfg: dict, messages: list, temperature, max_tokens, purpose: str):
    base = (cfg.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    model = cfg.get("model") or ""
    key = cfg.get("api_key") or ""
    url = f"{base}/models/{model}:streamGenerateContent?alt=sse&key={key}"
    system_parts = [m["content"] for m in messages if m["role"] == "system"]
    contents = []
    for m in messages:
        if m["role"] in ("user", "assistant"):
            contents.append({
                "role": "user" if m["role"] == "user" else "model",
                "parts": [{"text": m["content"]}],
            })
    payload = {"contents": contents}
    if system_parts:
        payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    gen = {"temperature": temperature}
    if max_tokens:
        gen["maxOutputTokens"] = max_tokens
    payload["generationConfig"] = gen
    headers = {"Content-Type": "application/json"}
    resp = _http_post(url, headers, payload)
    with resp:
        for data in _iter_sse(resp):
            try:
                j = json.loads(data)
            except json.JSONDecodeError:
                continue
            cands = j.get("candidates") or []
            if not cands:
                continue
            parts = ((cands[0].get("content") or {}).get("parts")) or []
            for p in parts:
                if p.get("text"):
                    yield p["text"]


# ---------------------------------------------------------------- mock
def _stream_mock(cfg: dict, messages: list, temperature, max_tokens, purpose: str):
    if purpose == "extract":
        yield '{"updates": []}'
        return
    if purpose == "summarize":
        yield '{"summary": "（离线测试摘要）"}'
        return
    last = messages[-1]["content"] if messages else ""
    yield "（mock 离线回复）你说道：\n\n> " + last[-60:].replace("\n", " ") + "\n\n—— 请在右上角配置真实 API Key 后继续。"


_ADAPTERS = {
    "openai": _stream_openai,
    "anthropic": _stream_anthropic,
    "google": _stream_google,
    "mock": _stream_mock,
}


def stream_chat(provider: dict, messages: list, temperature=None, max_tokens=None,
                purpose: str = "chat"):
    """返回文本块迭代器。purpose: chat | extract | summarize | test"""
    kind = (provider.get("type") or "openai").lower()
    fn = _ADAPTERS.get(kind)
    if fn is None:
        raise LLMError(f"未知的模型服务类型: {kind}")
    if temperature is None:
        temperature = provider.get("temperature", 0.8)
    if max_tokens is None:
        max_tokens = provider.get("max_tokens") or 4096
    yield from fn(provider, messages, temperature, max_tokens, purpose)


def chat_once(provider: dict, messages: list, temperature=None, max_tokens=None,
              purpose: str = "test") -> str:
    return "".join(stream_chat(provider, messages, temperature, max_tokens, purpose))
