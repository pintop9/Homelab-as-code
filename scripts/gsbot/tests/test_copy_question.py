"""Offsite box on: after 📥 in /dl or 🏹 Hunt the bot asks "copy to the Pi, or seed only?".
Copy = the usual sb-* category (the offsite box sync copies it home); seed only = a seed-only category
(DL_SEED_CATEGORY for /dl, HUNT_CATEGORY for Hunt) that's never copied. Hunt shows seed only first."""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import torrent2 as t


def res(title, **kw):
    return dict({"title": title, "size": 10, "seeders": 5, "link": f"http://jackett/dl/x/{title}"}, **kw)


class Add(unittest.TestCase):
    def add(self, r, offsite_on=True, **kw):
        with mock.patch.object(t, "offsite_adds_on", return_value=offsite_on), \
                mock.patch.object(t, "_get_offsite_qbit", return_value=mock.Mock()), \
                mock.patch.object(t, "_get_qbit", return_value=mock.Mock()), \
                mock.patch.object(t, "_qbit_add_to", return_value={"ok": True}) as add:
            out = t._qbit_add_verified(r, save_path=kw.pop("save_path", None), category=None,
                                       verify_seconds=0, **kw)
        return out, add

    def test_seed_only_dl_grab_goes_to_the_seed_category(self):
        out, add = self.add(res("A"), seed_only=True)
        self.assertTrue(out["ok"])
        self.assertEqual(add.call_args[0][2], t.DL_SEED_CATEGORY)

    def test_copy_dl_grab_unchanged(self):
        _, add = self.add(res("A"), seed_only=False, save_path=t.QBIT_MOVIES_PATH)
        self.assertEqual(add.call_args[0][2], "sb-movies")

    def test_seed_only_needs_the_offsite(self):
        out, add = self.add(res("A"), offsite_on=False, seed_only=True)
        self.assertFalse(out["ok"])
        self.assertIn("offsite", out["error"])
        add.assert_not_called()

    def test_hunt_copied_to_the_pi(self):
        r = res("A", offsite_category="px-hunt", checked_at=time.time())
        _, add = self.add(r, seed_only=False, save_path=t.QBIT_SHOWS_PATH)
        self.assertEqual(add.call_args[0][2], "sb-shows")

    def test_hunt_copy_still_refuses_a_stale_list(self):
        r = res("A", offsite_category="px-hunt", checked_at=time.time() - 3600)
        out, add = self.add(r, seed_only=False)
        self.assertFalse(out["ok"])
        add.assert_not_called()

    def test_hunt_seed_only_keeps_its_category(self):
        r = res("A", offsite_category="px-hunt", checked_at=time.time())
        _, add = self.add(r, seed_only=True)
        self.assertEqual(add.call_args[0][2], "px-hunt")



class AlreadyOnTheOffsite(unittest.TestCase):
    """The same release grabbed again: seed only before, 📥 copy to the Pi now → it moves to the copy
    category, else the sync (which never copies seed-only categories) would leave it there."""
    def run_add(self, old_cat, cat, seed_cats=frozenset({"px-hunt", "seed"})):
        qb = mock.Mock()
        qb.info.return_value = [{"hash": "a" * 40, "name": "X", "category": old_cat, "progress": 1}]
        r = {"title": "X", "magnet": "magnet:?xt=urn:btih:" + "a" * 40, "private": True}
        with mock.patch.object(t, "seed_only_categories", return_value=set(seed_cats)):
            out = t._qbit_add_to(qb, r, cat, "", 0)
        qb.add.assert_not_called()
        return out, qb

    def test_seed_only_moves_to_the_copy_category(self):
        out, qb = self.run_add("px-hunt", "sb-movies")
        qb._call.assert_called_once_with("/api/v2/torrents/setCategory",
                                         {"hashes": "a" * 40, "category": "sb-movies"})
        self.assertTrue(out["duplicate"])
        self.assertEqual(out["torrent"]["category"], "sb-movies")

    def test_copy_category_or_seed_again_unchanged(self):
        for old, new in (("sb-movies", "sb-shows"), ("seed", "px-hunt"), ("seed", "seed")):
            out, qb = self.run_add(old, new)
            qb._call.assert_not_called()
            self.assertEqual(out["method"], "existing")

    def test_seed_only_categories_from_offsite_env(self):
        import os, tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write('OFFSITE_SEED_ONLY="keep, px-hunt"   # mine\n')
        self.addCleanup(os.remove, fh.name)
        with mock.patch.object(t, "OFFSITE_ENV", fh.name):
            self.assertEqual(t.seed_only_categories(), {"keep", "px-hunt", t.DL_SEED_CATEGORY})
        with mock.patch.object(t, "OFFSITE_ENV", fh.name + ".missing"):
            self.assertEqual(t.seed_only_categories(), {"px-hunt", "seed", t.DL_SEED_CATEGORY})


class BatchCategory(unittest.TestCase):
    def test_answers(self):
        e = {"results": [res("A"), res("H", offsite_category="px-hunt")]}
        self.assertEqual(t._batch_seed_category(dict(e, seed_only=None), [0]), "")
        self.assertEqual(t._batch_seed_category(dict(e, seed_only=None), [1]), "px-hunt")
        self.assertEqual(t._batch_seed_category(dict(e, seed_only=True), [0]), t.DL_SEED_CATEGORY)
        self.assertEqual(t._batch_seed_category(dict(e, seed_only=True), [1]), "px-hunt")
        self.assertEqual(t._batch_seed_category(dict(e, seed_only=False), [1]), "")


class Question(unittest.TestCase):
    def labels(self, kb):
        return [b.text for row in kb.inline_keyboard for b in row]

    def test_order_and_size(self):
        e = {"results": [res("A"), res("H", offsite_category="px-hunt")]}
        text, kb = t._copy_question_view("tg", e, [0])
        self.assertIn("Copy it to the Pi?", text)
        self.assertEqual(self.labels(kb)[:2], ["📥 Copy to the Pi", "🌱 Seed only"])
        _, kb = t._copy_question_view("tg", e, [1])
        self.assertEqual(self.labels(kb)[:2], ["🌱 Seed only", "📥 Copy to the Pi"])
        self.assertTrue(all(len(b.callback_data.encode()) <= 64 for row in kb.inline_keyboard for b in row))

    def run_cb(self, data, entry, offsite_on=True):
        edits = []

        async def edit(query, text, **kw):
            edits.append((text, kw.get("reply_markup")))
        query = SimpleNamespace(data=data, message=SimpleNamespace(chat_id=1, message_id=2, chat=None))
        upd = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=0))
        ctx = SimpleNamespace(user_data={t.PENDING_KEY: {"tg": entry}}, bot=SimpleNamespace(),
                              application=SimpleNamespace(create_task=lambda c: c.close()))
        sent = mock.AsyncMock()
        with mock.patch.object(t, "offsite_adds_on", return_value=offsite_on), \
                mock.patch.object(t, "qbit_is_configured", return_value=True), \
                mock.patch.object(t, "_safe_answer", mock.AsyncMock()), \
                mock.patch.object(t, "_safe_edit", edit), \
                mock.patch.object(t, "_rerender_results", mock.AsyncMock()) as rerender, \
                mock.patch.object(t, "_send_batch", sent):
            asyncio.run(t.on_dl_callback(upd, ctx))
        return edits, sent, rerender

    def test_download_asks_first_then_sends_the_answer(self):
        e = {"results": [res("A"), res("B")], "selected": [1]}
        edits, sent, _ = self.run_cb("dl:d:tg", e)
        self.assertIn("Copy it to the Pi?", edits[-1][0])
        sent.assert_not_called()
        self.assertFalse(e.get("sending"))
        _, sent, _ = self.run_cb("dl:w:tg:seed", e)
        sent.assert_called_once()
        self.assertEqual(sent.call_args[0][3], [1])
        self.assertIs(e["seed_only"], True)
        self.assertTrue(e["sending"])

    def test_switching_the_folder_asks_again_and_sends_nothing(self):
        e = {"results": [res("A")], "selected": [0], "media_type": "movie", "save_path": t.QBIT_MOVIES_PATH}
        self.run_cb("dl:d:tg", e)
        edits, sent, _ = self.run_cb("dl:w:tg:show", e)
        self.assertIn("📺 Shows", edits[-1][0])
        sent.assert_not_called()
        _, sent, _ = self.run_cb("dl:w:tg:pi", e)
        self.assertEqual(sent.call_args[0][3], [0])
        self.assertEqual(e["results"][0]["save_path"], t.QBIT_SHOWS_PATH)

    def test_back_returns_to_the_list(self):
        e = {"results": [res("A")], "selected": [0]}
        self.run_cb("dl:d:tg", e)
        _, sent, rerender = self.run_cb("dl:w:tg:back", e)
        sent.assert_not_called()
        rerender.assert_called_once()
        self.assertEqual(e["selected"], [0])

    def test_no_question_without_the_offsite(self):
        e = {"results": [res("A")], "selected": [0]}
        edits, sent, _ = self.run_cb("dl:d:tg", e, offsite_on=False)
        self.assertEqual(edits, [])
        sent.assert_called_once()
        self.assertIsNone(e["seed_only"])

    def test_no_question_when_switched_off(self):
        e = {"results": [res("A")], "selected": [0]}
        with mock.patch.object(t, "DL_ASK_COPY", False):
            edits, sent, _ = self.run_cb("dl:d:tg", e)
        self.assertEqual(edits, [])
        sent.assert_called_once()


class Tracking(unittest.TestCase):
    def test_seed_only_view_has_no_folder_move_or_copy_line(self):
        trk = {"items": [{"idx": 0, "title": "A", "status": "ok", "hash": "h", "client": "offsite"}],
               "phase": "track", "path": "/movies_downloads", "seed_only": "seed", "media_type": "movie"}
        text, kb = t._track_view("tg", trk)
        self.assertIn("Offsite box only", text)
        self.assertNotIn("comes home", text)
        self.assertFalse(any("Wrong folder" in b.text for row in kb.inline_keyboard for b in row))


if __name__ == "__main__":
    unittest.main()
