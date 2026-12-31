import copy
import ctypes
import secrets
from contextlib import contextmanager
import struct
import subprocess
import io
import time
import json
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from clearway import core, config, server, subscription, maintenance, private, cli
from clearway.config import DEFAULT_CONFIG
from clearway.core import Core, CoreError
from clearway.server import App, Server


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        try:
            private.protect("probe")
        except OSError:
            self.replace(private, "_convert", lambda data, decrypt: data)
        from clearway import billing
        self.replace(billing, "RUNTIME_DIR", self.root)
        self.replace(maintenance, "RUNTIME_DIR", self.root)
        self.replace(maintenance, "CONFIG_PATH", self.root / "config.json")
        for mod in (core, config, server):
            self.replace(mod, "RUNTIME_DIR", self.root)
        for mod in (config, subscription):
            self.replace(mod, "NODES_PATH", self.root / "nodes.json")
        self.replace(config, "CONFIG_PATH", self.root / "config.json")
        self.replace(server, "DELAY_CACHE", self.root / "delay.json")
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["inbounds"]["tun"] = False
        self.cfg["route"]["mode"] = "global"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.cfg["clash_api"]["address"] = "127.0.0.1:" + str(sock.getsockname()[1])
        self.nodes = [dict(name=name, type="shadowsocks", server="127.0.0.1",
                           server_port=1, password="example") for name in "ABC"]
        subscription.save_nodes(self.nodes)
        self.app = App(self.cfg)

    def replace(self, module, name, value):
        p = patch.object(module, name, value)
        p.start()
        self.addCleanup(p.stop)

    def test_partial_timeout(self):
        self.app._test_node = lambda tag, c: {"node-1": None, "node-2": 80, "node-3": 220}[tag]
        self.assertEqual(self.app._measure(2), {"node-1": [], "node-2": [80,80], "node-3": [220,220]})

    def test_failover(self):
        a = self.app
        a._measure = lambda n: {"node-1": [], "node-2": [100]*n}
        a.core.api_get = lambda path: {"now": "node-1"}
        a.core.api_select = Mock(return_value=True)
        self.assertTrue(a.auto_select()[0])
        a.core.api_select.assert_called_once_with("node-2")
        a._measure = lambda n: {"node-1": [], "node-2": []}
        self.assertFalse(a.auto_select()[0])

    def test_cooldown(self):
        a = self.app
        a._measure = lambda n: {"node-1": [500]*n, "node-2": [80]*n}
        a.core.api_get = lambda path: {"now": "node-1"}
        a.core.api_select = Mock()
        a.last_switch = server.time.monotonic()
        a.auto_select()
        a.core.api_select.assert_not_called()

    def test_stop_failure(self):
        engine = self.app.core
        engine.pid_path.write_text("123 456")
        with patch.object(core.process, "inspect", side_effect=PermissionError()):
            with self.assertRaises(CoreError):
                engine.stop()
        self.assertTrue(engine.pid_path.exists())

    def test_mismatch(self):
        import os
        self.assertFalse(core.process.inspect(os.getpid(), self.app.core.core_path, 0))

    def test_backups(self):
        config.save_route("node", "A")
        config.save_route("node", "B")
        config.CONFIG_PATH.write_text("{")
        self.assertEqual(config.load_config()["route"]["node"], "A")

    def test_snapshot(self):
        engine = self.app.core
        engine.running_pid = lambda: 1
        with patch.object(server, "fetch_nodes", return_value=self.nodes[::-1]):
            self.app.sync_nodes()
        self.assertEqual(engine.describe("node-1"), "A")
        engine.reload_nodes()
        self.assertEqual(engine.describe("node-1"), "C")

    def test_web(self):
        service = Server(self.app, port=0)
        self.addCleanup(service.httpd.server_close)

        def request(path, headers=None):
            raw = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{service.port}\r\n"
            for key, value in (headers or {}).items():
                raw += f"{key}: {value}\r\n"
            stream = Mock()
            stream.makefile.return_value = io.BytesIO((raw+"\r\n").encode())
            output = io.BytesIO()
            stream.sendall.side_effect = output.write
            service.httpd.RequestHandlerClass(stream, ("127.0.0.1", 1), service.httpd)
            response = output.getvalue()
            return int(response.split()[1]), response
        status, page = request("/")
        self.assertEqual(status, 200)
        token = re.search(b'nonce="([^"]+)"', page)[1].decode()
        self.assertNotIn(b"__TOKEN__", page)
        self.assertEqual(request("/api/state")[0], 403)
        auth = {"X-Clearway": token}
        self.assertEqual(request("/api/state", auth)[0], 200)
        self.assertEqual(request("/api/tools", auth)[0], 200)
        self.assertEqual(request("/api/state", dict(auth, Origin="https://example.org"))[0], 403)

    def test_switch_and_rollback(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.cfg["web"]["port"] = sock.getsockname()[1]
        config.persist(config.CONFIG_PATH, self.cfg)
        path = self.app.core.core_path
        version = maintenance.switch_version(str(path), core.BUNDLED_HASH)
        self.assertTrue(version)
        self.assertEqual(config.load_config()["core"]["sha256"], core.BUNDLED_HASH)
        self.assertEqual(maintenance.switch_version(), version)
        self.assertEqual(config.load_config()["core"], DEFAULT_CONFIG["core"])

    def test_tun_variants_check_only(self):
        self.cfg["inbounds"]["tun"] = True
        for stack in ("system", "gvisor", "mixed"):
            self.cfg["inbounds"]["stack"] = stack
            self.assertTrue(self.app.core.check()[0], stack)

    def test_rollback_after_rejection(self):
        a = self.app
        good = self.root / "last-good-nodes.json"
        good.write_text(private.protect(json.dumps(self.nodes[::-1])))
        a.core.start = Mock(side_effect=[CoreError("test"), 100])
        self.assertEqual(a._start_checked(), 100)
        self.assertEqual(a.core.describe("node-1"), "C")

    def test_atomic_failure(self):
        config.save_route("node", "A")
        with patch.object(config.os, "replace", side_effect=PermissionError()):
            with self.assertRaises(PermissionError):
                config.save_route("node", "B")
        self.assertEqual(config.load_config()["route"]["node"], "A")

    def test_deduplicate_samples(self):
        a = self.app
        a.attr.snapshot = Mock(return_value=Mock())
        a.attr.deltas = {"sample.exe": [30, 40]}
        a.sample()
        a.sample()
        self.assertEqual(a.attr.snapshot.call_count, 1)
        self.assertEqual(next(iter(a.daily.values()))["sample.exe"], [30,40])

    def test_cli_delegates_to_tray(self):
        client = Mock()
        client.getresponse.return_value.read.side_effect = [
            b'<title>Clearway</title><script nonce="test-token">',
            b'{"ok":true,"message":"ok"}',
        ]
        with patch.object(cli.http.client, "HTTPConnection", return_value=client), patch("builtins.print"):
            self.assertEqual(cli._tray_command(self.cfg, "stop"), 0)
        client.request.assert_called_with("POST", "/api/core/stop", headers={"X-Clearway": "test-token"})

    def test_failed_launch_cleanup(self):
        engine = self.app.core
        def fail():
            engine.config_path.write_text("test")
            raise CoreError("test")
        engine._launch = fail
        with self.assertRaises(CoreError):
            engine.start()
        self.assertFalse(engine.config_path.exists())

    def test_stale_route_warning(self):
        with patch.object(maintenance, "residual_tun", return_value=True):
            self.assertFalse(self.app.stop_core()[0])
        self.assertFalse(self.app.wanted)

    def test_probe_avoids_main_port(self):
        self.cfg["clash_api"]["address"] = "127.0.0.1:9091"
        probe = self.app._probe_cfg()
        self.assertNotEqual(probe["clash_api"]["address"], self.cfg["clash_api"]["address"])

    def test_repeated_start(self):
        self.app.core.running_pid = lambda: 10
        self.app.core.start = Mock()
        self.assertFalse(self.app.start_core()[0])
        self.app.core.start.assert_not_called()

    def test_new_network(self):
        a = self.app
        a.wanted = True
        a.network = b"old"
        a.last_switch = a.last_test = time.monotonic()
        a.core.running_pid = lambda: 10
        a.core.api_get = lambda path: {"now": "node-1"}
        a._test_node = lambda *args: 100
        a.auto_select = Mock()
        with patch.object(maintenance, "network_signature", return_value=b"new"):
            a.auto_select_tick()
        a.auto_select.assert_called_once()
        self.assertEqual(a.last_switch, 0)

    def run_diagnosis(self):
        self.assertTrue(self.app.start_refresh()["ok"])
        deadline = time.monotonic() + 4
        while self.app.diagnosis()["refreshing"] and time.monotonic() < deadline:
            time.sleep(.01)
        data = self.app.diagnosis()
        self.assertFalse(data["refreshing"])
        return data

    def test_diagnose_all_nodes_no_switch(self):
        a = self.app
        a.core.running_pid = lambda: 10
        a.core.api_get = Mock(return_value={"now":"node-2"})
        a.core.api_select = Mock()
        a._delays["A"] = 99
        a._test_node = lambda tag, engine: {"node-1":None, "node-2":70, "node-3":110}[tag]
        first = self.run_diagnosis()
        self.assertEqual(first["current"], "node-2")
        self.assertEqual([r["status"] for r in first["nodes"]], ["failed","ok","ok"])
        self.assertEqual([r["delay"] for r in first["nodes"]], [None,70,110])
        a._test_node = lambda tag, engine: 15
        second = self.run_diagnosis()
        self.assertEqual([r["delay"] for r in second["nodes"]], [15]*3)
        a.core.api_select.assert_not_called()

    def test_diagnose_stopped_uses_probe(self):
        a = self.app
        a.probe.start = Mock()
        a.probe.stop = Mock()
        a.probe.api_get = Mock(return_value={"now":"node-1"})
        a._test_node = Mock(return_value=20)
        result = self.run_diagnosis()
        self.assertEqual(a._test_node.call_count, 3)
        self.assertTrue(all(call.args[1] is a.probe for call in a._test_node.call_args_list))
        self.assertEqual(result["current"], "")
        self.assertFalse(a.probe.cfg["inbounds"]["tun"])
        a.probe.stop.assert_called_once()

    def test_diagnose_failure_cleans_probe(self):
        a = self.app
        a.probe.start = Mock()
        a.probe.stop = Mock()
        a.probe.api_get = Mock(return_value=None)
        result = self.run_diagnosis()
        self.assertTrue(result["error"])
        a.probe.stop.assert_called_once()

    def test_jms_jobs_independent(self):
        a = self.app
        a.sync_nodes = Mock(side_effect=OSError())
        a.refresh_traffic = Mock()
        a.billing.refresh = Mock()
        with self.assertLogs(level="WARNING"):
            self.assertTrue(a.refresh_jms()[0])
            self.assertTrue(a._jms_lock.acquire(timeout=3))
            a._jms_lock.release()
        a.refresh_traffic.assert_called_once()
        a.billing.refresh.assert_called_once()

    def test_bad_subscription(self):
        with patch.object(server, "fetch_nodes", return_value=[self.nodes[0]]*2):
            self.app.sync_nodes()
        self.assertEqual(config.load_nodes(), self.nodes)

    def test_pinned_selector(self):
        self.cfg["route"]["node"] = "B"
        engine = self.app.core
        data = engine.build_config()
        self.assertEqual(data["route"]["final"], "proxy")
        self.assertEqual(data["outbounds"][0]["default"], "node-2")
        self.assertTrue(engine.check()[0])

    def test_restart_limit(self):
        a = self.app
        a.wanted = True
        a.core.start = Mock(side_effect=CoreError("test"))
        with self.assertLogs(level="WARNING"):
            for _ in range(6):
                a.last_retry = -1000
                a.auto_select_tick()
        self.assertEqual(a.core.start.call_count, 3)

    def test_recover_after_two_failures(self):
        a = self.app
        a.wanted = True
        a.core.running_pid = lambda: 10
        a.core.api_get = lambda path: {"now": "node-1"}
        a._test_node = lambda *args: None
        a.auto_select = Mock()
        a.auto_select_tick()
        a.auto_select.assert_not_called()
        a.auto_select_tick()
        a.auto_select.assert_called_once_with("node-1")

    def test_invalid_digest(self):
        self.cfg["core"]["sha256"] = "0"*64
        with self.assertRaises(CoreError):
            self.app.core.check()

    def test_manual_select(self):
        a = self.app
        a.core.running_pid = lambda: 3
        a.core.api_get = lambda path: {"now": "node-1"}
        a.core.api_select = Mock(return_value=True)
        a.core.stop = Mock()
        self.assertTrue(a.select_node("C")[0])
        a.core.api_select.assert_called_once_with("node-3")
        a.core.stop.assert_not_called()

    def test_route_reset(self):
        engine = self.app.core
        engine._force_global = True
        engine._launch = Mock(return_value=4)
        engine.start()
        self.assertFalse(engine._force_global)

    def test_real_lifecycle(self):
        engine = Core(self.cfg, probe=True)
        def ready(*args, **kwargs):
            time.sleep(.12)
            return {"version": "test"}
        with patch.object(engine, "api_get", ready):
            pid = engine.start()
            try:
                self.assertEqual(pid, engine.running_pid())
            finally:
                self.assertTrue(engine.stop())
            self.assertIsNone(engine.running_pid())

    @contextmanager
    def isolated_listener(self):
        """Check the real Windows listener independently of API reachability."""
        engine = Core(self.cfg, probe=True)
        port = int(engine.cfg["clash_api"]["address"].split(":")[-1])

        def listening(pid):
            api = core.winapi
            table = api._table(api.AF_INET)
            size = ctypes.sizeof(api.MIB_TCPROW_OWNER_PID)
            for i in range(struct.unpack_from("<I", table)[0]):
                row = api.MIB_TCPROW_OWNER_PID.from_buffer_copy(table, 4 + i * size)
                if (row.dwOwningPid == pid and row.dwState == 2 and
                        socket.inet_ntoa(struct.pack("<I", row.dwLocalAddr)) == "127.0.0.1"
                        and api._ntohs(row.dwLocalPort) == port):
                    return True
            return False

        self.assertTrue(engine.check()[0])
        engine.cfg["clash_api"]["secret"] = secrets.token_urlsafe(24)
        engine.config_path.write_text(json.dumps(engine.build_config()), encoding="utf-8")
        with subprocess.Popen([str(engine.core_path), "run", "-c", str(engine.config_path)],
                              creationflags=subprocess.CREATE_NO_WINDOW,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            try:
                deadline = time.monotonic() + 5
                while not listening(child.pid) and time.monotonic() < deadline:
                    self.assertIsNone(child.poll())
                    time.sleep(.05)
                self.assertTrue(listening(child.pid))
                _, stamp = core.process.identity(int(child._handle))
                engine.pid_path.write_text(f"{child.pid} {stamp}", encoding="utf-8")
                yield engine, child.pid
            finally:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
        self.assertFalse(listening(child.pid))

    def test_probe_listener_lifecycle(self):
        with self.isolated_listener() as (engine, pid):
            self.assertEqual(engine.running_pid(), pid)
        self.assertIsNone(engine.running_pid())


class System(unittest.TestCase):
    def test_backup_failure_preserves_original(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "example.json"
            original = b'{"value":"sample"}'
            path.write_bytes(original)
            with patch.object(config, "RUNTIME_DIR", root), patch.object(
                    config, "protect", side_effect=OSError("DPAPI unavailable")):
                with self.assertRaises(OSError):
                    config.persist(path, {"value": "changed"})
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse((root / "example.json.bak").exists())
