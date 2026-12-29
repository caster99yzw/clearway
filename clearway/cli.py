"""命令行入口：clw"""

from __future__ import annotations

import argparse
import sys

from .attribution import Attribution
from .config import NODES_PATH, ensure_config, load_config
from .core import Core, CoreError


def _status(core: Core, attr: Attribution) -> None:
    pid = core.running_pid()
    snap = attr.snapshot(core_running=pid is not None)
    print(f"内核      {f'运行中 (pid {pid})' if pid else '未运行'}")
    print(f"Clash API {'可用' if snap.api_ok else '不可用'}")
    print(f"连接      走代理 {snap.total_proxied} 条 / 直连 {snap.total_direct} 条")
    print()
    for st in snap.procs:
        if st.via_proxy:
            light = "绿灯"
        elif st.running:
            light = "灰灯"
        else:
            light = "未运行"
        print(
            f"  [{light}] {st.name:<24} pid×{len(st.pids):<3} "
            f"代理 {st.proxied:<4} 直连 {st.direct}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clw", description="Clearway：看得见谁在走代理")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("app", help="启动服务 + 托盘常驻，并打开面板")
    sub.add_parser("status", help="内核状态与进程归属（默认）")
    sub.add_parser("start", help="启动 sing-box 内核")
    sub.add_parser("stop", help="停止内核")
    sub.add_parser("check", help="校验生成的 sing-box 配置")
    sub.add_parser("init", help="生成 config.json")
    args = parser.parse_args(argv)

    command = args.command or "status"
    cfg = load_config()

    if command == "init":
        print(f"已生成 {ensure_config()}")
        print(f"节点文件：把 nodes.example.json 复制为 {NODES_PATH.name} 并填入节点参数")
        return 0

    if command == "app":
        from .app import run_app

        return run_app(cfg)

    core = Core(cfg)

    if command == "start":
        try:
            pid = core.start()
        except (CoreError, FileNotFoundError) as exc:
            print(f"启动失败：{exc}", file=sys.stderr)
            return 1
        print(f"代理已启动 (pid {pid})")
        return 0

    if command == "stop":
        print("代理已停止" if core.stop() else "代理本来就没在运行")
        return 0

    if command == "check":
        try:
            ok, output = core.check()
        except (CoreError, FileNotFoundError) as exc:
            print(f"校验失败：{exc}", file=sys.stderr)
            return 1
        print(output or ("配置校验通过" if ok else "配置校验未通过"))
        return 0 if ok else 1

    _status(core, Attribution(cfg))
    return 0
