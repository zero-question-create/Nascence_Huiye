import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plugins.desktop import task_memory
from plugins.desktop.planner import PlanStep, TaskPlan


class TaskMemoryTest(unittest.TestCase):
    def test_remember_and_find_similar_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            with mock.patch.object(task_memory, "MEMORY_FILE", path):
                plan = TaskPlan(
                    goal="打开记事本写一行字",
                    steps=[
                        PlanStep("打开记事本", "看到窗口"),
                        PlanStep("写入文字", "编辑区有字"),
                    ],
                )
                task_memory.remember_plan("打开记事本写一行字", plan)
                found = task_memory.find_plan("打开记事本写一行字")
                self.assertIsNotNone(found)
                self.assertEqual(len(found["steps"]), 2)
                self.assertEqual(found["steps"][0]["text"], "打开记事本")
                self.assertEqual(found["steps"][0]["acceptance"], "看到窗口")

    def test_unrelated_task_not_matched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            with mock.patch.object(task_memory, "MEMORY_FILE", path):
                plan = TaskPlan(goal="打开记事本", steps=[PlanStep("打开记事本")])
                task_memory.remember_plan("打开记事本写一行字", plan)
                self.assertIsNone(task_memory.find_plan("查看任务栏进程名"))


if __name__ == "__main__":
    unittest.main()
