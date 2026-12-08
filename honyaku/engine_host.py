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

from aiohttp import web
from PIL import Image

from manga_translator import Config, MangaTranslator
from manga_translator.args import parser
from manga_translator.utils import BASE_PATH

from honyaku import layout

log = logging.getLogger("honyaku.engine")
FONTS = os.path.join(BASE_PATH, "fonts")


class HonyakuTranslator(MangaTranslator):
    """The upstream pipeline with honyaku's lettering: each text's space is found before translation (so the
    model can be told how much room each line has) and the English is fitted into it at rendering."""

    proxy_url = os.environ.get("CUSTOM_OPENAI_API_BASE", "http://127.0.0.1:5010/v1").rsplit("/v1", 1)[0]
    font = layout.Lettering(os.path.join(FONTS, "anime_ace_3.ttf"), os.path.join(FONTS, "Arial-Unicode-Regular.ttf"))
    input_height = 0

    def _scale(self, ctx) -> float:
        return ctx.img_rgb.shape[0] / self.input_height if self.input_height else 1.0

    async def _run_text_translation(self, config, ctx):
        regions = ctx.text_regions or []
        if regions:
            boxes = [tuple(int(v) for v in r.xyxy) for r in regions]
            glyphs = [max(8, int(r.font_size)) for r in regions]
            spaces = layout.find_spaces(ctx.img_rgb, ctx.mask_raw, boxes, glyphs)
            room = {}
            hints = layout.budgets(spaces, glyphs, [r.text for r in regions], self._scale(ctx))
            for r, sp, chars in zip(regions, spaces, hints, strict=True):
                r.honyaku_space = sp
                room[r.text] = chars
            _post_json(self.proxy_url + "/honyaku/room", room)
        return await super()._run_text_translation(config, ctx)

    async def _run_text_rendering(self, config, ctx):
        regions = [r for r in (ctx.text_regions or []) if getattr(r, "honyaku_space", None) is not None]
        if not regions:
            return await super()._run_text_rendering(config, ctx)
        page, _ = layout.letter_page(ctx.img_inpainted, ctx.img_rgb, ctx.mask_raw, regions, self.font,
                                     self._scale(ctx), [r.honyaku_space for r in regions])
        return page


def _post_json(url: str, obj) -> None:
    try:
        req = urllib.request.Request(url, json.dumps(obj, ensure_ascii=False).encode(),
                                     {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).close()
    except OSError as e:  # only a hint for the translator
        log.warning("could not send lettering space to the proxy: %s", e)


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
