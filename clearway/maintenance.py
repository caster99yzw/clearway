"""User-initiated diagnostics and local Windows preferences."""
import ctypes as ct
import ipaddress
import json
import sys
import socket
import subprocess
import urllib.request
import winreg
from .config import CONFIG_PATH, ROOT, RUNTIME_DIR, atomic, persist, load_config, resolve_path

RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
LAUNCH = f'wscript.exe "{ROOT / "Clearway.vbs"}"'


def startup(enable=None):
    if enable is None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN) as key:
                return winreg.QueryValueEx(key, "Clearway")[0] == LAUNCH
        except FileNotFoundError:
            return False
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN, 0, winreg.KEY_WRITE) as key:
        if enable:
            winreg.SetValueEx(key, "Clearway", 0, winreg.REG_SZ, LAUNCH)
        elif startup():
            winreg.DeleteValue(key, "Clearway")
    return startup()


def version(core):
    core.verify_binary()
    result = subprocess.run([str(core.core_path), "version"], capture_output=True,
                            timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    return result.stdout.decode().splitlines()[0].split()[-1]


def latest():
    url = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"
    with urllib.request.urlopen(url, timeout=6) as response:
        return json.load(response)["tag_name"]


def report(core):
    running = bool(core.running_pid())
    try:
        dns = bool(socket.getaddrinfo("www.gstatic.com", 443))
    except OSError:
        dns = False
    group = core.api_get("/proxies/proxy") if running else None
    delay = None
    if group and group.get("now"):
        result = core.api_get("/proxies/" + group["now"] +
                              "/delay?timeout=5000&url=https://www.gstatic.com/generate_204", timeout=7)
        delay = (result or {}).get("delay")
    return {"内核版本": version(core), "摘要校验": True, "配置有效": core.check()[0],
            "运行中": running, "控制接口": bool(group), "系统 DNS 解析": dns,
            "代理测试延迟 ms": delay, "TUN 配置": bool(core.cfg["inbounds"].get("tun")),
            "分流降级": running and core._force_global, "节点数": len(core.nodes), **route_check(core.cfg)}

def switch_version(path=None, digest=None):
    """Select a separately installed, verified local executable. Never overwrite binaries."""
    from .core import Core, CoreError
    import copy
    import re
    cfg = load_config()
    previous = RUNTIME_DIR / "previous-core.json"
    if Core(copy.deepcopy(cfg)).running_pid() or Core(copy.deepcopy(cfg), probe=True).running_pid():
        raise CoreError("请先退出 Clearway，再切换版本")
    with socket.socket() as test:
        test.bind((cfg["web"]["host"], int(cfg["web"]["port"])))
    candidate = copy.deepcopy(cfg)
    if path:
        if not re.fullmatch("[a-fA-F0-9]{64}", digest or ""):
            raise CoreError("需要提供可信来源的 SHA256")
        candidate["core"] = {"path": str(resolve_path(path).resolve()), "sha256": digest.lower()}
    else:
        candidate["core"] = json.loads(previous.read_text("utf-8"))
    engine = Core(candidate)
    if not engine.check()[0]:
        raise CoreError("该版本无法使用当前配置")
    selected = version(engine)
    atomic(previous, json.dumps(cfg["core"]))
    cfg["core"] = candidate["core"]
    persist(CONFIG_PATH, cfg)
    return selected


def network_signature():
    size = ct.c_ulong()
    table = ct.windll.iphlpapi.GetIpAddrTable
    table(None, ct.byref(size), True)
    if not size.value:
        return None
    data = ct.create_string_buffer(size.value)
    if table(data, ct.byref(size), True):
        return None
    return data.raw


def route_check(cfg):
    """Inspect IPv4 routing via Windows tables without sending packets."""
    raw = network_signature()
    if raw is None:
        return {"IPv4 路由可读": False}
    address = cfg["inbounds"].get("tun_address", "172.19.0.1/30")
    tun = ipaddress.ip_interface(address).ip.packed
    count = int.from_bytes(raw[:4], "little")
    rows = [raw[4+i*24:4+(i+1)*24] for i in range(count)]
    interfaces = {int.from_bytes(row[4:8], "little") for row in rows if row[:4] == tun}
    index = ct.c_ulong()
    target = int.from_bytes(socket.inet_aton("1.1.1.1"), sys.byteorder)
    status = ct.windll.iphlpapi.GetBestInterface(target, ct.byref(index))
    return {"TUN 地址存在": bool(interfaces), "IPv4 测试路由可用": status == 0,
            "测试路由使用 TUN": index.value in interfaces if status == 0 else None}


def residual_tun(cfg):
    if not cfg["inbounds"].get("tun"):
        return False
    try:
        return bool(route_check(cfg).get("测试路由使用 TUN"))
    except (OSError, ValueError):
        return False
