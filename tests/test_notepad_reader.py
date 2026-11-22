import unittest

from plugins.desktop.notepad import NotepadReader


class FakeBackend:
    def __init__(self, lines=100):
        self.text = "\n".join(f"第{i}行内容" for i in range(1, lines + 1))

    def snapshot(self, window, **kwargs):
        return {
            "elements": [{
                "ref": "r1", "role": "Edit", "name": "文本编辑器",
                "value": self.text[:120], "actions": ["setValue"],
                "automation_id": "", "bounds": [0, 0, 1000, 400],
                "enabled": True, "depth": 2,
            }],
        }

    def element_value(self, ref):
        return {"ok": True, "value": self.text}

    def element_text(self, ref):
        return {"ok": False}

    def element_rect(self, ref):
        return {"ok": True, "ref": ref, "left": 0, "top": 0,
                "right": 1000, "bottom": 400, "x": 500, "y": 200}

    def element_native_handle(self, ref):
        return {"ok": True, "hwnd": 0}


class NotepadReaderTest(unittest.TestCase):
    def test_pages_by_window_height(self):
        reader = NotepadReader(backend=FakeBackend(100))
        first = reader.read_page(1, page=1)
        self.assertTrue(first["ok"])
        self.assertEqual(first["page"], 1)
        self.assertEqual(first["total_lines"], 100)
        self.assertGreater(first["page_lines"], 10)
        self.assertIn("第1行内容", first["content"])
        self.assertIn("第100行内容", reader.read_page(1, page=first["pages"])["content"])

    def test_explicit_page_size(self):
        reader = NotepadReader(backend=FakeBackend(25))
        page = reader.read_page(1, page=1, page_lines=10)
        self.assertEqual(page["page_lines"], 10)
        self.assertEqual(page["pages"], 3)
        self.assertEqual(len(page["content_lines"]), 10)
        second = reader.read_page(1, page=2, page_lines=10)
        self.assertIn("第11行内容", second["content"])
        self.assertNotIn("第1行内容", second["content"])

    def test_current_page_uses_first_visible_line(self):
        reader = NotepadReader(backend=FakeBackend(100))
        reader._first_visible_line = lambda ref: 25
        page = reader.read_page(1, page=1, current_page=True)
        self.assertGreater(page["page"], 1)

    def test_missing_edit(self):
        class EmptyBackend(FakeBackend):
            def snapshot(self, window, **kwargs):
                return {"elements": []}
        result = NotepadReader(backend=EmptyBackend()).read_page(1, page=1)
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
