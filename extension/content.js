// honyaku: find the image under the pointer, and show its translation in the page (or the original again).
"use strict";

let pointer = { x: -1, y: -1 };
let nextId = 1;
addEventListener("pointermove", (e) => { pointer = { x: e.clientX, y: e.clientY }; }, { passive: true, capture: true });

function imageAt(x, y) {
  for (const el of document.elementsFromPoint(x, y)) {
    if (el instanceof HTMLImageElement && el.naturalWidth >= 64 && el.naturalHeight >= 64) {
      return { el, src: el.dataset.honyakuOriginal || el.currentSrc || el.src };
    }
    const bg = getComputedStyle(el).backgroundImage;
    const m = bg && bg.match(/url\(["']?(.*?)["']?\)/);
    if (m && el.clientWidth >= 64 && el.clientHeight >= 64) {
      return { el, src: el.dataset.honyakuOriginal || new URL(m[1], location.href).href };
    }
  }
  return null;
}

function show(el, url) {
  if (!el.dataset.honyakuOriginal) {
    if (el instanceof HTMLImageElement) {
      el.dataset.honyakuOriginal = el.currentSrc || el.src;
      el.dataset.honyakuSrcset = el.srcset || "";
    } else {
      el.dataset.honyakuOriginal = getComputedStyle(el).backgroundImage.match(/url\(["']?(.*?)["']?\)/)[1];
      el.dataset.honyakuBackground = el.style.backgroundImage || "";
    }
  }
  if (el instanceof HTMLImageElement) {
    el.srcset = "";
    el.src = url;
  } else {
    el.style.backgroundImage = `url("${url}")`;
  }
  el.dataset.honyakuShown = "1";
}

function restore(el) {
  if (el instanceof HTMLImageElement) {
    el.src = el.dataset.honyakuOriginal;
    el.srcset = el.dataset.honyakuSrcset || "";
  } else {
    el.style.backgroundImage = el.dataset.honyakuBackground || "";
  }
  delete el.dataset.honyakuShown;
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.cmd === "image-at-pointer") {
    const hit = pointer.x >= 0 ? imageAt(pointer.x, pointer.y) : null;
    if (!hit) {
      reply(null);
      return;
    }
    hit.el.dataset.honyakuId ||= String(nextId++);
    reply({ id: hit.el.dataset.honyakuId, src: hit.src, page: location.href, title: document.title,
            shown: hit.el.dataset.honyakuShown === "1" });
  } else if (msg.cmd === "show" || msg.cmd === "original") {
    const el = document.querySelector(`[data-honyaku-id="${msg.id}"]`);
    if (el) {
      if (msg.cmd === "show") {
        show(el, msg.url);
      } else {
        restore(el);
      }
    }
    reply(Boolean(el));
  }
});
