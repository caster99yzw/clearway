"""配置与节点加载。

config.json / nodes.json 都是本机文件（已 gitignore）：
- config.json：内核路径、端口、面板参数，不含密钥
- nodes.json：节点连接参数，含服务器地址、UUID、密钥，绝不入库
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
    out = dict(base)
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


def load_config() -> dict[str, Any]:
    """读取 config.json，缺字段用默认值补齐；文件不存在则返回默认配置。"""
    if CONFIG_PATH.exists():
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return _deep_merge(DEFAULT_CONFIG, data)
    return json.loads(json.dumps(DEFAULT_CONFIG))


def ensure_config() -> Path:
    """config.json 不存在时按默认值写一份，返回路径。"""
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(
            json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return CONFIG_PATH


def save_route(key: str, value: Any) -> None:
    """把 route 下的一个设置写回 config.json，重启后仍然生效。"""
    data: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    data.setdefault("route", {})[key] = value
    CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def load_nodes() -> list[dict[str, Any]]:
    """读取 nodes.json，跳过仍是占位符（REPLACE_ME）的节点。"""
    if not NODES_PATH.exists():
        raise FileNotFoundError(
            f"缺少节点文件 {NODES_PATH}\n"
            f"请把 {NODES_EXAMPLE.name} 复制为 nodes.json 并填入你的节点参数。"
        )
    data = json.loads(NODES_PATH.read_text(encoding="utf-8"))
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
