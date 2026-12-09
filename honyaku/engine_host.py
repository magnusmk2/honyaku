"""honyaku's engine host: manga-image-translator in one process. Runs with the engine's venv Python.

Replaces upstream's server + worker pair, which pickled every image between two processes and streamed the
PNG result back line by line (about 2 s of a 4K page in testing).

POST /translate   body: the capture (PNG or PPM); header X-Config: engine settings as JSON
                  -> raw RGB pixels; headers X-Width, X-Height, X-Regions (text regions drawn)
GET  /health      -> "ok"
"""
import asyncio
import base64
import io
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request

import cv2
import numpy as np
import torch
from aiohttp import web
from PIL import Image

from manga_translator import Config, MangaTranslator
from manga_translator.args import parser
from manga_translator.utils import BASE_PATH
from manga_translator.ocr import model_48px
from manga_translator.utils import sort as sort_module
from manga_translator.utils.panel.kumikolib import Kumiko
from manga_translator.utils.panel.lib import page as panel_page

from honyaku import layout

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


sort_module.get_panels_from_array = _panels

# OCR reads text lines in batches of 16; with 64 a busy screen is one pass instead of two (0.64 -> 0.38 s on 20
# lines). Measured on the benchmark pages: the same text, apart from one stray "." no longer read.
_ocr_chunks = model_48px.chunks
model_48px.chunks = lambda items, _size: _ocr_chunks(items, 64)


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
    vision = 0          # longest side of the page picture for the model (0: none), per request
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
        return await self._timed("detect", super()._run_detection(config, ctx))

    async def _run_ocr(self, config, ctx):
        return await self._timed("ocr", super()._run_ocr(config, ctx))

    async def _run_textline_merge(self, config, ctx):
        return await self._timed("merge", super()._run_textline_merge(config, ctx))

    async def _run_upscaling(self, config, ctx):
        return await self._timed("upscale", super()._run_upscaling(config, ctx))

    async def _run_text_translation(self, config, ctx):
        regions = ctx.text_regions or []
        if not regions:
            return []
        t = time.monotonic()
        boxes = [tuple(int(v) for v in r.xyxy) for r in regions]
        glyphs = [max(8, int(r.font_size)) for r in regions]
        spaces = layout.find_spaces(ctx.img_rgb, ctx.mask_raw, boxes, glyphs)
        lines = [r.text for r in regions]
        room = layout.budgets(spaces, glyphs, lines, self._scale(ctx))
        # Start the translation first, then erase the text while the model writes: neither needs the other.
        self.timings["spaces"] = time.monotonic() - t
        t = time.monotonic()
        picture = _picture(ctx.img_rgb, self.vision) if self.vision else None
        self.timings["picture"] = time.monotonic() - t
        request = asyncio.get_running_loop().run_in_executor(
            None, _post_json, self.translator_url + "/translate", {"lines": lines, "room": room, "image": picture})
        cleaned = await self._timed("erase", self._erase_early(config, ctx))
        reply = await self._timed("wait_model", request)  # the model's time beyond erasing
        kept = []
        kinds = reply.get("kinds") or [None] * len(regions)
        for r, sp, text, kind in zip(regions, spaces, reply["translations"], kinds, strict=True):
            r.honyaku_space, r.translation, r.honyaku_kind = sp, (text or "").strip(), kind or "speech"
            r.target_lang = config.translator.target_lang
            if r.translation and r.translation != r.text.strip():  # nothing to letter: leave the original as it is
                kept.append(r)
        if cleaned is not None:
            ctx.mask, self.early_inpainted = _restore_untranslated(ctx.img_rgb, *cleaned, regions, kept)
        return kept

    early_inpainted = None

    async def _erase_early(self, config, ctx):
        """Mask refinement and inpainting for every text, before the translations are back."""
        try:
            mask = await super()._run_mask_refinement(config, ctx)
            ctx.mask = mask
            inpainted = await super()._run_inpainting(config, ctx)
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


def _picture(img_rgb: np.ndarray, longest: int) -> str:
    """The page as a small JPEG data URL for the model (made here from the image already in memory: a second
    scaled capture with grim took 0.3 s on a 4K screen)."""
    h, w = img_rgb.shape[:2]
    k = min(1.0, longest / max(h, w))
    small = cv2.resize(img_rgb, (round(w * k), round(h * k)), interpolation=cv2.INTER_AREA) if k < 1 else img_rgb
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
            translator.input_height, translator.timings = image.height, {}
            translator.vision = int(request.headers.get("X-Vision", "0") or 0)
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
                                     "X-Regions": str(regions), "X-Timings": stages})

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
                        loop.create_task(release_unused())]

    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.add_routes([web.post("/translate", translate), web.get("/health", health)])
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
