"""honyaku's engine host: manga-image-translator in one process. Runs with the engine's venv Python.

Replaces upstream's server + worker pair, which pickled every image between two processes and streamed the
PNG result back line by line (about 2 s of a 4K page in testing).

POST /translate   body: the capture (PNG or PPM); header X-Config: engine settings as JSON
                  -> raw RGB pixels; headers X-Width, X-Height, X-Regions (text regions drawn)
GET  /health      -> "ok"
"""
import asyncio
import io
import json
import logging
import os
import sys
import time
import urllib.request

import numpy as np
from aiohttp import web
from PIL import Image

from manga_translator import Config, MangaTranslator
from manga_translator.args import parser
from manga_translator.utils import BASE_PATH

from honyaku import layout

log = logging.getLogger("honyaku.engine")
FONTS = os.path.join(BASE_PATH, "fonts")


class HonyakuTranslator(MangaTranslator):
    """The upstream pipeline with honyaku's translation and lettering: each text's space is found first, the lines
    and the room each has go to honyaku's translator, and the English is fitted into those spaces."""

    translator_url = os.environ.get("HONYAKU_TRANSLATOR", "http://127.0.0.1:5010")
    font = layout.Lettering(os.path.join(FONTS, "anime_ace_3.ttf"), os.path.join(FONTS, "Arial-Unicode-Regular.ttf"))
    input_height = 0

    def _scale(self, ctx) -> float:
        return ctx.img_rgb.shape[0] / self.input_height if self.input_height else 1.0

    async def _run_text_translation(self, config, ctx):
        regions = ctx.text_regions or []
        if not regions:
            return []
        boxes = [tuple(int(v) for v in r.xyxy) for r in regions]
        glyphs = [max(8, int(r.font_size)) for r in regions]
        spaces = layout.find_spaces(ctx.img_rgb, ctx.mask_raw, boxes, glyphs)
        lines = [r.text for r in regions]
        room = layout.budgets(spaces, glyphs, lines, self._scale(ctx))
        # Start the translation first, then erase the text while the model writes: neither needs the other.
        request = asyncio.get_running_loop().run_in_executor(
            None, _post_json, self.translator_url + "/translate", {"lines": lines, "room": room})
        cleaned = await self._erase_early(config, ctx)
        reply = await request
        kept = []
        for r, sp, text in zip(regions, spaces, reply["translations"], strict=True):
            r.honyaku_space, r.translation = sp, (text or "").strip()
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
        regions = ctx.text_regions or []
        if not regions:
            return ctx.img_inpainted
        page, _ = layout.letter_page(ctx.img_inpainted, ctx.img_rgb, ctx.mask_raw, regions, self.font,
                                     self._scale(ctx), [r.honyaku_space for r in regions])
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
        config = Config.model_validate(json.loads(request.headers.get("X-Config", "{}")))
        async with lock:
            translator.input_height = image.height
            ctx = await translator.translate(image, config)
        if ctx.result is None:
            raise web.HTTPInternalServerError(text="engine produced no image")
        out = ctx.result.convert("RGB")
        regions = len(ctx.text_regions or [])
        log.info("%dx%d -> %dx%d, %d regions, %.2f s", image.width, image.height, out.width, out.height,
                 regions, time.monotonic() - t0)
        return web.Response(body=out.tobytes(), content_type="application/octet-stream",
                            headers={"X-Width": str(out.width), "X-Height": str(out.height),
                                     "X-Regions": str(regions)})

    async def health(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def start_cleanup(_: web.Application) -> None:
        asyncio.get_running_loop().create_task(translator._detector_cleanup_job())  # unloads idle models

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
