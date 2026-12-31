"""节点订阅：从 Just My Socks 的订阅接口拉取节点，自动写入 nodes.json。

接口与流量接口用同一组凭据（服务 ID + 节点 UUID），所以不需要额外配置：
https://justmysocks6.net/members/getsub.php?service=<服务ID>&id=<UUID>
返回 base64 编码的分享链接列表（ss:// 与 vless://）。拉取失败时保留原有的 nodes.json。
"""

from __future__ import annotations

import base64
import json
import re
import urllib.request
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .config import persist, serialized
from .config import NODES_PATH

DEFAULT_SUBSCRIPTION_URL = "https://justmysocks6.net/members/getsub.php"


def service_uuid(cfg: dict[str, Any]) -> str:
    """服务 UUID：既是节点里 VLESS 的 uuid，也是订阅接口和流量接口的凭据。"""
    configured = str(cfg.get("jms", {}).get("uuid") or "").strip()
    if configured:
        return configured
    try:
        data = json.loads(NODES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    nodes = data.get("nodes", []) if isinstance(data, dict) else data
    for node in nodes:
        if isinstance(node, dict) and node.get("type") == "vless" and node.get("uuid"):
            return str(node["uuid"])
    return ""


def _decode(text: str) -> str:
    """分享链接里的凭据可能是 base64，也可能直接是明文。"""
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_").decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return text


def _name(host: str, ntype: str) -> str:
    """c66s5.portablesubmarines.com → jms-reality-s5，与手动配置时的命名保持一致。"""
    match = re.match(r"[a-z0-9]+?(s\d+)\.", host)
    if match:
        return f"jms-{'reality' if ntype == 'vless' else 'ss'}-{match.group(1)}"
    return host


def _host_port(parts: urlsplit) -> tuple[str, int]:
    """优先用链接备注里的域名（IP 被更换时域名不变），否则用链接里的地址。"""
    label = unquote(parts.fragment).rpartition("@")[2]
    host, _, port = label.rpartition(":")
    if host and port.isdigit():
        return host, int(port)
    return parts.hostname or "", int(parts.port or 0)


def parse_nodes(text: str) -> list[dict[str, Any]]:
    """把分享链接列表解析成 nodes.json 里的节点格式。"""
    nodes: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("ss://") and "@" not in line.split("#")[0]:
            encoded, sep, label = line[5:].partition("#")
            decoded = _decode(encoded)
            if "@" in decoded:
                line = "ss://" + decoded + sep + label
        parts = urlsplit(line)
        if line.startswith("vless://"):
            query = parse_qs(parts.query)
            host, port = _host_port(parts)
            node: dict[str, Any] = {
                "name": _name(host, "vless"),
                "type": "vless",
                "server": host,
                "server_port": port,
                "uuid": unquote(parts.username or ""),
            }
            if query.get("flow"):
                node["flow"] = query["flow"][0]
            tls: dict[str, Any] = {
                "server_name": query.get("sni", [""])[0],
                "fingerprint": query.get("fp", ["chrome"])[0],
            }
            if query.get("security", [""])[0] == "reality":
                tls["reality"] = {
                    "public_key": query.get("pbk", [""])[0],
                    "short_id": query.get("sid", [""])[0],
                }
            node["tls"] = tls
            nodes.append(node)
        elif line.startswith("ss://"):
            host, port = _host_port(parts)
            # 兼容两种写法：base64(加密方式:密码)@主机:端口，以及整体编码的 base64(加密方式:密码@主机:端口)
            encoded = unquote(parts.netloc.rpartition("@")[0])
            userinfo = encoded if ":" in encoded else _decode(encoded)
            method, _, password = userinfo.partition(":")
            nodes.append(
                {
                    "name": _name(host, "shadowsocks"),
                    "type": "shadowsocks",
                    "server": host,
                    "server_port": port,
                    "method": method,
                    "password": password,
                }
            )
    return nodes


def fetch_nodes(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """拉取订阅并解析；网络不通或接口异常时抛出异常。"""
    service_id = str(cfg.get("jms", {}).get("service_id") or "").strip()
    uuid = service_uuid(cfg)
    if not service_id or not uuid:
        raise RuntimeError("缺少 jms.service_id 或服务 UUID，无法拉取节点订阅")
    base = cfg.get("jms", {}).get("subscription_url") or DEFAULT_SUBSCRIPTION_URL
    request = urllib.request.Request(
        f"{base}?service={service_id}&id={uuid}", headers={"User-Agent": "Clearway"}
    )
    with urllib.request.urlopen(request, timeout=10) as resp:
        body = resp.read().decode("utf-8").strip()
    nodes = parse_nodes(_decode(body))
    if not nodes:
        raise RuntimeError("订阅接口没有返回任何节点")
    return nodes


@serialized
def save_nodes(nodes: list[dict[str, Any]]) -> bool:
    """写入 nodes.json；内容没有变化时不写，返回是否有变化。"""
    if NODES_PATH.exists():
        try:
            current = json.loads(NODES_PATH.read_text(encoding="utf-8")).get("nodes")
        except (OSError, ValueError, AttributeError):
            current = None
        if current == nodes:
            return False
    persist(NODES_PATH, {"nodes": nodes})
    return True
