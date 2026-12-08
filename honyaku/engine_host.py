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

from aiohttp import web
from PIL import Image

from manga_translator import Config, MangaTranslator
from manga_translator.args import parser

log = logging.getLogger("honyaku.engine")


def make_app(translator: MangaTranslator) -> web.Application:
    lock = asyncio.Lock()  # one page at a time on the GPU

    async def translate(request: web.Request) -> web.Response:
        t0 = time.monotonic()
        image = Image.open(io.BytesIO(await request.read()))
        image.load()
        config = Config.model_validate(json.loads(request.headers.get("X-Config", "{}")))
        async with lock:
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
    translator = MangaTranslator(params)
    port = int(os.environ.get("HONYAKU_ENGINE_PORT", "5003"))
    web.run_app(make_app(translator), host="127.0.0.1", port=port, print=None, access_log=None)


if __name__ == "__main__":
    main()
