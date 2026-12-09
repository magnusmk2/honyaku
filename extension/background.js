// honyaku: talks to the honyaku daemon. A native-messaging port (dev.local.honyaku) carries commands ("grab the
// image under the pointer") and keeps this worker alive; images go over honyaku's local HTTP endpoint, with the
// token the daemon sends on connecting.
"use strict";

const HOST = "dev.local.honyaku";
let port = null;
let token = null;
let endpoint = null;

function connect() {
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(onHost);
  port.onDisconnect.addListener(() => {
    port = null;
    setTimeout(connect, 5000);   // honyaku not running (yet): try again
  });
}
connect();

// Right-click an image: "Translate image with honyaku" (again on a translated image: the original).
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({ id: "honyaku-image", title: "Translate image with honyaku", contexts: ["image"] });
});
chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== "honyaku-image" || !tab) return;
  let hit = null;
  try {
    hit = await ask(tab, { cmd: "image-at-context", src: info.srcUrl });
    if (!hit) throw new Error("no image there");
    if (!port || !token) throw new Error("honyaku is not running");
    await translate(tab, hit, true);
  } catch (e) {
    if (hit) await chrome.tabs.sendMessage(tab.id, { cmd: "badge", id: hit.id, text: "honyaku: " + (e.message || e), ms: 4000 });
  }
});

async function ask(tab, msg) {
  try {
    return await chrome.tabs.sendMessage(tab.id, msg);
  } catch {   // a tab opened before the extension: add its page script now
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["content.js"] });
    throw new Error("move the pointer over the image once, then try again");
  }
}

function send(msg) {
  if (port) port.postMessage(msg);
}

async function onHost(msg) {
  if (msg.cmd === "hello") {
    token = msg.token;
    endpoint = msg.endpoint;
  } else if (msg.cmd === "grab") {
    try {
      send({ cmd: "done", job: msg.job, result: await grab() });
    } catch (e) {
      send({ cmd: "error", job: msg.job, error: String(e && e.message || e) });
    }
  }
}

async function grab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tab) throw new Error("no browser tab");
  const hit = await ask(tab, { cmd: "image-at-pointer" });
  if (!hit) throw new Error("no image under the pointer");
  return translate(tab, hit, false);
}

async function translate(tab, hit, withBadge) {
  if (hit.shown) {   // already translated: back to the original
    await chrome.tabs.sendMessage(tab.id, { cmd: "original", id: hit.id });
    return "original";
  }
  // Fetch the original file. Image hosts often check which page asked (pixiv does): send that page as the referer.
  const host = new URL(hit.src).hostname;
  await chrome.declarativeNetRequest.updateSessionRules({
    removeRuleIds: [1],
    addRules: [{
      id: 1, priority: 1,
      action: { type: "modifyHeaders", requestHeaders: [{ header: "referer", operation: "set", value: hit.page }] },
      condition: { requestDomains: [host], tabIds: [chrome.tabs.TAB_ID_NONE] },
    }],
  });
  if (withBadge) await chrome.tabs.sendMessage(tab.id, { cmd: "badge", id: hit.id, text: "翻訳中…  Translating" });
  const original = await fetch(hit.src, { credentials: "include" });
  if (!original.ok) throw new Error(`could not fetch the image (HTTP ${original.status})`);
  const res = await fetch(endpoint + "/image", {
    method: "POST", body: await original.blob(),
    headers: { "X-Honyaku-Token": token, "X-Title": encodeURIComponent(tab.title || hit.title || "") },
  });
  if (withBadge) await chrome.tabs.sendMessage(tab.id, { cmd: "badge", id: hit.id, text: "" });
  if (res.status === 204) {
    if (withBadge) await chrome.tabs.sendMessage(tab.id, { cmd: "badge", id: hit.id, text: "No Japanese text", ms: 3000 });
    return "no Japanese";
  }
  if (!res.ok) throw new Error(await res.text());
  const blob = await res.blob();
  const url = await new Promise((resolve) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.readAsDataURL(blob);
  });
  await chrome.tabs.sendMessage(tab.id, { cmd: "show", id: hit.id, url });
  return "translated";
}
