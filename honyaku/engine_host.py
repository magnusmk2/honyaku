"""honyaku's engine host: manga-image-translator in one process. Runs with the engine's venv Python.

Replaces upstream's server + worker pair, which pickled every image between two processes and streamed the
PNG result back line by line (about 2 s of a 4K page in testing).

POST /translate   body: the capture (PNG or PPM); header X-Config: engine settings as JSON
                  -> raw RGB pixels; headers X-Width, X-Height, X-Regions (text regions drawn), X-Texts (the text read,
                  percent-encoded JSON list, for scripts/evaluate.py)
GET  /health      -> "ok"
"""
import asyncio
import base64
import concurrent.futures
import io
import json
import logging
import os
import subprocess
import math
import re
import sys
import unicodedata
import threading
import time
import urllib.parse
import urllib.request

import cv2
import numpy as np
import torch
from aiohttp import web
from PIL import Image

from manga_translator import Config, MangaTranslator
from manga_translator.args import parser
from manga_translator.detection import dispatch as dispatch_detection
from manga_translator.textline_merge import dispatch as dispatch_textline_merge
from manga_translator.utils import BASE_PATH, Quadrilateral
from manga_translator.utils.textblock import TextBlock
from manga_translator.ocr import model_48px
from manga_translator.utils import sort as sort_module
from manga_translator.utils.panel.kumikolib import Kumiko
from manga_translator.utils.panel.lib import page as panel_page

from honyaku import core, layout

log = logging.getLogger("honyaku.engine")
FONTS = os.path.join(BASE_PATH, "fonts")
PANEL_SIZE = 1200   # panels are found on a copy no larger than this: borders are large structures


def _system_font(pattern: str) -> str | None:
    """A font file from fontconfig, if it has a match for the pattern."""
    try:
        path = subprocess.run(["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return path if path and os.path.exists(path) else None


class _PanelCv:
    """cv2 as upstream's panel finder (Kumiko) needs it: images from memory instead of a temporary PNG, and line
    segments in the (N, 1, 4) shape it indexes (OpenCV 5 returns (N, 4), so every page failed with IndexError)."""

    def __init__(self, img):
        self.img = img

    def __getattr__(self, name):
        return getattr(cv2, name)

    def imread(self, _filename, *_args):
        return self.img

    def createLineSegmentDetector(self, *args):
        lsd = cv2.createLineSegmentDetector(*args)

        class Detector:
            def detect(self, image):
                lines, *rest = lsd.detect(image)
                return (None if lines is None else lines.reshape(-1, 1, 4), *rest)
        return Detector()


def _panels(img_rgb: np.ndarray, rtl: bool = True) -> list:
    """Upstream's get_panels_from_array, fixed for OpenCV 5, in memory, on a downscaled copy."""
    h, w = img_rgb.shape[:2]
    k = min(1.0, PANEL_SIZE / max(h, w))
    small = cv2.resize(img_rgb, (round(w * k), round(h * k)), interpolation=cv2.INTER_AREA) if k < 1 else img_rgb
    panel_page.cv = _PanelCv(small)
    try:
        kumiko = Kumiko({"rtl": rtl})
        kumiko.parse_image("page.png")
        panels = kumiko.get_infos()[0]["panels"]
    finally:
        panel_page.cv = cv2
    return [[round(v / k) for v in p] for p in panels]


class _Bubbles:
    """ogkalu/comic-text-and-bubble-detector (RT-DETR-v2, Apache-2.0, trained on about 11k manga, webtoon, manhua
    and western comic pages): speech bubbles, text in bubbles and text outside them, in about 30 ms. It finds
    bubble text that upstream's detector misses, and which lines share a bubble."""

    path = os.environ.get("HONYAKU_BUBBLE_MODEL",
                          os.path.expanduser("~/.local/share/honyaku/models/comic-text-and-bubble-detector"))
    model = processor = None
    lock = threading.Lock()   # loaded at start-up on a thread; the first page may ask at the same time

    @classmethod
    def load(cls, device: str) -> bool:
        with cls.lock:
            return cls._load(device)

    @classmethod
    def _load(cls, device: str) -> bool:
        if cls.model is None and os.path.exists(os.path.join(cls.path, "model.safetensors")):
            from transformers import RTDetrImageProcessor, RTDetrV2ForObjectDetection
            cls.processor = RTDetrImageProcessor.from_pretrained(cls.path)
            cls.model = RTDetrV2ForObjectDetection.from_pretrained(cls.path).to(device).eval()
        return cls.model is not None

    @classmethod
    def detect(cls, img_rgb: np.ndarray, device: str) -> tuple[list, list]:
        """(bubble boxes, [(label, box, score)] for text), boxes as (x0, y0, x1, y1); nothing if the model is
        not installed."""
        if not cls.load(device):
            return [], []
        image = Image.fromarray(img_rgb)
        with torch.no_grad():
            out = cls.model(**cls.processor(images=image, return_tensors="pt").to(device))
        res = cls.processor.post_process_object_detection(out, target_sizes=[img_rgb.shape[:2]], threshold=0.4)[0]
        bubbles, texts = [], []
        for score, label, box in zip(res["scores"].tolist(), res["labels"].tolist(), res["boxes"].tolist(),
                                     strict=True):
            name = cls.model.config.id2label[label]
            if name == "bubble":
                bubbles.append(tuple(box))
            else:
                texts.append((name, tuple(box), score))
        return bubbles, texts


class _MangaOcr:
    """manga-ocr (kha-white/manga-ocr-base, trained on manga) reads a whole bubble's text block in one pass,
    multi-column vertical text included: hand-drawn lettering and lines the line-by-line OCR cut short. It makes
    its own kana slips, so it is used only where the line OCR was unsure or read nothing. Loaded on first use
    (450 MB of GPU memory)."""

    model = processor = tokenizer = None
    lock = threading.Lock()

    @classmethod
    def load(cls) -> bool:
        with cls.lock:
            if cls.model is None:
                try:
                    from manga_ocr.ocr import MangaOcr
                except ImportError:
                    return False
                m = MangaOcr()
                cls.model, cls.processor, cls.tokenizer = m.model, m.processor, m.tokenizer
            return True

    @classmethod
    def read(cls, crops: list) -> list[str]:
        """The text of each crop (PIL images), in one batch."""
        if not crops or not cls.load():
            return [""] * len(crops)
        from manga_ocr.ocr import post_process
        pixels = cls.processor([c.convert("L").convert("RGB") for c in crops], return_tensors="pt").pixel_values
        with torch.no_grad():
            out = cls.model.generate(pixels.to(cls.model.device), max_length=300)
        return [post_process(cls.tokenizer.decode(o, skip_special_tokens=True)).replace("．．．", "…") for o in out]


class _EarlyPanels:
    """Panel detection (for reading order) is CPU work that needs only the image, and upstream runs it after OCR:
    start it on a thread when detection is done instead, so it overlaps OCR on the GPU."""

    pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="panels")
    job: tuple | None = None

    @classmethod
    def start(cls, img_rgb: np.ndarray, rtl: bool) -> None:
        cls.job = (img_rgb, rtl, cls.pool.submit(_panels, img_rgb, rtl))

    @classmethod
    def get(cls, img_rgb: np.ndarray, rtl: bool = True) -> list:
        job, cls.job = cls.job, None
        if job and job[0] is img_rgb and job[1] == rtl:
            return job[2].result()
        return _panels(img_rgb, rtl)


sort_module.get_panels_from_array = _EarlyPanels.get

# OCR reads text lines in batches of 16; with 64 a busy screen is one pass instead of two (0.64 -> 0.38 s on 20
# lines). Measured on the benchmark pages: the same text, apart from one stray "." no longer read.
_ocr_chunks = model_48px.chunks
model_48px.chunks = lambda items, _size: _ocr_chunks(items, 64)
_beam_search = model_48px.OCR.infer_beam_batch_tensor


def _beam_search_on_cpu(self, img, img_widths, **kwargs):
    """Two changes to upstream's OCR beam search. It preallocates room for 255 characters for every line and beam
    (4.1 GB on a busy 4K screen); a line image is 48 px tall and no character is narrower than 12 px at that
    height, so size it from the widest line (2.5 GB). And it reads the colours of every character one GPU value
    at a time, a sync each (thousands on a busy screen): hand it the results already on the CPU."""
    kwargs["max_seq_length"] = min(kwargs.get("max_seq_length", 255), max(img_widths, default=0) // 12 + 16)
    return [tuple(x.cpu() if isinstance(x, torch.Tensor) else x for x in item)
            for item in _beam_search(self, img, img_widths, **kwargs)]


model_48px.OCR.infer_beam_batch_tensor = _beam_search_on_cpu



class HonyakuTranslator(MangaTranslator):
    """The upstream pipeline with honyaku's translation and lettering: each text's space is found first, the lines
    and the room each has go to honyaku's translator, and the English is fitted into those spaces."""

    translator_url = os.environ.get("HONYAKU_TRANSLATOR", "http://127.0.0.1:5010")
    fallback = os.path.join(FONTS, "Arial-Unicode-Regular.ttf")
    # Comic lettering for speech, thoughts and sound effects; a clean typeface for printed and interface text
    # (notices, labels, dates, websites) and narration, which a comic font would make look wrong.
    fonts = {"comic": layout.Lettering(os.path.join(FONTS, "anime_ace_3.ttf"), fallback),
             "plain": layout.Lettering(_system_font("Noto Sans:medium") or fallback, fallback)}
    input_height = 0
    read_texts: list[str] = []   # every text region's OCR text, this page
    pairs: list = []             # [japanese, english] of every text lettered, this page
    vision = 0          # longest side of the page picture for the model (0: none), per request
    find = 0            # longest side of the picture the model lists the page's text from (0: off), per request
    series = ""         # what the window shows (core.series_of): context and memory are kept per series
    use_memory = True   # X-Memory: off (benchmarks) translates every line afresh and remembers nothing
    _bubbles: list = []         # speech bubble boxes from _Bubbles, for this page
    _bubble_texts: list = []    # its text boxes: (label, box, score)
    timings: dict[str, float] = {}

    def _scale(self, ctx) -> float:
        return ctx.img_rgb.shape[0] / self.input_height if self.input_height else 1.0

    def _set_image_context(self, config, image=None):
        """Upstream PNG-encodes every image to name debug folders after its MD5 (0.4 s on a 4K screen); honyaku
        uses neither debug folders nor batch mode, so keep the same fields without the hash."""
        self._current_image_context = {"subfolder": str(int(time.time() * 1000)), "file_md5": "", "config": config}

    async def _timed(self, name: str, coro):
        t = time.monotonic()
        try:
            return await coro
        finally:
            self.timings[name] = self.timings.get(name, 0.0) + time.monotonic() - t

    async def _run_detection(self, config, ctx):
        result = await self._timed("detect", super()._run_detection(config, ctx))
        if result[0] and not config.force_simple_sort:
            _EarlyPanels.start(ctx.img_rgb, config.render.rtl)
        try:
            t = time.monotonic()
            self._bubbles, self._bubble_texts = _Bubbles.detect(ctx.img_rgb, self.device)
            self.timings["bubbles"] = time.monotonic() - t
        except Exception:
            log.exception("bubble detection failed")
            self._bubbles, self._bubble_texts = [], []
        return result

    async def _run_ocr(self, config, ctx):
        floor, config.ocr.prob = config.ocr.prob, 0.001
        try:
            textlines = await self._timed("ocr", super()._run_ocr(config, ctx))
        finally:
            config.ocr.prob = floor
        textlines, ruby = _without_furigana([t for t in textlines if _confident(t, 0.2 if floor is None else floor)])
        for t in textlines:
            _fix_colours(ctx.img_rgb, t)
        found = None
        centres = [((x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1 in map(_box, textlines + ruby)]
        loose = [b for label, b, _ in self._bubble_texts if label == "text_free"
                 and not any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for cx, cy in centres)]
        # The model looks for text the detectors did not find (see core.FIND_PROMPT) only where the bubble detector
        # saw text outside bubbles that no line covers: titles, signs, drawn effects. After OCR, not beside it:
        # sharing the GPU made OCR up to 4x slower. Without the bubble detector, always.
        if self.find and (loose or not _Bubbles.model):
            log.info("%d uncovered text area(s) outside bubbles: asking the model", len(loose))
            found = asyncio.get_running_loop().run_in_executor(
                None, _post_json, self.translator_url + "/find",
                {"image": _picture(_grey_out(ctx.img_rgb, textlines + ruby), self.find)})
        try:
            textlines = await self._timed("find", self._add_missed(config, ctx, textlines, found))
        except Exception:
            log.exception("finding missed text failed")
        return _without_furigana(textlines + ruby)[0]   # readings found again by the search: out again

    async def _add_missed(self, config, ctx, textlines: list, pending) -> list:
        """Detect again around text that OCR did not read, and read what that finds: text boxes from the bubble
        detector that no line covers (exact, so a small margin), and the texts the model saw (rough boxes, so a
        generous one). The detector then gives the exact outline to erase."""
        h, w = ctx.img_rgb.shape[:2]
        areas = []   # (what, x0, y0, x1, y1, margin x, margin y)
        known = [_box(t) for t in textlines]
        # Text in bubbles only: text outside them is mostly interface text on a screen (many lines, slow to read)
        # and stylised art the detector cannot outline; the model's search covers what matters there.
        centres = [((x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1 in known]
        for label, (bx0, by0, bx1, by1), _score in self._bubble_texts:
            # Missed only if no line found so far is centred in it: its box spans a whole block, gaps included.
            if label == "text_bubble" and not any(bx0 <= cx <= bx1 and by0 <= cy <= by1 for cx, cy in centres):
                m = 0.15 * max(bx1 - bx0, by1 - by0) + 6
                areas.append((label, bx0, by0, bx1, by1, m, m))
        for text, fx0, fy0, fx1, fy1 in [tuple(t) for t in ((await pending) if pending else {}).get("texts", [])]:
            bw, bh = (fx1 - fx0) * w, (fy1 - fy0) * h
            areas.append((text, fx0 * w, fy0 * h, fx1 * w, fy1 * h, bw * 0.5 + 0.05 * w, bh * 0.8 + 0.03 * h))
        if not areas:
            return textlines
        added = []
        for text, ax0, ay0, ax1, ay1, mx, my in areas[:16]:
            x0, y0 = max(0, int(ax0 - mx)), max(0, int(ay0 - my))
            x1, y1 = min(w, int(ax1 + mx)), min(h, int(ay1 + my))
            if x1 - x0 < 16 or y1 - y0 < 16:
                continue
            crop = np.ascontiguousarray(ctx.img_rgb[y0:y1, x0:x1])
            det = config.detector
            lines, mask, _ = await dispatch_detection(
                det.detector, crop, 1024, 0.3, 0.5, det.unclip_ratio, det.det_invert, det.det_gamma_correct,
                det.det_rotate, det.det_auto_rotate, self.device, False)
            if ctx.mask_raw is not None and mask is not None:
                region = ctx.mask_raw[y0:y1, x0:x1]
                if mask.shape[:2] != region.shape[:2]:
                    mask = cv2.resize(mask, (region.shape[1], region.shape[0]), interpolation=cv2.INTER_NEAREST)
                np.maximum(region, mask.astype(region.dtype), out=region)
            if not lines and text == "text_bubble" and max(ax1 - ax0, ay1 - ay0) >= 1.8 * min(ax1 - ax0, ay1 - ay0):
                lines = [_ink_line(ctx, (ax0, ay0, ax1, ay1))]   # hand-drawn text the detector cannot outline
                x0 = y0 = 0
            for q in lines:
                line = Quadrilateral(q.pts + np.array([x0, y0]), "", q.prob)
                line.honyaku_claim = "" if text in ("text_bubble", "text_free") else text
                added.append(line)
            log.info("missed text %r: %d line(s) found around it", text, len(lines))
        added = _new_lines(textlines, added)
        if not added:
            return textlines
        saved, ctx.textlines = ctx.textlines, added
        try:
            read = await super()._run_ocr(config, ctx)
        finally:
            ctx.textlines = saved
        # Lines found only because the model said there was text: keep them if OCR reads some of what it claimed
        # (it also reports things that are not there, and the detector then outlines bits of the art).
        claims = {id(a): a.honyaku_claim for a in added}
        read = [t for t in read if not claims.get(id(t)) or set(t.text) & set(claims[id(t)])]
        # A confirmed new line that contains an old one replaces it (a fuller reading). Only confirmed ones: an
        # unconfirmed line from a wide search area once replaced good columns of a neighbouring bubble, and then
        # was dropped itself, losing them.
        return [t for t in textlines if not any(_inside(t, r) for r in read)] + read

    async def _run_textline_merge(self, config, ctx):
        if os.environ.get("HONYAKU_DEBUG_LINES"):
            for t in ctx.textlines:
                log.info("DBG line %s %r prob %.2f fg %s bg %s", [int(v) for v in _box(t)], t.text, t.prob,
                         (t.fg_r, t.fg_g, t.fg_b), (t.bg_r, t.bg_g, t.bg_b))
            for b in self._bubble_texts:
                log.info("DBG bubtext %s %s %.2f", b[0], [int(v) for v in b[1]], b[2])
        regions = await self._timed("merge", super()._run_textline_merge(config, ctx))
        regions = await self._split_by_bubble(ctx, regions)
        _block_colours(regions, ctx.textlines or [])
        try:
            t = time.monotonic()
            self._reread_bubbles(ctx, regions)
            self.timings["bubble_ocr"] = time.monotonic() - t
        except Exception:
            log.exception("bubble OCR failed")
        return regions

    async def _split_by_bubble(self, ctx, regions: list) -> list:
        """Upstream merges neighbouring lines by position alone, so a bubble's first column could join the caption
        beside it, and the model translated the mix as the caption. A block whose lines lie in different detected
        bubbles (or partly outside any) is merged again per bubble. Then of two blocks over the same text (a line
        found twice), the one with more text stays."""
        if not self._bubbles or not ctx.textlines:
            return regions
        h, w = ctx.img_rgb.shape[:2]

        def bubble_of(t) -> int:
            x0, y0, x1, y1 = _box(t)
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            return next((i for i, b in enumerate(self._bubbles) if b[0] <= cx <= b[2] and b[1] <= cy <= b[3]), -1)

        out = []
        for r in regions:
            mine = [t for t in ctx.textlines if any(np.array_equal(t.pts, p) for p in r.lines)]
            groups: dict[int, list] = {}
            for t in mine:
                groups.setdefault(bubble_of(t), []).append(t)
            if len(groups) < 2:
                out.append(r)
                continue
            for group in groups.values():
                for sub in await dispatch_textline_merge(group, w, h, verbose=False):
                    sub.text_raw = sub.text
                    out.append(sub)
            log.info("split a block across bubbles: %r -> %s", r.text, [" ".join(t.text for t in g)
                                                                         for g in groups.values()])
        keep = []
        for r in sorted(out, key=lambda r: -len(_ocr_norm(r.text))):
            if not any(_box_iou(r.xyxy, k.xyxy) > 0.6 for k in keep):
                keep.append(r)
        return [r for r in out if r in keep]

    def _reread_bubbles(self, ctx, regions: list) -> None:
        """Read again with manga-ocr the bubbles the line OCR was unsure of (per-character confidence under 0.85),
        and give a bubble with text but no block one from manga-ocr's reading. Only those: on the test pages
        (scripts/evaluate.py) the line OCR was right elsewhere, and preferring manga-ocr everywhere scored worse
        (96.9% of characters against 98.8%, 2026-12-09)."""
        lines = ctx.textlines or []
        unsure, empty = [], []
        for label, b, _ in self._bubble_texts:
            if label != "text_bubble":
                continue
            inside = [r for r in regions if b[0] <= (r.xyxy[0] + r.xyxy[2]) / 2 <= b[2]
                      and b[1] <= (r.xyxy[1] + r.xyxy[3]) / 2 <= b[3]]
            if not inside:
                empty.append(b)
            elif len(inside) == 1:
                r = inside[0]
                mine = [t for t in lines if r.xyxy[0] <= (_box(t)[0] + _box(t)[2]) / 2 <= r.xyxy[2]
                        and r.xyxy[1] <= (_box(t)[1] + _box(t)[3]) / 2 <= r.xyxy[3] and t.text.strip()]
                chars = sum(len(t.text.strip()) for t in mine)
                per_char = math.exp(sum(math.log(max(t.prob, 1e-9)) for t in mine) / max(1, chars)) if mine else 0
                if per_char < 0.85:
                    unsure.append((r, b, per_char))
        if not unsure and not empty:
            return
        image = Image.fromarray(ctx.img_rgb)
        boxes = [b for _, b, _ in unsure] + empty
        texts = _MangaOcr.read([image.crop((max(0, int(b[0]) - 4), max(0, int(b[1]) - 4), int(b[2]) + 4,
                                            int(b[3]) + 4)) for b in boxes])
        for (r, _b, per_char), text in zip(unsure, texts, strict=False):
            if _ocr_norm(text) and core.has_japanese(text):
                log.info("bubble re-read by manga-ocr (%.2f per char): %r -> %r", per_char, r.text, text)
                r.text, r.texts = text, [text]
        # Stylised lettering neither detector pass outlined: a block of its own, erased by its ink (a bubble's
        # ground is plain).
        for b, text in zip(empty, texts[len(unsure):], strict=True):
            if core.has_japanese(text):
                line = _ink_line(ctx, b)
                w, h = b[2] - b[0], b[3] - b[1]
                regions.append(TextBlock([line.pts], [text], font_size=min(w, h) * 0.8, prob=0.5,
                                         fg_color=(0, 0, 0), bg_color=(255, 255, 255),
                                         direction="v" if h > 1.3 * w else "h"))
                log.info("bubble with no block read by manga-ocr: %r", text)

    async def _run_upscaling(self, config, ctx):
        """Lanczos resampling instead of upstream's upscaling models. On pages shrunk to 1000 px, OCR got 3.1% of
        characters wrong after a Lanczos 2x enlargement against 11.2% with ESRGAN 2x (13.5% with none), in 0.03 s
        instead of 1.4 s (measured 2026-12-09); ESRGAN invents texture that breaks small text."""
        t = time.monotonic()
        img, r = ctx.img_colorized, int(config.upscale.upscale_ratio)
        out = img.resize((img.width * r, img.height * r), Image.Resampling.LANCZOS)
        self.timings["upscale"] = time.monotonic() - t
        return out

    async def _run_text_translation(self, config, ctx):
        regions = ctx.text_regions or []
        if not regions:
            return []
        t = time.monotonic()
        boxes = [tuple(int(v) for v in r.xyxy) for r in regions]
        glyphs = [max(8, int(r.font_size)) for r in regions]
        spaces = layout.find_spaces(ctx.img_rgb, ctx.mask_raw, boxes, glyphs)
        lines = [r.text for r in regions]
        self.read_texts = lines
        room = layout.budgets(spaces, glyphs, lines, self._scale(ctx))
        # Start the translation first, then erase the text while the model writes: neither needs the other.
        self.timings["spaces"] = time.monotonic() - t
        t = time.monotonic()
        picture = _picture(ctx.img_rgb, self.vision, boxes) if self.vision else None
        self.timings["picture"] = time.monotonic() - t
        body = {"lines": lines, "room": room, "image": picture, "series": self.series, "memory": self.use_memory,
                "bubbles": _shared(spaces, boxes, self._bubbles)}
        request = asyncio.get_running_loop().run_in_executor(
            None, _post_json, self.translator_url + "/translate", body)
        cleaned = await self._timed("erase", self._erase_early(config, ctx))
        reply = await self._timed("wait_model", request)  # the model's time beyond erasing
        kept = []
        kinds = reply.get("kinds") or [None] * len(regions)
        for r, sp, text, kind in zip(regions, spaces, reply["translations"], kinds, strict=True):
            r.honyaku_space, r.translation, r.honyaku_kind = sp, (text or "").strip(), kind or "speech"
            r.target_lang = config.translator.target_lang
            # Nothing to letter (no translation, the same text, or only punctuation, which is what the model makes of
            # an OCR line of noise): leave the original as it is.
            if any(c.isalnum() for c in r.translation) and r.translation != r.text.strip():
                kept.append(r)
        # A bubble is lettered as one: where the model put a bubble's whole sentence on one of its lines and left
        # another empty, erase that line too rather than leave its Japanese showing.
        lettered = {id(r.honyaku_space) for r in kept}
        kept += [r for r in regions if r not in kept and id(r.honyaku_space) in lettered and not r.translation]
        kept.sort(key=regions.index)
        self.pairs = [[r.text, r.translation] for r in kept if r.translation]
        if cleaned is not None:
            ctx.mask, self.early_inpainted = _restore_untranslated(ctx.img_rgb, *cleaned, regions, kept)
        return kept

    early_inpainted = None

    async def _erase_early(self, config, ctx):
        """Mask refinement and inpainting for every text, before the translations are back."""
        try:
            mask = await super()._run_mask_refinement(config, ctx)
            ctx.mask = mask
            filled, rest = _fill_bubbles(ctx.img_rgb, mask, self._bubbles)
            if rest is not None and not rest.any():   # every erased pixel is in a plain bubble: no inpainting
                log.info("all text in plain bubbles: filled, no inpainting")
                return mask, filled
            inpainted = await super()._run_inpainting(config, ctx)
            if rest is not None:
                done = mask.astype(bool) & ~rest
                inpainted = inpainted.copy()
                inpainted[done] = filled[done]
            return mask, inpainted
        except Exception:  # upstream's own path runs after translation instead
            log.exception("early inpainting failed")
            ctx.mask = None
            return None

    async def _run_inpainting(self, config, ctx):
        done, self.early_inpainted = self.early_inpainted, None
        return done if done is not None else await super()._run_inpainting(config, ctx)

    async def _run_text_rendering(self, config, ctx):
        return await self._timed("letter", self._letter(config, ctx))

    async def _letter(self, config, ctx):
        regions = ctx.text_regions or []
        if not regions:
            return ctx.img_inpainted
        page, lays = layout.letter_page(ctx.img_inpainted, ctx.img_rgb, ctx.mask_raw, regions, self.fonts,
                                        self._scale(ctx), [r.honyaku_space for r in regions])
        tight = [" ".join(lay.lines)[:40] for lay in lays if not lay.fits]
        if tight:
            log.info("%d text(s) did not fit at the smallest size: %s", len(tight), "; ".join(tight))
        return page


def _grey_out(img_rgb: np.ndarray, textlines: list) -> np.ndarray:
    """The page with every detected text line covered by a grey box, so the model reports only what is left."""
    out = img_rgb.copy()
    pad = max(4, img_rgb.shape[0] // 200)
    for q in textlines:
        x0, y0, x1, y1 = (int(v) for v in _box(q))
        cv2.rectangle(out, (x0 - pad, y0 - pad), (x1 + pad, y1 + pad), (128, 128, 128), -1)
    return out


def _without_furigana(lines: list) -> tuple[list, list]:
    """(lines, furigana lines left out): see core.furigana."""
    ruby = core.furigana([_box(t) for t in lines], [t.text for t in lines])
    if ruby:
        log.info("left out %d furigana line(s): %s", len(ruby), ", ".join(lines[i].text for i in sorted(ruby)))
    return [t for i, t in enumerate(lines) if i not in ruby], [t for i, t in enumerate(lines) if i in ruby]


def _confident(line, floor: float) -> bool:
    """Upstream drops lines whose OCR probability (the product over all characters) is under 0.2, which throws away
    long lines read correctly: "・FGOmaterial I (15頁)+IV(414頁)・現行最新章" scored 0.013. Also keep a line whose
    per-character probability is at least 0.8 (that line: 0.90; noise such as "CPa": 0.56)."""
    n = max(1, len(line.text.strip()))
    return line.prob >= floor or line.prob ** (1 / n) >= 0.8


def _fix_colours(img_rgb: np.ndarray, line) -> None:
    """OCR's colour estimate takes a dark outline for the text on light lettering over a dark picture (white text,
    black outline): it reports dark text, and the English came out dark on dark. When the reported text colour and
    the ground around the line are both dark, letter with the light ink of the original, outlined in the dark."""
    h, w = img_rgb.shape[:2]
    x0, y0, x1, y1 = (max(0, int(v)) for v in _box(line))
    # The ground beside the line along its length, not across it: stacked lines are each other's neighbours.
    if x1 - x0 >= y1 - y0:
        pad = max(4, (y1 - y0) // 2)
        ring = np.concatenate([img_rgb[y0:y1, max(0, x0 - pad):x0].reshape(-1, 3),
                               img_rgb[y0:y1, x1:min(w, x1 + pad)].reshape(-1, 3)])
    else:
        pad = max(4, (x1 - x0) // 2)
        ring = np.concatenate([img_rgb[max(0, y0 - pad):y0, x0:x1].reshape(-1, 3),
                               img_rgb[y1:min(h, y1 + pad), x0:x1].reshape(-1, 3)])
    inside = img_rgb[y0:y1, x0:x1].reshape(-1, 3)
    if not len(ring) or not len(inside):
        return
    lum = lambda c: 0.299 * c[..., 0] + 0.587 * c[..., 1] + 0.114 * c[..., 2]  # noqa: E731
    fg, bg = np.array([line.fg_r, line.fg_g, line.fg_b]), np.array([line.bg_r, line.bg_g, line.bg_b])
    ground = float(np.median(lum(ring.astype(float))))
    if ground >= 100 or lum(fg.astype(float)) >= 100:
        return
    light = inside[lum(inside.astype(float)) >= np.percentile(lum(inside.astype(float)), 90)].mean(axis=0)
    dark = ring[lum(ring.astype(float)) <= np.percentile(lum(ring.astype(float)), 20)].mean(axis=0)
    if int(fg.max()) - int(fg.min()) > 80:      # coloured text (red on dark): keep it, outline it in the light ink
        bg = light
    else:
        fg, bg = light, dark
        line.honyaku_light = True
    line.fg_r, line.fg_g, line.fg_b = (int(v) for v in fg)
    line.bg_r, line.bg_g, line.bg_b = (int(v) for v in bg)


def _block_colours(regions: list, textlines: list) -> None:
    """A merged block averages its lines' colours: light and dark lines (some not recognised as light lettering,
    say beside a bright part of the picture) gave grey or maroon English. If most of a block's lines are light
    lettering on dark, letter the whole block that way."""
    for r in regions:
        x0, y0, x1, y1 = r.xyxy
        lines = [t for t in textlines if x0 <= (_box(t)[0] + _box(t)[2]) / 2 <= x1
                 and y0 <= (_box(t)[1] + _box(t)[3]) / 2 <= y1]
        light = [t for t in lines if getattr(t, "honyaku_light", False)]
        # Coloured lines (red notes) abstain.
        plain = [t for t in lines if max(t.fg_r, t.fg_g, t.fg_b) - min(t.fg_r, t.fg_g, t.fg_b) <= 80]
        if light and 2 * len(light) >= len(plain):
            r.set_font_colors(np.mean([[t.fg_r, t.fg_g, t.fg_b] for t in light], axis=0),
                              np.mean([[t.bg_r, t.bg_g, t.bg_b] for t in light], axis=0))


def _box_iou(a, b) -> float:
    iw, ih = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def _ocr_norm(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text or ""))


def _box(q) -> tuple[float, float, float, float]:
    return float(q.pts[:, 0].min()), float(q.pts[:, 1].min()), float(q.pts[:, 0].max()), float(q.pts[:, 1].max())


def _overlap(a, b) -> float:
    """Area of a's box that b's box covers, as a fraction of a's."""
    ax0, ay0, ax1, ay1 = _box(a)
    bx0, by0, bx1, by1 = _box(b)
    iw, ih = min(ax1, bx1) - max(ax0, bx0), min(ay1, by1) - max(ay0, by0)
    area = max(1.0, (ax1 - ax0) * (ay1 - ay0))
    return max(0.0, iw) * max(0.0, ih) / area


def _shared(spaces: list, boxes: list, bubbles: list) -> list[list[int]]:
    """Groups of texts in one bubble: sharing a layout space, or centred in the same detected bubble."""
    parent = list(range(len(boxes)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    centres = [((x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1 in boxes]
    groups = layout.groups(spaces) + [[i for i, (cx, cy) in enumerate(centres)
                                       if b[0] <= cx <= b[2] and b[1] <= cy <= b[3]] for b in bubbles]
    for g in groups:
        for i in g[1:]:
            parent[root(i)] = root(g[0])
    out: dict[int, list[int]] = {}
    for i in range(len(boxes)):
        out.setdefault(root(i), []).append(i)
    return [g for g in out.values() if len(g) > 1]


def _ink_line(ctx, box) -> Quadrilateral:
    """The bubble detector's text box as a text line, with its ink (pixels much darker than the bubble) added to the
    text mask so inpainting erases the strokes. Only for text inside bubbles, whose background is plain."""
    x0, y0, x1, y1 = (round(v) for v in box)
    if ctx.mask_raw is not None:
        crop = cv2.cvtColor(ctx.img_rgb[y0:y1, x0:x1], cv2.COLOR_RGB2GRAY)
        ink = (crop < min(128, int(np.median(crop)) - 60)).astype(np.uint8) * 255
        ink = cv2.dilate(ink, np.ones((3, 3), np.uint8))
        region = ctx.mask_raw[y0:y1, x0:x1]
        np.maximum(region, ink[:region.shape[0], :region.shape[1]].astype(region.dtype), out=region)
    return Quadrilateral(np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]]), "", 1.0)


def _inside(small, big) -> bool:
    return _overlap(small, big) > 0.7 and _overlap(big, small) < 0.9


def _new_lines(existing: list, added: list) -> list:
    """Lines from the second look that are not already known: not mostly covered by an existing line or by an
    earlier new one (search areas overlap)."""
    out = []
    for a in added:
        if not any(_overlap(a, t) > 0.5 for t in existing if not _inside(t, a)) and not any(
                _overlap(a, b) > 0.5 for b in out):
            out.append(a)
    return out


def _fill_bubbles(img_rgb: np.ndarray, mask: np.ndarray, bubbles: list) -> tuple[np.ndarray, np.ndarray | None]:
    """Erase text in plain bubbles by painting the bubble's own colour: where the ground around a bubble's text (a
    ring just outside the text mask, inside the bubble) is one flat colour, the text pixels get that colour. Cleaner
    than inpainting (no smudges) and, when every erased pixel is covered, much faster. Returns the filled image and
    the mask pixels still needing inpainting (None: nothing filled)."""
    if mask is None or not bubbles:
        return img_rgb, None
    text = mask > 0
    if text.shape != img_rgb.shape[:2]:
        return img_rgb, None
    filled, rest, any_filled = img_rgb.copy(), text.copy(), False
    h, w = text.shape
    for x0, y0, x1, y1 in bubbles:
        x0, y0, x1, y1 = max(0, int(x0)), max(0, int(y0)), min(w, int(x1)), min(h, int(y1))
        inside = text[y0:y1, x0:x1]
        if not inside.any():
            continue
        grown = cv2.dilate(inside.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
        ring = img_rgb[y0:y1, x0:x1][grown & ~inside].astype(np.int16)
        if len(ring) < 50:
            continue
        colour = np.median(ring, axis=0)
        # Plain if nearly all of the ring is that colour (letter edges fringe it with grey; an outline or art
        # inside the ring would fail this, so the fill never paints over them).
        if (np.abs(ring - colour).max(axis=1) <= 12).mean() < 0.85:
            continue
        colour = colour.astype(np.uint8)
        filled[y0:y1, x0:x1][inside] = colour
        rest[y0:y1, x0:x1][inside] = False
        any_filled = True
    return filled, (rest if any_filled else None)


def _locate(image: bytes, screen: bytes) -> dict | None:
    """The box (x, y, w, h in the screenshot's pixels) where the image is shown, scaled and maybe partly scrolled out
    of view: ORB features matched between the two and a scale-and-shift fitted with RANSAC; a scaled template
    match if the image has too few features. None if it is not on the screenshot."""
    src = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_GRAYSCALE)
    scr = cv2.imdecode(np.frombuffer(screen, np.uint8), cv2.IMREAD_GRAYSCALE)
    if src is None or scr is None:
        return None
    ks, kd = min(1.0, 1600 / max(src.shape)), min(1.0, 1600 / max(scr.shape))
    s_small = cv2.resize(src, None, fx=ks, fy=ks, interpolation=cv2.INTER_AREA) if ks < 1 else src
    d_small = cv2.resize(scr, None, fx=kd, fy=kd, interpolation=cv2.INTER_AREA) if kd < 1 else scr
    orb = cv2.ORB_create(4000)
    k1, d1 = orb.detectAndCompute(s_small, None)
    k2, d2 = orb.detectAndCompute(d_small, None)
    if d1 is not None and d2 is not None and len(k1) >= 20 and len(k2) >= 20:
        pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(d1, d2, k=2)
        good = [m for m, n2 in (p for p in pairs if len(p) == 2) if m.distance < 0.75 * n2.distance]
        if len(good) >= 15:
            a = np.float32([k1[m.queryIdx].pt for m in good]) / ks
            b = np.float32([k2[m.trainIdx].pt for m in good]) / kd
            m, inliers = cv2.estimateAffinePartial2D(a, b, method=cv2.RANSAC, ransacReprojThreshold=4.0)
            if m is not None and int(inliers.sum()) >= 15:
                scale = math.hypot(m[0, 0], m[1, 0])
                if abs(math.atan2(m[1, 0], m[0, 0])) < 0.02 and scale > 0.05:  # shown upright, just scaled
                    x, y = float(m[0, 2]), float(m[1, 2])
                    return {"x": round(x), "y": round(y), "w": round(src.shape[1] * scale),
                            "h": round(src.shape[0] * scale), "inliers": int(inliers.sum())}
    # Few features (flat artwork): try the image at sizes that fit the screen.
    best = None
    for frac in np.linspace(0.2, 1.0, 17):
        k = frac * min(d_small.shape[0] / s_small.shape[0], d_small.shape[1] / s_small.shape[1])
        t = cv2.resize(s_small, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
        if t.shape[0] < 32 or t.shape[1] < 32:
            continue
        score = cv2.minMaxLoc(cv2.matchTemplate(d_small, t, cv2.TM_CCOEFF_NORMED))
        if best is None or score[1] > best[0]:
            best = (score[1], score[3], t.shape)
    if best and best[0] > 0.85:
        (x, y), (h, w) = best[1], best[2]
        return {"x": round(x / kd), "y": round(y / kd), "w": round(w / kd), "h": round(h / kd), "inliers": 0}
    return None


def _restore_untranslated(original, mask, inpainted, regions, kept):
    """Texts that got no translation keep their original pixels: copy them back over the early inpainting."""
    dropped = [r for r in regions if r not in kept]
    if not dropped:
        return mask, inpainted
    h, w = mask.shape[:2]
    keep = np.zeros((h, w), bool)
    for r in kept:
        x1, y1, x2, y2 = (int(v) for v in r.xyxy)
        keep[max(0, y1 - 24):y2 + 24, max(0, x1 - 24):x2 + 24] = True
    back = np.zeros((h, w), bool)
    for r in dropped:
        x1, y1, x2, y2 = (int(v) for v in r.xyxy)
        back[max(0, y1 - 24):y2 + 24, max(0, x1 - 24):x2 + 24] = True
    back &= ~keep
    inpainted, mask = inpainted.copy(), mask.copy()
    inpainted[back] = original[back]
    mask[back] = 0
    return mask, inpainted


def _number(img: np.ndarray, boxes: list) -> np.ndarray:
    """Mark each line's number at the top left of its text, as in the prompt's numbered lines, so the model can
    tie lines to bubbles and speakers (the best variant in Lippmann et al., COLING 2025)."""
    size = max(12, min(img.shape[:2]) // 40)
    scale = size / 22
    for n, (x0, y0, _x1, _y1) in enumerate(boxes, start=1):
        label = str(n)
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, scale, 2)
        x, y = max(0, int(x0) - tw // 2), max(th + 4, int(y0))
        cv2.rectangle(img, (x - 2, y - th - 4), (x + tw + 2, y + 2), (200, 20, 20), -1)
        cv2.putText(img, label, (x, y - 1), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), 2, cv2.LINE_AA)
    return img


def _picture(img_rgb: np.ndarray, longest: int, numbered: list | None = None) -> str:
    """The page as a small JPEG data URL for the model (made here from the image already in memory: a second
    scaled capture with grim took 0.3 s on a 4K screen)."""
    h, w = img_rgb.shape[:2]
    k = min(1.0, longest / max(h, w))
    small = cv2.resize(img_rgb, (round(w * k), round(h * k)), interpolation=cv2.INTER_AREA) if k < 1 else img_rgb
    if numbered:
        small = _number(small if k < 1 else small.copy(), [[v * k for v in b] for b in numbered])
    _, jpg = cv2.imencode(".jpg", cv2.cvtColor(small, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return "data:image/jpeg;base64," + base64.b64encode(jpg.tobytes()).decode()


def _post_json(url: str, obj) -> dict:
    data = json.dumps(obj, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError("translation failed: " + json.loads(e.read() or b"{}").get("error", str(e))) from None


def make_app(translator: HonyakuTranslator) -> web.Application:
    lock = asyncio.Lock()  # one page at a time on the GPU

    async def translate(request: web.Request) -> web.Response:
        t0 = time.monotonic()
        image = Image.open(io.BytesIO(await request.read()))
        image.load()
        t_decode = time.monotonic() - t0
        config = Config.model_validate(json.loads(request.headers.get("X-Config", "{}")))
        async with lock:
            translator.input_height, translator.timings, translator.read_texts = image.height, {}, []
            translator.pairs = []
            translator.vision = int(request.headers.get("X-Vision", "0") or 0)
            translator.find = int(request.headers.get("X-Find", "0") or 0)
            translator.series = urllib.parse.unquote(request.headers.get("X-Series", ""))
            translator.use_memory = request.headers.get("X-Memory", "on") != "off"
            try:
                ctx = await translator.translate(image, config)
            except torch.OutOfMemoryError:
                torch.cuda.empty_cache()
                log.warning("GPU out of memory")
                # 507: the daemon can free the GPU (unload the local translation model) and try again.
                raise web.HTTPInsufficientStorage(text="GPU out of memory") from None
            timings = dict(translator.timings, decode=t_decode)
            torch.cuda.empty_cache()  # give cached blocks back: the GPU is shared with the local model and the desktop
        if ctx.result is None:
            raise web.HTTPInternalServerError(text="engine produced no image")
        t = time.monotonic()
        out = ctx.result.convert("RGB")
        timings["encode"] = time.monotonic() - t
        timings["total"] = time.monotonic() - t0
        regions = len(ctx.text_regions or [])
        stages = " ".join(f"{k}={v:.2f}" for k, v in timings.items())
        log.info("%dx%d -> %dx%d, %d regions: %s", image.width, image.height, out.width, out.height, regions, stages)
        return web.Response(body=out.tobytes(), content_type="application/octet-stream",
                            headers={"X-Width": str(out.width), "X-Height": str(out.height),
                                     "X-Regions": str(regions), "X-Timings": stages,
                                     "X-Texts": urllib.parse.quote(json.dumps(translator.read_texts)),
                                     "X-Pairs": urllib.parse.quote(json.dumps(translator.pairs))})

    async def locate(request: web.Request) -> web.Response:
        """Where an image (say, a copied original) appears on a screenshot: multipart-free, the body is the image
        and the screenshot's PPM concatenated, with X-Image-Length giving where the first ends."""
        body = await request.read()
        n = int(request.headers["X-Image-Length"])
        found = await asyncio.get_running_loop().run_in_executor(None, _locate, body[:n], body[n:])
        return web.json_response(found)

    async def health(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def release_unused() -> None:
        """Models unloaded after idle stay reserved in PyTorch's cache until it is emptied: empty it between pages."""
        while True:
            await asyncio.sleep(10)
            if not lock.locked():
                torch.cuda.empty_cache()

    async def start_cleanup(app: web.Application) -> None:
        loop = asyncio.get_running_loop()
        # Keep references: asyncio holds tasks only weakly, so unreferenced ones can be collected mid-flight.
        app["tasks"] = [loop.create_task(translator._detector_cleanup_job()),  # unloads idle models
                        loop.create_task(release_unused()),
                        loop.run_in_executor(None, _Bubbles.load, translator.device)]  # not on the first page

    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.add_routes([web.post("/translate", translate), web.post("/locate", locate), web.get("/health", health)])
    app.on_startup.append(start_cleanup)
    return app


def main() -> None:
    logging.basicConfig(level="INFO", format="%(name)s %(levelname)s %(message)s", stream=sys.stdout)
    params = vars(parser.parse_args(["shared"]))  # upstream's defaults for every setting
    params.update(use_gpu=os.environ.get("HONYAKU_ENGINE_CPU") != "1",
                  models_ttl=int(os.environ.get("HONYAKU_MODELS_TTL", "900")))
    translator = HonyakuTranslator(params)
    port = int(os.environ.get("HONYAKU_ENGINE_PORT", "5003"))
    web.run_app(make_app(translator), host="127.0.0.1", port=port, print=None, access_log=None)


if __name__ == "__main__":
    main()

