"""配置与节点加载。

config.json / nodes.json 都是本机文件（已 gitignore）：
- config.json：内核路径、端口、面板参数及可选凭据
- nodes.json：节点连接参数，含服务器地址、UUID、密钥，绝不入库
"""

from __future__ import annotations

import copy
import json
import ipaddress
import os
import tempfile
import threading
import urllib.request
from functools import wraps
from pathlib import Path
from typing import Any
from .private import reveal, protect

LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = ROOT / "runtime"
CONFIG_PATH = ROOT / "config.json"
NODES_PATH = ROOT / "nodes.json"
CONFIG_EXAMPLE = ROOT / "config.example.json"
NODES_EXAMPLE = ROOT / "nodes.example.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "core": {"path": "bin/sing-box.exe"},
    "clash_api": {"address": "127.0.0.1:9090", "secret": ""},
    "inbounds": {
        "mixed_port": 10808,
        "tun": True,
        "tun_address": "172.19.0.1/30",
        "strict_route": True,
    },
    "route": {
        "mode": "split",
        "node": "",
        "process_rules": [
            {"process": ["svchost.exe"], "outbound": "direct"},
            {"process": ["Trae CN.exe"], "outbound": "direct"},
        ],
    },
    "jms": {"service_id": "", "counter_url": ""},
    "remind": {
        "enabled": True,
        "check_interval_hours": 6,
        "warn_days": [7, 3, 1],
        "expiry": "",
        "url": "",
    },
    "web": {
        "host": "127.0.0.1",
        "port": 8787,
        "open_browser": True,
        "width": 1180,
        "height": 780,
    },
    "panel": {
        "refresh_ms": 1000,
        "watchlist": ["steam.exe", "agy.exe", "chrome.exe", "msedge.exe"],
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def resolve_path(value: str) -> Path:
    """相对路径一律按项目根目录解析，保证整个目录可以整体搬走。"""
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


_io = threading.RLock()


def serialized(fn):
    @wraps(fn)
    def locked(*args, **kwargs):
        with _io:
            return fn(*args, **kwargs)
    return locked


@serialized
def atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
    try:
        name.write_text(text, encoding="utf-8")
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


@serialized
def persist(path, data):
    if path.exists():
        previous = path.read_text("utf-8")
        try:
            previous_data = json.loads(previous)
            if path == CONFIG_PATH:
                validate_config(previous_data)
        except (ValueError, TypeError, AttributeError):
            pass
        else:
            atomic(RUNTIME_DIR / (path.name + ".bak"), protect(previous))
    atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_local(path):
    try:
        return json.loads(reveal(path.read_text("utf-8")))
    except ValueError:
        backup = RUNTIME_DIR / (path.name + ".bak")
        if not backup.exists():
            raise
        return json.loads(reveal(backup.read_text("utf-8")))


def validate_config(data):
    if not isinstance(data, dict):
        raise ValueError("配置必须是 JSON 对象")
    cfg = _deep_merge(DEFAULT_CONFIG, data)
    if any(not isinstance(cfg[k], dict) for k in DEFAULT_CONFIG):
        raise ValueError("配置分组格式不正确")
    if cfg["route"].get("mode") not in ("global", "split"):
        raise ValueError("分流模式无效")
    if cfg["web"]["host"] not in ("127.0.0.1", "localhost"):
        raise ValueError("面板必须绑定本机")
    host, sep, port = cfg["clash_api"]["address"].partition(":")
    if host not in ("127.0.0.1", "localhost") or not sep:
        raise ValueError("内核控制接口必须绑定本机")
    ports = [int(port), int(cfg["web"]["port"]), int(cfg["inbounds"]["mixed_port"])]
    if not all(0 < p <= 65535 for p in ports) or len(set(ports)) < 3:
        raise ValueError("端口无效或冲突")
    ipaddress.ip_interface(cfg["inbounds"]["tun_address"])
    if not isinstance(cfg["inbounds"]["tun"], bool):
        raise ValueError("tun 必须为布尔值")
    return cfg


def load_config() -> dict[str, Any]:
    """读取 config.json，缺字段用默认值补齐；文件不存在则返回默认配置。"""
    if CONFIG_PATH.exists():
        try:
            return validate_config(read_local(CONFIG_PATH))
        except (ValueError, TypeError, AttributeError):
            backup = RUNTIME_DIR / "config.json.bak"
            if not backup.exists():
                raise
            return validate_config(json.loads(reveal(backup.read_text("utf-8"))))
    return json.loads(json.dumps(DEFAULT_CONFIG))


def ensure_config() -> Path:
    """config.json 不存在时按默认值写一份，返回路径。"""
    if not CONFIG_PATH.exists():
        persist(CONFIG_PATH, DEFAULT_CONFIG)
    return CONFIG_PATH


@serialized
def save_route(key: str, value: Any) -> None:
    """把 route 下的一个设置写回 config.json，重启后仍然生效。"""
    data: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        data = load_config()
    data.setdefault("route", {})[key] = value
    validate_config(data)
    persist(CONFIG_PATH, data)


def load_nodes() -> list[dict[str, Any]]:
    """读取 nodes.json，跳过仍是占位符（REPLACE_ME）的节点。"""
    if not NODES_PATH.exists():
        raise FileNotFoundError(
            f"缺少节点文件 {NODES_PATH}\n"
            f"请把 {NODES_EXAMPLE.name} 复制为 nodes.json 并填入你的节点参数。"
        )
    data = read_local(NODES_PATH)
    raw = data.get("nodes", []) if isinstance(data, dict) else data
    nodes = []
    for node in raw:
        if not isinstance(node, dict):
            continue
        server = str(node.get("server", ""))
        if not server or server == "REPLACE_ME":
            continue
        nodes.append(node)
    return nodes
