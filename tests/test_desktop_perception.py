import unittest

from plugins.desktop.perception import (
    ElementRegistry,
    build_digest,
    classify_error,
)


def snapshot(elements, text="", hwnd=1, title="测试窗口", nodes=None):
    return {
        "ok": True,
        "hwnd": hwnd,
        "title": title,
        "nodes": nodes if nodes is not None else len(elements),
        "text": text,
        "elements": elements,
        "diff": "",
    }


class PerceptionTest(unittest.TestCase):
    def test_stable_ids_survive_new_snapshot(self):
        registry = ElementRegistry()
        first = snapshot([
            {"ref": "r1", "role": "Button", "name": "发送", "value": "",
             "actions": ["invoke"], "automation_id": "sendBtn", "bounds": [1, 2, 3, 4],
             "enabled": True, "depth": 2},
        ])
        build_digest(first, registry)
        sid = registry.resolve("e1").sid
        second = snapshot([
            {"ref": "r9", "role": "Button", "name": "发送", "value": "",
             "actions": ["invoke"], "automation_id": "sendBtn", "bounds": [1, 2, 3, 4],
             "enabled": True, "depth": 2},
        ])
        build_digest(second, registry)
        record = registry.resolve(sid)
        self.assertIsNotNone(record)
        self.assertEqual(record.ref, "r9")

    def test_digest_drops_empty_containers_and_keeps_text(self):
        registry = ElementRegistry()
        snap = snapshot([
            {"ref": "p1", "role": "Pane", "name": "", "value": "",
             "actions": ["expand"], "automation_id": "", "bounds": None,
             "enabled": True, "depth": 1},
            {"ref": "b1", "role": "Button", "name": "发送", "value": "",
             "actions": ["invoke"], "automation_id": "", "bounds": [1, 2, 3, 4],
             "enabled": True, "depth": 2},
            {"ref": "t1", "role": "Text", "name": "午饭吃了吗", "value": "",
             "actions": [], "automation_id": "", "bounds": None,
             "enabled": True, "depth": 2},
        ], text="raw tree")
        digest = build_digest(snap, registry)
        self.assertIn("Button \"发送\"", digest)
        self.assertIn("午饭吃了吗", digest)
        self.assertNotIn("Pane \"\"", digest)

    def test_empty_tree_gives_actionable_hint(self):
        registry = ElementRegistry()
        digest = build_digest(snapshot([], text="[窗口] QQ"), registry)
        self.assertIn("没有可操作控件", digest)

    def test_error_classification(self):
        self.assertEqual(classify_error({"error": "引用无效或已过期"})["error_class"], "stale_ref")
        self.assertEqual(classify_error({"error": "没有目标窗口"})["error_class"], "window_not_found")
        self.assertEqual(classify_error({"error": "控件不可用"})["error_class"], "disabled")
        self.assertEqual(classify_error("请求超时")["error_class"], "timeout")


if __name__ == "__main__":
    unittest.main()
