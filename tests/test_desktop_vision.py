import unittest
from unittest import mock

from plugins.desktop import desktop_operator as op


class VisionAndWindowTest(unittest.TestCase):
    def test_screen_token_changes_with_frame(self):
        from PIL import Image

        first = op._screen_token(Image.new("RGB", (120, 80), (255, 255, 255)))
        second = op._screen_token(Image.new("RGB", (120, 80), (0, 0, 0)))
        self.assertTrue(first)
        self.assertNotEqual(first, second)

    def test_button_hint_ignores_generic_continue_verb(self):
        self.assertEqual(op._button_hint("继续玩这个游戏"), "")
        self.assertEqual(op._button_hint("设置一下画面"), "")

    def test_button_hint_accepts_named_or_clicked_buttons(self):
        self.assertEqual(op._button_hint("点击 New Game 进入游戏"), "New Game")
        self.assertEqual(op._button_hint("帮我点一下“继续”"), "继续")
        self.assertEqual(op._button_hint("打开“记事本”"), "")

    def test_new_window_prefers_task_title(self):
        windows = [
            {"hwnd": 2, "title": "Steam", "class": "SDL_app", "visible": True},
            {"hwnd": 3, "title": "魔法少女的魔女审判", "class": "UnityWndClass",
             "visible": True},
        ]
        with mock.patch.object(op.uia, "list_windows", return_value=windows):
            result = op._new_window_after({1}, "打开魔女审判", 1)
        self.assertEqual(result.get("hwnd"), 3)
        self.assertGreater(result.get("score"), 0)

    def test_new_window_ignores_shell_and_old_window(self):
        windows = [
            {"hwnd": 1, "title": "旧窗口", "class": "Notepad", "visible": True},
            {"hwnd": 2, "title": "Program Manager", "class": "Progman",
             "visible": True},
        ]
        with mock.patch.object(op.uia, "list_windows", return_value=windows):
            self.assertEqual(op._new_window_after({1}, "任务", 1), {})

    def test_screenshot_action_returns_vision_description(self):
        fake = {
            "description": "画面中间有“开始游戏”按钮",
            "elements": [{"name": "开始游戏", "cell": "D6", "x": 120, "y": 340}],
        }
        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}), \
             mock.patch.object(op, "_vision_elements_for_window",
                             return_value=fake), \
             mock.patch.object(op.uia, "window_title", return_value="Steam"):
            state = {"left": 2}
            result = op._execute(
                None, None, {"action": "screenshot", "reason": "看 Steam 库"},
                window=123, shot_state=state,
            )
        self.assertTrue(result.get("ok"))
        self.assertIn("开始游戏", result.get("description"))
        self.assertEqual(result.get("elements")[0].get("x"), 120)
        self.assertEqual(state["left"], 1)

    def test_key_action_uses_module_input(self):
        with mock.patch.dict(op.config, {"desktop_allow_synthetic_keys": True}), \
             mock.patch.object(op.desktop_input, "focus_window") as focus, \
             mock.patch.object(op.desktop_input, "press_key",
                               return_value={"ok": True}) as press:
            result = op._execute(
                None, None, {"action": "key", "keys": "enter"}, window=123,
            )
        self.assertTrue(result.get("ok"))
        focus.assert_called_once_with(123)
        press.assert_called_once_with("enter")

    def test_grid_screenshot_returns_clickable_coordinates(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=mock.AsyncMock(
                     return_value='{"description":"标题画面","elements":['
                                  '{"name":"New Game","cell":"C7",'
                                  '"x":0.12,"y":0.92}]}'
                 ),
             ):
            info = op._vision_elements_for_window(123, "进入游戏", "manosaba")
        self.assertEqual(info["description"], "标题画面")
        self.assertEqual(info["elements"][0]["name"], "New Game")
        self.assertEqual(info["elements"][0]["x"], 144)
        self.assertEqual(info["elements"][0]["y"], 736)

    def test_grid_screenshot_parses_plain_lines(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=mock.AsyncMock(
                     return_value="标题画面。\nLoad Game | B7\nNew Game | C7"
                 ),
             ):
            info = op._vision_elements_for_window(123, "进入游戏", "manosaba")
        names = [item["name"] for item in info["elements"]]
        self.assertEqual(names, ["Load Game", "New Game"])
        self.assertEqual(info["elements"][1]["x"], 250)

    def test_deictic_game_task_binds_to_open_game(self):
        windows = [
            {"hwnd": 1, "title": "ZCode", "class": "Chrome_WidgetWin_1",
             "pid": 10, "visible": True, "foreground": True,
             "rect": [0, 0, 800, 600]},
            {"hwnd": 2, "title": "manosaba", "class": "UnityWndClass",
             "pid": 20, "visible": True, "foreground": False,
             "rect": [0, 0, 2560, 1440]},
        ]
        with mock.patch.object(op.uia, "list_windows", return_value=windows), \
             mock.patch.object(op.uia, "foreground_window", return_value=1), \
             mock.patch.object(op.uia, "process_image", return_value=""):
            self.assertEqual(op._best_game_window(), 2)
            self.assertEqual(op._initial_task_window("继续玩这个游戏"), 2)
        self.assertTrue(op._should_skip_deictic_launch(
            "继续玩这个游戏", "Buckshot Roulette", 2,
        ))
        self.assertFalse(op._should_skip_deictic_launch(
            "打开这个游戏《Buckshot》", "Buckshot", 2,
        ))

    def test_list_intent_returns_multiple_buttons(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=mock.AsyncMock(
                     return_value="Auto | A8 Skip（跳过） | J8"
                 ),
             ) as describe:
            info = op._vision_elements_for_window(
                123, "看看这个界面有哪些按钮", "manosaba",
            )
        names = [item["name"] for item in info["elements"]]
        self.assertEqual(names, ["Auto", "Skip（跳过）"])
        self.assertEqual(info["elements"][1]["x"], 950)
        self.assertIn("逐行列出", describe.call_args.kwargs["prompt"])

    def test_read_visual_text_extracts_text_and_summary(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        reply = "这里是囚牢。\nSUMMARY: 少女站在黑板前，画面等待继续。"
        with mock.patch(
            "core.llm_interface.describe_image_from_path",
            new=mock.AsyncMock(return_value=reply),
        ):
            info = op._read_visual_text(image, "继续玩这个游戏", "manosaba")
        self.assertEqual(info["reading_text"], "这里是囚牢。")
        self.assertIn("少女", info["scene_summary"])

    def test_reading_from_compressed_one_line_reply(self):
        info = op._reading_from_reply(
            "322,677 第4列第8行（索引3,7） New Game（开始新游戏） Witch Trial",
            "New Game",
        )
        self.assertIn("New Game", info["reading_text"])
        self.assertNotIn("322,677", info["reading_text"])

    def test_visual_reading_is_published_to_app_context(self):
        with mock.patch(
            "core.apps.APP_CONTEXT.remember_visual"
        ) as remember:
            op._publish_visual_reading(123, {
                "reading_text": "这里是囚牢。",
                "scene_summary": "少女站在黑板前。",
            })
        remember.assert_called_once()
        args = remember.call_args.args
        self.assertEqual(args[1], "这里是囚牢。")
        self.assertEqual(args[2], "少女站在黑板前。")

    def test_visual_mode_needed_for_empty_or_short_tree(self):
        windows = [{
            "hwnd": 1, "title": "manosaba", "class": "UnityWndClass",
            "visible": True, "rect": [0, 0, 800, 600],
        }]
        with mock.patch.object(op.uia, "list_windows", return_value=windows):
            self.assertTrue(op._visual_mode_needed(
                {"elements": [], "text": "[窗口] manosaba"},
                "[控件] 0 个可操作", 1,
            ))
            self.assertFalse(op._visual_mode_needed(
                {"elements": [{"name": "发送"}], "text": "按钮"},
                "[控件] 1 个可操作", 1,
            ))
        with mock.patch.object(op.uia, "list_windows", return_value=[{
            "hwnd": 1, "title": "Progman", "class": "Progman",
            "visible": True, "rect": [0, 0, 800, 600],
        }]):
            self.assertFalse(op._visual_mode_needed({}, "", 1))

    def test_no_hint_screenshot_returns_next_click_point(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=mock.AsyncMock(return_value="640,700\nF8\n推进对话"),
             ):
            info = op._vision_elements_for_window(
                123, "继续玩这个游戏", "manosaba",
            )
        self.assertEqual(info["elements"][0]["name"], "推进对话")
        self.assertEqual(info["elements"][0]["x"], 640)
        self.assertEqual(info["elements"][0]["y"], 700)

    def test_cell_on_grid_line_is_refined_by_crop(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        describe = mock.AsyncMock(side_effect=["C7,C8", "80,45"])
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=describe,
             ):
            info = op._vision_elements_for_window(
                123, "点击 New Game 进入游戏", "manosaba",
            )
        self.assertEqual(describe.await_count, 2)
        self.assertEqual(info["elements"][0]["name"], "New Game")
        self.assertEqual(info["elements"][0]["x"], 230)
        self.assertEqual(info["elements"][0]["y"], 595)

    def test_grid_screenshot_targets_named_button(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=mock.AsyncMock(return_value="C7"),
             ) as describe:
            info = op._vision_elements_for_window(
                123, "点击 New Game 进入游戏", "manosaba",
            )
        self.assertIn("New Game", info["description"])
        self.assertEqual(info["elements"], [{
            "name": "New Game", "cell": "C7", "x": 250, "y": 650,
        }])
        prompt = describe.call_args.kwargs["prompt"]
        self.assertIn("New Game", prompt)
        self.assertIn("像素坐标", prompt)

    def test_grid_screenshot_prefers_pixel_center(self):
        from PIL import Image

        image = Image.new("RGB", (1200, 800), (255, 255, 255))
        with mock.patch.object(op.uia, "window_exists", return_value=True), \
             mock.patch.object(op.uia, "capture_window_visible",
                               return_value=image), \
             mock.patch.object(op.uia, "window_rect",
                               return_value=(0, 0, 1200, 800)), \
             mock.patch.object(op.desktop_input, "focus_window"), \
             mock.patch(
                 "core.llm_interface.describe_image_from_path",
                 new=mock.AsyncMock(return_value="283,610 C7"),
             ):
            info = op._vision_elements_for_window(
                123, "点击 New Game 进入游戏", "manosaba",
            )
        self.assertEqual(info["elements"][0]["name"], "New Game")
        self.assertEqual(info["elements"][0]["cell"], "C7")
        self.assertEqual(info["elements"][0]["x"], 283)
        self.assertEqual(info["elements"][0]["y"], 610)
        self.assertIn("283", info["description"])

    def test_screenshot_action_keeps_task_hint_when_reason_is_generic(self):
        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}), \
             mock.patch.object(
                 op, "_vision_elements_for_window",
                 return_value={"description": "New Game 在 C7",
                               "elements": [{"name": "New Game",
                                             "cell": "C7", "x": 10, "y": 20}]},
             ) as vision, \
             mock.patch.object(op.uia, "window_title", return_value="manosaba"):
            result = op._execute(
                None, None,
                {"action": "screenshot", "reason": "看看界面"},
                window=123, prefer="点击 New Game 进入游戏",
                shot_state={"left": 1},
            )
        self.assertTrue(result.get("ok"))
        self.assertIn("New Game", vision.call_args.args[1])

    def test_auto_vision_when_uia_empty(self):
        empty_snap = {
            "ok": True, "hwnd": 1, "title": "Steam", "nodes": 0,
            "text": "[窗口 w1] Steam — SDL_app", "changed": None, "diff": "",
            "elements": [],
        }
        captured = []

        def fake_call(messages, **kwargs):
            captured.append(messages)
            return '{"action":"fail","summary":"看不到"}'

        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}), \
             mock.patch("plugins.desktop.targets.suggest_names", return_value=[]), \
             mock.patch.object(op, "_snapshot", return_value=empty_snap), \
             mock.patch.object(op.uia, "list_windows", return_value=[
                 {"hwnd": 1, "title": "Steam", "class": "SDL_app",
                  "visible": True, "rect": [0, 0, 800, 600]},
             ]), \
             mock.patch.object(op.uia, "backend", return_value=object()), \
             mock.patch.object(
                 op, "_vision_elements_for_window",
                 return_value={
                     "description": "截图里能看到“开始游戏”按钮",
                     "elements": [{"name": "开始游戏", "x": 300, "y": 500}],
                 },
             ), \
             mock.patch.object(op, "call_api_thinking", side_effect=fake_call):
            op.run_task(
                type("P", (), {
                    "action_llm": lambda self: None,
                    "worker_state": lambda self: {},
                    "on_progress": lambda self, text: None,
                    "_find_app_window": lambda self, name, prefer="": 0,
                })(),
                "看看 Steam 库里有什么", goal_id="test_auto_vision",
            )
        self.assertTrue(captured)
        content = captured[0][1]["content"]
        self.assertIn("【截图识别", content)
        self.assertIn("开始游戏", content)

    def test_screenshot_budget_zero_denies(self):
        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}):
            result = op._execute(
                None, None, {"action": "screenshot"}, window=123,
                shot_state={"left": 0},
            )
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error_class"), "permission_denied")


if __name__ == "__main__":
    unittest.main()
