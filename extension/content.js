// honyaku: find the image under the pointer, and show its translation in the page (or the original again).
"use strict";

let pointer = { x: -1, y: -1 };
let context = null;   // the element last right-clicked (for the context-menu item)
let nextId = 1;
addEventListener("pointermove", (e) => { pointer = { x: e.clientX, y: e.clientY }; }, { passive: true, capture: true });
addEventListener("contextmenu", (e) => { context = e.target; pointer = { x: e.clientX, y: e.clientY }; },
                 { capture: true });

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

// A small badge on the image while it is translated, or with the reason it was not.
function badge(el, text, ms) {
  document.querySelectorAll(".honyaku-badge").forEach((b) => { if (b.honyakuFor === el) b.remove(); });
  if (!text) return;
  const r = el.getBoundingClientRect();
  const b = document.createElement("div");
  b.className = "honyaku-badge";
  b.honyakuFor = el;
  b.textContent = text;
  Object.assign(b.style, {
    position: "fixed", left: `${Math.max(4, r.left + 8)}px`, top: `${Math.max(4, r.top + 8)}px`, zIndex: 2147483647,
    background: "rgba(18,18,22,0.88)", color: "#fff", font: "600 13px sans-serif", padding: "5px 12px",
    borderRadius: "999px", boxShadow: "inset 0 0 0 1px rgba(255,176,72,0.5)", pointerEvents: "none",
  });
  document.documentElement.appendChild(b);
  if (ms) setTimeout(() => b.remove(), ms);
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
  if (msg.cmd === "image-at-pointer" || msg.cmd === "image-at-context") {
    let hit = null;
    if (msg.cmd === "image-at-context" && context instanceof HTMLImageElement) {
      hit = { el: context, src: context.dataset.honyakuOriginal || msg.src || context.currentSrc || context.src };
    } else if (pointer.x >= 0) {
      hit = imageAt(pointer.x, pointer.y);
    }
    if (!hit) {
      reply(null);
      return;
    }
    hit.el.dataset.honyakuId ||= String(nextId++);
    reply({ id: hit.el.dataset.honyakuId, src: hit.src, page: location.href, title: document.title,
            shown: hit.el.dataset.honyakuShown === "1" });
  } else if (msg.cmd === "badge") {
    const el = document.querySelector(`[data-honyaku-id="${msg.id}"]`);
    if (el) badge(el, msg.text, msg.ms);
    reply(Boolean(el));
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
