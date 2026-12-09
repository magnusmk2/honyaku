#!/usr/bin/env python3
"""Make test pages of Japanese text in many display formats, with the exact text of each, for scripts/evaluate.py.

    scripts/make_eval_pages.py [OUT_DIR] [--art IMAGE ...]

OUT_DIR (default ~/.local/share/honyaku/eval/formats) receives PNG pages and a .txt beside each with the lines drawn
on it. Formats: web pages (light and dark, rendered by headless Chrome), app settings, game text boxes (modern and
pixel), video subtitles, vertical novel text, furigana, signage over a picture, one page per typeface, a low-quality
scan, low-contrast colour, and dense small text. Fonts: Noto Sans/Serif CJK JP from the system and free fonts from
Google Fonts (SIL Open Font License) downloaded to ~/.local/share/honyaku/eval-fonts. --art gives pictures to use as
scenery (default: generated gradients and shapes).
"""

import argparse
import os
import random
import shutil
import subprocess
import tempfile
import urllib.request

from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONT_DIR = os.path.expanduser("~/.local/share/honyaku/eval-fonts")
GOOGLE = "https://github.com/google/fonts/raw/main/ofl/"
EXTRA = {
    "rounded": "mplusrounded1c/MPLUSRounded1c-Regular.ttf",
    "brush": "yujisyuku/YujiSyuku-Regular.ttf",
    "pixel": "dotgothic16/DotGothic16-Regular.ttf",
    "hand": "kleeone/KleeOne-Regular.ttf",
    "heavy": "delagothicone/DelaGothicOne-Regular.ttf",
    "maru": "zenmarugothic/ZenMaruGothic-Regular.ttf",
    "decor": "kaiseidecol/KaiseiDecol-Regular.ttf",
    "pop": "hachimarupop/HachiMaruPop-Regular.ttf",
}

ARTICLE = [
    "今日は東京で新しい美術館が開館しました。",
    "館内には約三百点の作品が展示されています。",
    "入場料は大人千二百円、学生は八百円です。",
    "開館時間は午前十時から午後六時までです。",
    "毎週月曜日は休館日となりますのでご注意ください。",
    "詳しい情報は公式サイトをご覧ください。",
]
UI = [
    "設定",
    "通知を受け取る",
    "ダークモード",
    "言語",
    "日本語",
    "保存する",
    "キャンセル",
    "アカウントを削除",
    "ログアウト",
    "Wi-Fiに接続しています",
    "バージョン2.4.1に更新しました",
    "メールアドレスを入力してください",
]
GAME = ["この先に古い城があるらしいよ。", "本当に行くつもりなの？危ないって！", "大丈夫、俺には仲間がいるからな。"]
PIXEL = ["やくそうを てにいれた！", "どうぐ", "まほう", "にげる", "ゆうしゃは レベルが あがった！"]
SUBS = ["ちょっと待って、どこに行くの？", "明日の朝までに戻ってくるよ。"]
NOVEL = [
    "雨の降る夜、彼女は一人で駅に立っていた。",
    "遠くから電車の音が聞こえてくる。",
    "「もう帰らないの？」と誰かが言った。",
]
SIGNS = ["立入禁止", "出口", "営業中", "本日のおすすめ", "ラーメン　八百五十円", "足元にご注意ください"]
SAMPLE = [
    "春の風が桜の花びらを運んでいく。",
    "駅前の喫茶店でコーヒーを飲んだ。",
    "スマートフォンの電池が切れそうだ。",
    "週末は家族と一緒に山へ出かけます。",
    "ありがとうございました！またお越しください。",
]
DENSE = [
    "昨日のアップデートで動作が軽くなりました。",
    "この機能はどこで設定できますか？",
    "同じ問題が起きています。",
    "再起動したら直りました、ありがとうございます。",
    "画面が真っ暗になるのは私だけでしょうか。",
    "次のバージョンはいつ公開されますか？",
    "説明がとても分かりやすかったです。",
    "ログインできない時はどうすればいいですか。",
    "古いパソコンでも問題なく動きました。",
    "翻訳の精度がかなり上がった気がします。",
    "通知が二回届くことがあります。",
    "日本語のフォントがきれいに表示されます。",
    "保存したデータが消えてしまいました。",
    "検索結果の並び順を変えたいです。",
]


def fonts() -> dict[str, str]:
    os.makedirs(FONT_DIR, exist_ok=True)
    out = {}
    for key, pattern in (
        ("gothic", "Noto Sans CJK JP"),
        ("bold", "Noto Sans CJK JP:bold"),
        ("mincho", "Noto Serif CJK JP"),
    ):
        out[key] = subprocess.run(["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True).stdout
    for key, rel in EXTRA.items():
        path = os.path.join(FONT_DIR, os.path.basename(rel))
        if not os.path.exists(path):
            urllib.request.urlretrieve(GOOGLE + rel, path)
        out[key] = path
    return out


def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.BASIC)


def fitting(path: str, size: int, lines: list[str], width: int) -> ImageFont.FreeTypeFont:
    """The font at the given size, or smaller until the longest line fits the width."""
    while size > 12:
        f = font(path, size)
        if max(f.getlength(t) for t in lines) <= width:
            return f
        size -= 2
    return font(path, size)


def scenery(w: int, h: int, art: list[str], rng: random.Random) -> Image.Image:
    if art:
        im = Image.open(rng.choice(art)).convert("RGB")
        k = max(w / im.width, h / im.height)
        im = im.resize((round(im.width * k) + 1, round(im.height * k) + 1))
        x, y = rng.randint(0, im.width - w), rng.randint(0, im.height - h)
        return im.crop((x, y, x + w, y + h))
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    top, bottom = [rng.randint(30, 220) for _ in range(3)], [rng.randint(30, 220) for _ in range(3)]
    for y in range(h):
        d.line([(0, y), (w, y)], fill=tuple(int(a + (b - a) * y / h) for a, b in zip(top, bottom, strict=True)))
    for _ in range(40):
        x, y, r = rng.randint(0, w), rng.randint(0, h), rng.randint(20, 220)
        d.ellipse([x - r, y - r, x + r, y + r], fill=tuple(rng.randint(0, 255) for _ in range(3)))
    return im.filter(ImageFilter.GaussianBlur(6))


def outlined(d: ImageDraw.ImageDraw, xy, text, f, fill, stroke, width) -> None:
    d.text(xy, text, font=f, fill=fill, stroke_width=width, stroke_fill=stroke)


def centred(d, y, text, f, w, **kw) -> None:
    tw = d.textlength(text, font=f)
    if "stroke" in kw:
        outlined(d, ((w - tw) / 2, y), text, f, kw["fill"], kw["stroke"], kw["width"])
    else:
        d.text(((w - tw) / 2, y), text, font=f, fill=kw.get("fill", (0, 0, 0)))


# ---- formats ---------------------------------------------------------------------------------------------------------


def web(dark: bool, out: str) -> list[str]:
    bg, fg, card = ("#16181c", "#e8e8e8", "#23262c") if dark else ("#ffffff", "#222222", "#f2f4f7")
    lines = [
        "ニュース",
        "美術館が新しく開館",
        *ARTICLE,
        "関連記事",
        "週末のイベント情報",
        "人気のランキング",
        "コメントを書く",
        "利用規約",
        "お問い合わせ",
    ]
    html = f"""<html><head><meta charset="utf-8"><style>
body{{margin:0;background:{bg};color:{fg};font-family:'Noto Sans CJK JP',sans-serif}}
nav{{background:#c0392b;color:#fff;padding:24px 40px;font-size:34px;font-weight:bold}}
main{{padding:40px}} h1{{font-size:56px;margin:20px 0 30px}}
p{{font-size:30px;line-height:1.9;margin:0;white-space:nowrap}}
aside{{background:{card};margin-top:50px;padding:30px;border-radius:12px}} aside div{{font-size:28px;padding:10px 0}}
button{{font-size:28px;padding:14px 30px;margin-top:40px;border-radius:8px;border:0;background:#2d7ff9;color:#fff}}
footer{{font-size:20px;color:#888;padding:40px}}
</style></head><body><nav>{lines[0]}</nav><main><h1>{lines[1]}</h1>
{"".join(f"<p>{t}</p>" for t in ARTICLE)}
<aside><div><b>{lines[8]}</b></div><div>{lines[9]}</div><div>{lines[10]}</div></aside>
<button>{lines[11]}</button></main><footer>{lines[12]}　|　{lines[13]}</footer></body></html>"""
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, "page.html")
        with open(page, "w", encoding="utf-8") as f:
            f.write(html)
        chrome = next(filter(None, map(shutil.which, ("google-chrome-stable", "google-chrome", "chromium"))))
        subprocess.run(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                f"--user-data-dir={tmp}/p",
                "--window-size=1440,2560",
                f"--screenshot={out}",
                "file://" + page,
            ],
            capture_output=True,
            check=True,
            timeout=120,
        )
    return lines


def app_ui(fs, rng, out) -> list[str]:
    im = Image.new("RGB", (1440, 2560), (238, 240, 244))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 1440, 150], fill=(52, 120, 246))
    d.text((60, 45), UI[0], font=font(fs["bold"], 56), fill="white")
    y = 220
    for t in UI[1:9]:
        d.rounded_rectangle([40, y, 1400, y + 140], 18, fill="white")
        d.text((80, y + 40), t, font=font(fs["gothic"], 44), fill=(30, 30, 30))
        d.rounded_rectangle(
            [1220, y + 45, 1340, y + 95], 25, fill=(52, 199, 89) if rng.random() < 0.5 else (200, 200, 200)
        )
        y += 170
    for t in UI[9:]:
        d.text((60, y + 20), t, font=font(fs["gothic"], 36), fill=(110, 110, 110))
        y += 90
    im.save(out)
    return UI


def game_box(fs, art, rng, out) -> list[str]:
    im = scenery(2560, 1440, art, rng).convert("RGBA")
    box = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(box)
    d.rounded_rectangle([120, 960, 2440, 1380], 30, fill=(10, 20, 60, 200), outline=(255, 255, 255, 230), width=6)
    d.rounded_rectangle([160, 880, 560, 980], 20, fill=(200, 60, 80, 235))
    im = Image.alpha_composite(im, box).convert("RGB")
    d = ImageDraw.Draw(im)
    d.text((200, 895), "ミナ", font=font(fs["maru"], 60), fill="white")
    for i, t in enumerate(GAME):
        d.text((220, 1020 + i * 110), t, font=font(fs["maru"], 64), fill="white")
    im.save(out)
    return ["ミナ", *GAME]


def game_pixel(fs, out) -> list[str]:
    im = Image.new("RGB", (2560, 1440), (20, 90, 40))
    d = ImageDraw.Draw(im)
    for x in range(0, 2560, 80):
        for y in range(0, 900, 80):
            if (x // 80 + y // 80) % 3 == 0:
                d.rectangle([x, y, x + 78, y + 78], fill=(30, 120, 60))
    d.rectangle([100, 950, 2460, 1360], fill="black", outline="white", width=10)
    f = font(fs["pixel"], 72)
    d.text((180, 1010), PIXEL[0], font=f, fill="white")
    d.text((180, 1130), PIXEL[4], font=f, fill="white")
    d.rectangle([1900, 120, 2440, 560], fill="black", outline="white", width=10)
    for i, t in enumerate(PIXEL[1:4]):
        d.text((1990, 170 + i * 120), t, font=f, fill="white")
    im.save(out)
    return [PIXEL[0], PIXEL[4], *PIXEL[1:4]]


def subtitles(fs, art, rng, yellow, out) -> list[str]:
    im = scenery(2560, 1440, art, rng)
    d = ImageDraw.Draw(im)
    f = font(fs["bold"], 76)
    for i, t in enumerate(SUBS):
        centred(d, 1130 + i * 110, t, f, 2560, fill=(255, 230, 40) if yellow else "white", stroke="black", width=6)
    im.save(out)
    return SUBS


def vertical(fs, out, furigana: dict[str, str]) -> list[str]:
    """Vertical text, columns right to left, with furigana to the right of some words."""
    im = Image.new("RGB", (1440, 2560), (246, 240, 226))
    d = ImageDraw.Draw(im)
    size = 64
    f, small = font(fs["mincho"], size), font(fs["mincho"], size // 2)
    vertical_forms = {"、": "︑", "。": "︒", "「": "﹁", "」": "﹂", "？": "︖", "ー": "丨"}
    x = 1440 - 200
    for line in NOVEL:
        y, i = 260, 0
        while i < len(line):
            word = next((w for w in furigana if line.startswith(w, i)), None)
            if word:
                ry = y
                for ch in furigana[word]:
                    d.text((x + size + 4, ry), ch, font=small, fill=(60, 60, 60))
                    ry += size * len(word) / max(1, len(furigana[word]))
            for ch in word or line[i]:
                d.text((x, y), vertical_forms.get(ch, ch), font=f, fill=(20, 20, 20))
                y += size + 8
            i += len(word) if word else 1
        x -= 200
    im.save(out)
    return NOVEL


def ruby(fs, out) -> list[str]:
    """Textbook lines with furigana above some kanji; the expected text is the base text only."""
    im = Image.new("RGB", (1440, 2560), "white")
    d = ImageDraw.Draw(im)
    size = 64
    f, small = font(fs["gothic"], size), font(fs["gothic"], size // 2)
    rows = [
        [
            ("漢字", "かんじ"),
            ("の", ""),
            ("読", "よ"),
            ("み", ""),
            ("方", "かた"),
            ("を", ""),
            ("覚", "おぼ"),
            ("えましょう。", ""),
        ],
        [
            ("山", "やま"),
            ("の", ""),
            ("上", "うえ"),
            ("に", ""),
            ("大", "おお"),
            ("きな", ""),
            ("木", "き"),
            ("があります。", ""),
        ],
        [
            ("毎朝", "まいあさ"),
            ("、", ""),
            ("図書館", "としょかん"),
            ("で", ""),
            ("新聞", "しんぶん"),
            ("を", ""),
            ("読", "よ"),
            ("みます。", ""),
        ],
    ]
    y, lines = 400, []
    for row in rows:
        x = 120
        for base, reading in row:
            bw = d.textlength(base, font=f)
            if reading:
                rw = d.textlength(reading, font=small)
                d.text((x + (bw - rw) / 2, y - size * 0.62), reading, font=small, fill=(40, 40, 40))
            d.text((x, y), base, font=f, fill="black")
            x += bw
        lines.append("".join(b for b, _ in row))
        y += 260
    im.save(out)
    return lines


def signage(fs, art, rng, out) -> list[str]:
    im = scenery(1440, 2560, art, rng)
    colours = [
        ((200, 30, 30), "white"),
        ((20, 110, 60), "white"),
        ((250, 200, 30), (30, 30, 30)),
        ((30, 30, 30), (255, 220, 0)),
        ((255, 255, 255), (200, 20, 20)),
        ((20, 60, 160), "white"),
    ]
    y = 160
    for t, (bg, fg) in zip(SIGNS, colours, strict=True):
        f = font(fs["heavy"] if len(t) < 6 else fs["bold"], 96 if len(t) < 6 else 72)
        tw = ImageDraw.Draw(im).textlength(t, font=f)
        sign = Image.new("RGBA", (int(tw) + 120, 190), (*bg, 255))
        ImageDraw.Draw(sign).text((60, 35), t, font=f, fill=fg)
        sign = sign.rotate(rng.uniform(-6, 6), expand=True, fillcolor=(0, 0, 0, 0))
        im.paste(sign, (rng.randint(60, max(61, 1380 - sign.width)), y), sign)
        y += 390
    im.save(out)
    return SIGNS


def typeface(fs, key, out) -> list[str]:
    im = Image.new("RGB", (1440, 2560), "white")
    d = ImageDraw.Draw(im)
    f = fitting(fs[key], 68, SAMPLE, 1260)
    for i, t in enumerate(SAMPLE):
        d.text((90, 300 + i * 260), t, font=f, fill="black")
    im.save(out)
    return SAMPLE


def scan(fs, rng, out) -> list[str]:
    im = Image.new("RGB", (1440, 2560), (232, 228, 214))
    d = ImageDraw.Draw(im)
    f = font(fs["mincho"], 40)
    lines = ARTICLE + SAMPLE[:4]
    for i, t in enumerate(lines):
        d.text((110, 260 + i * 120), t, font=f, fill=(40, 40, 40))
    im = im.rotate(1.2, fillcolor=(232, 228, 214)).filter(ImageFilter.GaussianBlur(1.1))
    noise = Image.effect_noise(im.size, 28).convert("RGB")
    im = Image.blend(im, noise, 0.12).resize((1008, 1792)).resize((1440, 2560))
    im.save(out + ".jpg", quality=35)
    Image.open(out + ".jpg").save(out)
    os.remove(out + ".jpg")
    return lines


def low_contrast(fs, out) -> list[str]:
    im = Image.new("RGB", (1440, 2560), "white")
    d = ImageDraw.Draw(im)
    pairs = [
        ((250, 220, 230), (220, 120, 160)),
        ((215, 235, 250), (110, 160, 210)),
        ((235, 245, 215), (150, 180, 90)),
        ((60, 60, 70), (120, 120, 135)),
        ((255, 240, 200), (230, 170, 60)),
    ]
    for i, ((bg, fg), t) in enumerate(zip(pairs, SAMPLE, strict=True)):
        d.rectangle([0, 200 + i * 440, 1440, 200 + i * 440 + 360], fill=bg)
        d.text((90, 330 + i * 440), t, font=fitting(fs["rounded"], 64, SAMPLE, 1260), fill=fg)
    im.save(out)
    return SAMPLE


def dense(fs, out) -> list[str]:
    im = Image.new("RGB", (1440, 2560), "white")
    d = ImageDraw.Draw(im)
    f, name = font(fs["gothic"], 24), font(fs["bold"], 20)
    y = 120
    for i, t in enumerate(DENSE):
        d.text((80, y), f"ユーザー{i + 1}", font=name, fill=(40, 90, 200))
        d.text((80, y + 34), t, font=f, fill=(40, 40, 40))
        y += 130
    im.save(out)
    return [x for i, t in enumerate(DENSE) for x in (f"ユーザー{i + 1}", t)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", nargs="?", default=os.path.expanduser("~/.local/share/honyaku/eval/formats"))
    ap.add_argument("--art", nargs="*", default=[])
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    fs, rng = fonts(), random.Random(7)
    pages = {
        "web_light": lambda p: web(False, p),
        "web_dark": lambda p: web(True, p),
        "app_settings": lambda p: app_ui(fs, rng, p),
        "game_textbox": lambda p: game_box(fs, a.art, rng, p),
        "game_pixel": lambda p: game_pixel(fs, p),
        "subtitles_white": lambda p: subtitles(fs, a.art, rng, False, p),
        "subtitles_yellow": lambda p: subtitles(fs, a.art, rng, True, p),
        "novel_vertical": lambda p: vertical(fs, p, {"駅": "えき", "電車": "でんしゃ", "誰": "だれ"}),
        "furigana": lambda p: ruby(fs, p),
        "signage": lambda p: signage(fs, a.art, rng, p),
        "scan_lowquality": lambda p: scan(fs, rng, p),
        "low_contrast": lambda p: low_contrast(fs, p),
        "dense_comments": lambda p: dense(fs, p),
        **{f"font_{k}": (lambda p, k=k: typeface(fs, k, p)) for k in ("mincho", *EXTRA)},
    }
    for name, make in pages.items():
        path = os.path.join(a.out, name + ".png")
        lines = make(path)
        with open(os.path.join(a.out, name + ".txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print(f"{name}: {len(lines)} lines")


if __name__ == "__main__":
    main()
