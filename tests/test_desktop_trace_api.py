import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plugins.desktop import trace


class DesktopTraceApiTest(unittest.TestCase):
    def test_group_trace_by_goal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "desktop_trace.jsonl"
            events = [
                {"ts": 100.0, "event": "runtime_goal_start",
                 "goal_id": "g1", "task": "打开记事本"},
                {"ts": 101.0, "event": "step", "goal_id": "g1",
                 "step": 1, "action": "launch"},
                {"ts": 102.0, "event": "receipt", "goal_id": "g1",
                 "state": "running", "step": 1, "step_window": 10,
                 "elapsed": 2.0, "summary": "已打开"},
                {"ts": 103.0, "event": "runtime_goal_end", "goal_id": "g1",
                 "ok": True, "summary": "完成"},
            ]
            path.write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(trace, "TRACE_FILE", path):
                tasks = trace.read_trace_tasks(limit=10)
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task["goal_id"], "g1")
        self.assertEqual(task["state"], "done")
        self.assertEqual(task["task"], "打开记事本")
        self.assertGreaterEqual(len(task["events"]), 3)
        self.assertTrue(any("第1步" in item["label"] for item in task["events"]))


if __name__ == "__main__":
    unittest.main()
