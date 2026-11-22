import unittest
from unittest import mock

from plugins.desktop import agents


class FakeQQ:
    def __init__(self):
        self.content = "夜鹭：午饭吃了吗\n我：还没"

    async def read_current(self):
        return {"ok": True, "conversation": "夜鹭", "content": self.content}

    async def open_conversation(self, name):
        return {"ok": True, "conversation": name, "content": self.content}


class AgentsTest(unittest.TestCase):
    def test_chat_agent_routing(self):
        agent = agents.ChatAgent()
        self.assertTrue(agent.can_handle("看看QQ里夜鹭说了什么"))
        self.assertTrue(agent.can_handle("读一下当前聊天，总结未读"))
        self.assertFalse(agent.can_handle("把链接发给QQ"))
        self.assertFalse(agent.can_handle("看看QQ音乐在放什么"))

    def test_chat_agent_reads_current(self):
        with mock.patch.object(agents, "_running_plugin", return_value=FakeQQ()), \
             mock.patch("core.apps.APP_CONTEXT.remember"):
            result = agents.ChatAgent().run(None, "看看现在QQ聊天里说了什么")
        self.assertIsNotNone(result)
        self.assertTrue(result["ok"])
        self.assertIn("午饭吃了吗", result["summary"])
        self.assertTrue(result.get("content_lines"))

    def test_url_agent_opens_link(self):
        task = "打开 https://example.com/page 看看"
        agent = agents.UrlOpenAgent()
        self.assertTrue(agent.can_handle(task))
        with mock.patch.object(agents.webbrowser, "open", return_value=True) as opener:
            result = agent.run(None, task)
        self.assertTrue(result["ok"])
        opener.assert_called_once()

    def test_try_agents_falls_through(self):
        self.assertIsNone(agents.try_agents(None, "打开记事本"))


if __name__ == "__main__":
    unittest.main()
