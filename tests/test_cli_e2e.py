"""CLI 端到端：终端启动 → 内嵌 Web 面板 → 从面板/终端退出。

默认跳过（需要真实 Ollama、真实 data/test，且耗时约 1 分钟）：
    set NHY_E2E=1
    python -m unittest tests.test_cli_e2e -v
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent


def _port_from_config() -> int:
    try:
        import panel_runtime
        return int(panel_runtime.load_panel_config().get("panel_port") or 32123)
    except Exception:
        return 32123


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _get_json(url: str, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


@unittest.skipUnless(os.environ.get("NHY_E2E") == "1", "set NHY_E2E=1 to run CLI end-to-end")
class CliEndToEndTest(unittest.TestCase):
    def test_terminal_starts_embedded_panel_and_exits_together(self):
        port = _port_from_config()
        host = "127.0.0.1"
        if _port_open(host, port):
            self.skipTest(f"port {port} already in use; close the panel before E2E test")
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        output_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(PROJECT_DIR / "main.py")],
            cwd=str(PROJECT_DIR),
            stdin=subprocess.PIPE,
            stdout=output_file,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )

        def _output() -> str:
            try:
                output_file.flush()
                output_file.seek(0)
                return output_file.read()
            except Exception:
                return ""

        def _terminate_tree():
            if proc.poll() is not None:
                return
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True, timeout=10,
                    )
                else:
                    proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                pass

        try:
            deadline = time.time() + 150
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    self.fail(f"CLI 提前退出：{_output()[-2000:]}")
                try:
                    stats = _get_json(f"http://{host}:{port}/api/stats")
                    if stats.get("core_ready"):
                        ready = True
                        break
                except Exception:
                    pass
                time.sleep(1.0)
            self.assertTrue(ready, "内嵌面板没有在 150 秒内就绪")

            pages = _get_json(f"http://{host}:{port}/api/panel/pages")
            self.assertTrue(pages.get("ok"))

            self.assertIsNotNone(proc.stdin)
            proc.stdin.write("exit\n")
            proc.stdin.flush()
            code = proc.wait(timeout=45)
            output = _output()
            self.assertEqual(code, 0, f"CLI 退出码 {code}：{output[-2000:]}")

            deadline = time.time() + 15
            while time.time() < deadline and _port_open(host, port):
                time.sleep(0.3)
            self.assertFalse(_port_open(host, port), "CLI 退出后内嵌面板端口仍然打开")

            if os.name == "nt":
                probe = (
                    "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                    "Where-Object { $_.CommandLine -match 'spawn_main' -and "
                    "$_.CommandLine -match 'Nascence_Huiye' } | "
                    "Select-Object -ExpandProperty ProcessId"
                )
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", probe],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(
                    result.stdout.strip(), "",
                    f"CLI 退出后残留 multiprocessing 子进程：{result.stdout.strip()}",
                )
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            _terminate_tree()
            try:
                output_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
