import unittest

from honyaku import core


class Japanese(unittest.TestCase):
    def test_detect(self):
        for s in ("ドドド", "先輩", "々", "ｱｲｳ"):
            self.assertTrue(core.has_japanese(s), s)
        for s in ("HELLO", "!!!", "123", "…"):
            self.assertFalse(core.has_japanese(s), s)


class Reply(unittest.TestCase):
    def test_parse_variants(self):
        text = "<think>hmm</think><|1|> Hey!\n<2>Wait...\n< |3| >Huh?\n<|1|>dup"
        self.assertEqual(core.parse_reply(text), {1: "Hey!", 2: "Wait...", 3: "Huh?"})

    def test_parse_json_answer(self):
        text = 'Sure: {"1": " Hey! ", "3": "Huh?", "x": "no", "4": ""}'
        self.assertEqual(core.parse_reply(text), {1: "Hey!", 3: "Huh?"})

    def test_parse_lost_closing_bracket_and_hearts(self):
        text = "<|1|>I <3 you\n<|2|Next line\n<2|0|>odd"
        self.assertEqual(core.parse_reply(text)[1], "I <3 you")
        self.assertEqual(core.parse_reply(text)[2], "Next line\n<2|0|>odd")

    def test_answer_schema(self):
        sch = core.answer_schema([0, 2])
        self.assertEqual(sch["required"], ["1", "3"])
        self.assertFalse(sch["additionalProperties"])

    def test_room_hint_by_source_text(self):
        msgs = core.build_messages(["おい", "待て"], [0, 1], core.History(), room={"待て": 12})
        self.assertIn("Room for each line, in characters (roughly): 2: 12", msgs[1]["content"])
        self.assertIn("JSON object", msgs[0]["content"])
        lines = core.build_messages(["おい"], [0], core.History(), json_answer=False)
        self.assertIn("<|n|>translation", lines[0]["content"])


class Messages(unittest.TestCase):
    def test_only_japanese_ids_and_original_numbers(self):
        lines = ["MENU", "おい", "待て"]
        msgs = core.build_messages(lines, [1, 2], core.History())
        user = msgs[1]["content"]
        self.assertIn("<|2|>おい\n<|3|>待て", user)
        self.assertNotIn("MENU", user)

    def test_image_glossary_honorifics(self):
        msgs = core.build_messages(["おい"], [0], core.History(), glossary="# x\nキャロット = Carrot",
                                   honorifics="drop", image_url="data:image/jpeg;base64,AA")
        self.assertIn("Carrot", msgs[0]["content"])
        self.assertIn("Localize honorifics", msgs[0]["content"])
        self.assertEqual(msgs[1]["content"][0]["type"], "image_url")


class Split(unittest.TestCase):
    def test_shares(self):
        self.assertEqual(core.split_lines(list(range(5)), 3), [list(range(5))])        # too few to split
        self.assertEqual(core.split_lines(list(range(12)), 3), [list(range(6)), list(range(6, 12))])
        self.assertEqual([len(x) for x in core.split_lines(list(range(21)), 3)], [7, 7, 7])
        self.assertEqual(core.split_lines(list(range(21)), 1), [list(range(21))])

    def test_share_sees_whole_page(self):
        msgs = core.build_messages(["あ", "い", "う"], [2], core.History(), page=[0, 1, 2])
        self.assertIn("All lines on this page (context only):\n<|1|>あ\n<|2|>い\n<|3|>う", msgs[1]["content"])
        self.assertIn("Translate these lines from the current page:\n<|3|>う", msgs[1]["content"])


class Settings(unittest.TestCase):
    def test_broken_file_falls_back_to_defaults_with_an_error(self):
        import tempfile
        from pathlib import Path

        from honyaku import config
        with tempfile.TemporaryDirectory() as d:
            old = config.CONFIG_DIR
            config.CONFIG_DIR = Path(d)
            try:
                (Path(d) / "config.toml").write_text('[llm]\nvision = true\nvision = false\n')
                cfg = config.load()
                self.assertIn("line 3", cfg["error"])
                self.assertEqual(cfg["llm"]["url"], config.DEFAULTS["llm"]["url"])
                (Path(d) / "config.toml").write_text('[llm]\nmodel = "m"\n')
                cfg = config.load()
                self.assertNotIn("error", cfg)
                self.assertEqual(cfg["llm"]["model"], "m")
            finally:
                config.CONFIG_DIR = old


class HistoryTest(unittest.TestCase):
    def test_limits_and_dedupe(self):
        h = core.History(max_pages=2)
        h.add(core.Page(["a"], ["A"]))
        h.add(core.Page(["b"], ["B"]))
        h.add(core.Page(["b"], ["B2"]))   # same page again replaces
        h.add(core.Page(["c"], ["C"]))
        self.assertEqual([p.target for p in h.pages], [["B2"], ["C"]])
        self.assertIn("b  =>  B2", h.render())

    def test_char_budget_keeps_newest(self):
        h = core.History(max_pages=3, max_chars=20)
        h.add(core.Page(["x" * 30], ["old"]))
        h.add(core.Page(["new"], ["NEW"]))
        self.assertEqual(h.render(), "new  =>  NEW")


class EngineConfig(unittest.TestCase):
    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1600).to_bytes(4, "big") + (1000).to_bytes(4, "big")

    def test_image_size(self):
        self.assertEqual(core.image_size(self.PNG), (1600, 1000))
        self.assertEqual(core.image_size(b"P6\n3840 2160\n255\n" + bytes(9)), (3840, 2160))
        self.assertEqual(core.image_size(b"P6\n# grim\n1440 2560\n255\n"), (1440, 2560))
        with self.assertRaises(ValueError):
            core.image_size(b"GIF89a" + bytes(30))

    def test_upscale_small_only(self):
        base = {"upscale": {"upscaler": "esrgan", "upscale_ratio": None}, "ocr": {"ocr": "48px"}}
        self.assertEqual(core.engine_config(base, 1000, 1400)["upscale"]["upscale_ratio"], 2)
        self.assertIsNone(core.engine_config(base, 2000, 1400)["upscale"]["upscale_ratio"])
        self.assertIsNone(core.engine_config(base, 1000, 0)["upscale"]["upscale_ratio"])
        self.assertIsNone(base["upscale"]["upscale_ratio"])  # base left unchanged


class Monitors(unittest.TestCase):
    def test_rotation_and_scale(self):
        m = {"width": 2560, "height": 1440, "scale": 1.0}
        self.assertEqual(core.monitor_logical_size({**m, "transform": 0}), (2560, 1440))
        self.assertEqual(core.monitor_logical_size({**m, "transform": 1}), (1440, 2560))  # portrait
        self.assertEqual(core.monitor_logical_size({**m, "transform": 2}), (2560, 1440))
        self.assertEqual(core.monitor_logical_size({**m, "transform": 7}), (1440, 2560))
        self.assertEqual(core.monitor_logical_size({"width": 3840, "height": 2160, "scale": 1.5}), (2560, 1440))


if __name__ == "__main__":
    unittest.main()
