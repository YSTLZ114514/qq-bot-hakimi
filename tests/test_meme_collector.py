import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from plugins import hakimi_memes, meme_collector
from webui import stores


class MemeCollectorTests(unittest.TestCase):
    def test_collect_reuse_rename_and_capacity(self):
        rows = [
            {"label": name, "src": "media/" + key * 64 + ".gif", "bytes": 16}
            for name, key in [("摸鱼", "a"), ("吃瓜", "b")]
        ]
        image = b"GIF89a" + b"\0" * 10
        def fetch(path, limit):
            return json.dumps(rows).encode() if path.startswith("catalog/") else image

        collector = meme_collector.MemeCollector()
        with tempfile.TemporaryDirectory() as folder:
            index = os.path.join(folder, "stickers_index.json")
            with patch.multiple(stores, MEME_DIR=folder, MEME_INDEX_PATH=index), patch.multiple(
                hakimi_memes, MEME_DIR=folder, INDEX_FILE=index
            ), patch.object(stores, "_sync_sandbox_with_plugins", return_value=(True, "")), patch.object(
                meme_collector, "_fetch", side_effect=fetch
            ), patch.object(meme_collector.bot_plugins, "is_enabled", return_value=True):
                self.assertIn("[[MEME:01]]", collector._collect("摸鱼", 1))
                self.assertEqual(stores.get_meme_file("01")[0], image)
                self.assertEqual(hakimi_memes.resolve_sticker("01")["name"], "摸鱼")
                stores.update_meme("01", {"name": "带薪摸鱼"})
                self.assertIn("[[MEME:01]]", collector._collect("摸鱼", 1))
                with self.assertRaises(stores.StoreError):
                    collector._collect("吃瓜", 1)
                self.assertEqual(stores.list_memes()["total"], 1)
                self.assertIn("没有匹配", collector._collect("未知词", 1))

    def test_response_hides_tag_and_returns_outcome_to_original_chat(self):
        collector = meme_collector.MemeCollector()
        ctx = {"is_group": True, "group_id": "12"}
        done = threading.Event()
        remember = collector._remember
        def notify(chat, notice):
            remember(chat, notice)
            done.set()
        with patch.object(collector, "_collect", return_value="收藏成功") as collect, patch.object(
            collector, "_remember", side_effect=notify
        ):
            result = collector.on_response_postprocess("我找找 [[QQ:COLLECT_MEME:猫 吃瓜]]", ctx, {})
            self.assertEqual(result, "我找找")
            self.assertTrue(done.wait(2))
            collect.assert_called_once_with("猫 吃瓜", 100)
            self.assertNotIn("收藏成功", "".join(collector.on_prompt_sections({"sender_id": "12"}, {})))
            self.assertIn("收藏成功", "".join(collector.on_prompt_sections(ctx, {})))
