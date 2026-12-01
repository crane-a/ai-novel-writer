# -*- coding: utf-8 -*-
"""配置读写：config.json，支持 ${环境变量} 展开。"""
import json
import os
import re
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
EXAMPLE_CONFIG_PATH = os.path.join(ROOT, "config.example.json")
DATA_DIR = os.path.join(ROOT, "data")

_lock = threading.Lock()
_cache = None

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value):
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def load_config(force: bool = False) -> dict:
    global _cache
    with _lock:
        if _cache is not None and not force:
            return _cache
        # 没有本地 config.json 时，回退到模板，方便直接 clone 后运行
        path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else EXAMPLE_CONFIG_PATH
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        _cache = _expand(raw)
        _cache.setdefault("providers", {})
        _cache.setdefault("context", {})
        _cache.setdefault("server", {"host": "127.0.0.1", "port": 8765})
        _cache.setdefault("default_provider", "")
        return _cache


def save_config(raw: dict) -> None:
    """保存原始（未展开环境变量的）配置。"""
    global _cache
    with _lock:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        _cache = None


def get_provider(name: str) -> dict:
    cfg = load_config()
    p = cfg["providers"].get(name)
    if not p:
        raise KeyError(f"未找到模型服务: {name}")
    return p


def context_cfg() -> dict:
    ctx = dict(load_config().get("context") or {})
    ctx.setdefault("max_input_tokens", 6000)
    ctx.setdefault("keep_recent_min", 4)
    ctx.setdefault("auto_summarize", True)
    ctx.setdefault("auto_extract", True)
    ctx.setdefault("retrieve_entities", 8)
    ctx.setdefault("summary_max_chars", 2000)
    return ctx


def default_provider_name() -> str:
    cfg = load_config()
    name = cfg.get("default_provider") or ""
    if name and name in cfg["providers"]:
        return name
    for k, v in cfg["providers"].items():
        if v.get("type") != "mock":
            return k
    return next(iter(cfg["providers"]), "")
