import unittest

from honyaku import core


class Japanese(unittest.TestCase):
    def test_detect(self):
        for s in ("ドドド", "先輩", "々", "ｱｲｳ"):
            self.assertTrue(core.has_japanese(s), s)
        for s in ("HELLO", "!!!", "123", "…"):
            self.assertFalse(core.has_japanese(s), s)


class Reply(unittest.TestCase):
    @staticmethod
    def texts(parsed):
        return {k: v.text for k, v in parsed.items()}

    def test_parse_variants(self):
        text = "<think>hmm</think><|1|> Hey!\n<2>Wait...\n< |3| >Huh?\n<|1|>dup"
        self.assertEqual(self.texts(core.parse_reply(text)), {1: "Hey!", 2: "Wait...", 3: "Huh?"})

    def test_parse_json_answer(self):
        text = 'Sure: {"1": " Hey! ", "3": "Huh?", "x": "no", "4": ""}'
        self.assertEqual(self.texts(core.parse_reply(text)), {1: "Hey!", 3: "Huh?"})

    def test_parse_answer_objects(self):
        text = ('{"1": {"src": "おい", "en": "Hey!", "kind": "speech"},'
                ' "2": {"src": "予約", "en": "Pre-order period", "kind": "plain"},'
                ' "3": {"src": "ドド", "en": "RUMBLE", "kind": "loud"}, "4": {"src": "x", "en": "", "kind": "sfx"}}')
        got = core.parse_reply(text)
        self.assertEqual(self.texts(got), {1: "Hey!", 2: "Pre-order period", 3: "RUMBLE"})
        self.assertEqual([got[1].kind, got[2].kind, got[3].kind], ["speech", "plain", "speech"])  # unknown kind
        self.assertEqual(got[2].src, "予約")

    def test_parse_answer_arrays(self):
        got = core.parse_reply('{"1": ["おい", "Hey!", "speech"], "2": ["予約期間", "Pre-order period", "plain"],'
                               ' "3": ["x", "", "sfx"], "4": ["a", "b"]}')
        self.assertEqual(self.texts(got), {1: "Hey!", 2: "Pre-order period", 3: ""})  # empty: nothing to letter
        self.assertEqual((got[2].kind, got[2].src), ("plain", "予約期間"))

    def test_parse_found_text(self):
        got = core.parse_found('{"texts": [["管狐のモナカ", 30, 50, 130, 950], ["Sale", 0, 0, 10, 10],'
                               ' ["ここ", 500, 500, 500, 600], ["特典", 400, 900, 550, 960]]}')
        self.assertEqual(got, [("管狐のモナカ", 0.05, 0.03, 0.95, 0.13), ("特典", 0.9, 0.4, 0.96, 0.55)])
        self.assertEqual(core.parse_found("not json"), [])
        cut = '{"texts": [["特典", 400, 900, 550, 960], ["特典", 400, 900, 550, 960], ["パチ", 10, 10, 20, 2'
        self.assertEqual(core.parse_found(cut), [("特典", 0.9, 0.4, 0.96, 0.55)])  # cut off, repeated
        loop = '{"texts": [' + ", ".join(f'["メェー", {i}, 10, {i + 5}, 20]' for i in range(10, 70, 10)) + "]}"
        self.assertEqual(len(core.parse_found(loop)), 2)
        self.assertEqual(core.find_schema()["required"], ["texts"])

    def test_parse_lost_closing_bracket_and_hearts(self):
        text = "<|1|>I <3 you\n<|2|Next line\n<2|0|>odd"
        self.assertEqual(core.parse_reply(text)[1].text, "I <3 you")
        self.assertEqual(core.parse_reply(text)[2].text, "Next line\n<2|0|>odd")

    def test_answer_schema(self):
        sch = core.answer_schema([0, 2])
        self.assertEqual(sch["required"], ["1", "3", "names"])
        self.assertFalse(sch["additionalProperties"])
        item = sch["properties"]["1"]
        self.assertEqual(item["type"], "array")
        self.assertEqual(item["prefixItems"][0]["maxLength"], 4)
        self.assertIn("plain", item["prefixItems"][2]["enum"])

    def test_misaligned_answers_are_detected(self):
        lines = ["○この村には何もない", "『“私”が良いと思うから』そんな", "けれど…"]
        ok = {1: core.Answer("There is nothing", "speech", "この村"), 2: core.Answer("x", "speech", "『私が良い"),
              3: core.Answer("But", "speech", "")}
        self.assertEqual(core.misaligned(lines, ok), [])          # marks and quotes ignored; empty src skipped
        shifted = {1: core.Answer("Was I forcing", "speech", "私が良"), 2: core.Answer("Nothing", "speech", "この村")}
        self.assertEqual(core.misaligned(lines, shifted), [1, 2])

    def test_order_within_a_bubble_is_not_a_shift(self):
        lines = ["「魂」を賭けた", "ロシアンルーレット", "シよ？"]
        got = {2: core.Answer("where we bet our souls", "speech", "賭けた")}
        self.assertEqual(core.misaligned(lines, got), [2])
        self.assertEqual(core.misaligned(lines, got, [[0, 1]]), [])

    def test_bubbles_in_prompt(self):
        msgs = core.build_messages(["あ", "い", "う"], [0, 1, 2], core.History(), bubbles=[[0, 1]])
        self.assertIn("Lines sharing one bubble: 1+2", msgs[1]["content"])

    def test_readings_and_slips_are_not_shifts(self):
        lines = ["さあ皆さん盛大なる拍手で", "もう最高！", "私の魔法薬に、服に", "まず最初はコリアンダー"]
        got = {1: core.Answer("a", "speech", "さあみな"), 2: core.Answer("b", "speech", "もうさい"),
               3: core.Answer("c", "speech", "わたしの"), 4: core.Answer("d", "speech", "まず初")}
        self.assertEqual(core.misaligned(lines, got), [])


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
        jpeg = (b"\xff\xd8" + b"\xff\xe0\x00\x10" + bytes(14)                    # SOI, APP0 (16 bytes)
                + b"\xff\xc0\x00\x11\x08" + (123).to_bytes(2, "big") + (321).to_bytes(2, "big") + bytes(12))
        self.assertEqual(core.image_size(jpeg), (321, 123))
        vp8x = b"RIFF" + bytes(4) + b"WEBPVP8X" + bytes(8) + (320).to_bytes(3, "little") + (122).to_bytes(3, "little")
        self.assertEqual(core.image_size(vp8x), (321, 123))
        with self.assertRaises(ValueError):
            core.image_size(b"GIF89a" + bytes(30))

    def test_upscale_small_only(self):
        base = {"upscale": {"upscaler": "esrgan", "upscale_ratio": None}, "ocr": {"ocr": "48px"}}
        self.assertEqual(core.engine_config(base, 1000, 1400)["upscale"]["upscale_ratio"], 2)
        self.assertIsNone(core.engine_config(base, 2000, 1400)["upscale"]["upscale_ratio"])
        self.assertIsNone(core.engine_config(base, 1000, 0)["upscale"]["upscale_ratio"])
        self.assertIsNone(base["upscale"]["upscale_ratio"])  # base left unchanged


class Names(unittest.TestCase):
    def test_parse_names(self):
        reply = '{"1": ["花京院", "Kakyoin!", "speech"], "names": {"花京院": "Kakyoin", "x": 3}}'
        self.assertEqual(core.parse_names(reply), {"花京院": "Kakyoin"})
        self.assertEqual(core.parse_names('{"1": ["a", "b", "speech"]}'), {})
        self.assertEqual(core.parse_names("not json"), {})


class Furigana(unittest.TestCase):
    def test_small_kana_above_a_line(self):
        boxes = [(120, 360, 260, 392), (120, 400, 900, 464), (120, 600, 900, 664), (130, 560, 200, 592)]
        texts = ["かんじ", "漢字の読み方を覚えましょう。", "山の上に大きな木があります。", "やま"]
        self.assertEqual(core.furigana(boxes, texts), {0, 3})

    def test_ordinary_kana_lines_stay(self):
        boxes = [(100, 100, 700, 160), (100, 180, 700, 240), (100, 300, 300, 330)]
        texts = ["ありがとうございました", "またお越しください", "ユーザー"]   # same size, or not above a bigger line
        self.assertEqual(core.furigana(boxes, texts), set())

    def test_vertical_reading_to_the_right(self):
        boxes = [(1240, 260, 1304, 900), (1308, 660, 1340, 720)]
        self.assertEqual(core.furigana(boxes, ["雨の降る夜、彼女は一人で駅に立っていた。", "えき"]), {1})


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
