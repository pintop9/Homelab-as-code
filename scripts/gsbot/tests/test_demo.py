"""Demo mode: real handlers never run while it is on, held alerts arrive after it."""
import json
import unittest.mock
import time
import unittest
from html.parser import HTMLParser

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

import demo

CHAT = 4242
USER = {"id": 4242, "is_bot": False, "first_name": "Owner"}


class FakeBot(demo.DemoAwareBot):
    """Records what would go to Telegram instead of sending it."""

    def __init__(self):
        super().__init__("123:abc")
        with self._unfrozen():
            self.posts = []
            self._mid = 100

    async def _do_post(self, endpoint, data, **kwargs):
        if endpoint == "getMe":
            return {"id": 1, "is_bot": True, "first_name": "Bot", "username": "pibot"}
        self.posts.append((endpoint, dict(data)))
        if endpoint in ("sendMessage", "editMessageText"):
            return {"message_id": 100 + len(self.posts), "date": int(time.time()), "text": data.get("text", ""),
                    "chat": {"id": CHAT, "type": "private"}}
        return True

    def texts(self, endpoint="sendMessage"):
        return [d.get("text", "") for e, d in self.posts if e == endpoint]


class _Balanced(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f"unbalanced </{tag}>"
        self.stack.pop()


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # the test user is the owner, whatever TELEGRAM_ALLOWED_USER_ID the runner has set
        owner = unittest.mock.patch.object(demo, "OWNER_ID", USER["id"])
        owner.start()
        self.addCleanup(owner.stop)
        demo._ACTIVE.clear()
        demo._HELD.clear()
        self.bot = FakeBot()
        self.app = Application.builder().bot(self.bot).updater(None).build()
        self.real = []

        async def real(update, context):
            self.real.append(update)

        demo.register(self.app)
        self.app.add_handler(MessageHandler(filters.ALL, real))
        self.app.add_handler(CallbackQueryHandler(real))
        await self.app.initialize()
        self.n = 0

    async def asyncTearDown(self):
        await self.app.shutdown()

    async def send(self, text):
        self.n += 1
        msg = {"message_id": self.n, "date": int(time.time()), "chat": {"id": CHAT, "type": "private"},
               "from": USER, "text": text}
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        await self.app.process_update(Update.de_json({"update_id": self.n, "message": msg}, self.bot))

    async def tap(self, data):
        self.n += 1
        cq = {"id": str(self.n), "from": USER, "chat_instance": "x", "data": data,
              "message": {"message_id": 1, "date": int(time.time()),
                          "chat": {"id": CHAT, "type": "private"}, "text": "old"}}
        await self.app.process_update(Update.de_json({"update_id": self.n, "callback_query": cq}, self.bot))

    async def test_real_handlers_run_only_when_demo_is_off(self):
        await self.send("/status")
        self.assertEqual(len(self.real), 1)
        await self.send("/demo")
        self.assertTrue(demo.is_on(CHAT))
        for t in ("/status", "/claude rm -rf", "/downloads", "hello", "📡 Status", "/dl dune"):
            await self.send(t)
        for d in ("dl:x:1", "cat:system", "mn:old", "dm:svc"):
            await self.tap(d)
        self.assertEqual(len(self.real), 1, "a real handler ran during the demo")
        self.assertTrue(any("isn't part of the demo" in t for t in self.bot.texts()))
        await self.send("/demo")
        self.assertFalse(demo.is_on(CHAT))
        await self.send("/status")
        self.assertEqual(len(self.real), 2)

    async def test_alerts_are_held_and_delivered_after(self):
        await self.send("/demo")
        await self.bot.send_message(CHAT, "💾 /storage/shows passed 90%")      # a job, not the demo
        await self.bot.send_message(999, "other chat")                         # not in demo: goes out
        self.assertNotIn("💾 /storage/shows passed 90%", self.bot.texts())
        self.assertIn("other chat", self.bot.texts())
        await self.tap("dm:x")
        texts = self.bot.texts()
        self.assertIn("💾 /storage/shows passed 90%", texts)
        self.assertTrue(any("held during the demo" in t for t in texts))

    async def test_every_button_renders(self):
        await self.send("/demo")
        seen, todo = set(), ["dm:h"]
        while todo:
            data = todo.pop()
            if data in seen or data == "dm:x":
                continue
            seen.add(data)
            before = len(self.bot.posts)
            await self.tap(data)
            for endpoint, payload in self.bot.posts[before:]:
                if endpoint not in ("sendMessage", "editMessageText"):
                    continue
                text = payload["text"]
                self.assertLess(len(text), 4096, data)
                self.assertNotRegex(text, r"&(?!(amp|lt|gt|quot);)", data)   # Telegram rejects a bare &
                p = _Balanced()
                p.feed(text)
                self.assertEqual(p.stack, [], data)
                kb = payload.get("reply_markup")
                kb = kb.to_dict() if hasattr(kb, "to_dict") else (json.loads(kb) if kb else {})
                for row in kb.get("inline_keyboard", []):
                    for b in row:
                        if b["callback_data"].startswith("dm:") and not b["callback_data"].startswith("dm:ta:d"):
                            todo.append(b["callback_data"])
        self.assertGreater(len(seen), 40)
        self.assertEqual(self.real, [])

    async def test_search_then_download_adds_a_torrent(self):
        await self.send("/demo")
        await self.send("/dl dune part two")
        state = demo._ACTIVE[CHAT]
        n = len(state.torrents)
        old = state.search_id
        await self.send("/dl the bear")
        await self.tap(f"dm:g:{old}:0")             # a button from the first, older results
        self.assertEqual(len(state.torrents), n)
        await self.tap(f"dm:g:{state.search_id}:0")    # asks first: copy to the Pi, or seed only
        self.assertEqual(len(state.torrents), n)
        await self.tap(f"dm:gk:{old}:0:pi")
        self.assertEqual(len(state.torrents), n)
        await self.tap(f"dm:gk:{state.search_id}:0:pi")
        self.assertEqual(len(state.torrents), n + 1)
        self.assertTrue(state.torrents[0]["name"].startswith("The.Bear"))
        await self.tap(f"dm:gk:{state.search_id}:1:seed")
        self.assertEqual(state.torrents[0]["cat"], "seed")

    async def test_vpn_short_names(self):
        await self.send("/demo")
        await self.send("/vpn uk")
        self.assertEqual(demo._ACTIVE[CHAT].vpn_country, "United Kingdom")

    async def test_held_alerts_survive_a_failed_header(self):
        await self.send("/demo")
        await self.bot.send_message(CHAT, "alert 1")
        calls = []
        real = demo.DemoAwareBot.send_message

        async def flaky(bot, chat_id, text, **kw):
            calls.append(text)
            if "held during the demo" in text:
                from telegram.error import NetworkError
                raise NetworkError("boom")
            return await real(bot, chat_id, text, **kw)

        demo._ACTIVE.pop(CHAT)
        with unittest.mock.patch.object(FakeBot, "send_message", flaky):
            await demo._flush_held(self.bot, CHAT)
        self.assertIn("alert 1", calls)
        self.assertNotIn(CHAT, demo._HELD)

    async def test_demo_refused_without_the_holding_bot(self):
        from telegram.ext import ExtBot

        class PlainBot(ExtBot):
            async def _do_post(self, endpoint, data, **kwargs):
                return await FakeBot._do_post(self.fake, endpoint, data, **kwargs)

        plain = PlainBot("123:abc")
        with plain._unfrozen():
            plain.fake = self.bot
        app = Application.builder().bot(plain).updater(None).build()
        demo.register(app)
        await app.initialize()
        msg = {"message_id": 1, "date": int(time.time()), "chat": {"id": CHAT, "type": "private"},
               "from": USER, "text": "/demo", "entities": [{"type": "bot_command", "offset": 0, "length": 5}]}
        await app.process_update(Update.de_json({"update_id": 1, "message": msg}, plain))
        await app.shutdown()
        self.assertFalse(demo.is_on(CHAT))
        self.assertTrue(any("unavailable" in t for t in self.bot.texts()))


if __name__ == "__main__":
    unittest.main()
