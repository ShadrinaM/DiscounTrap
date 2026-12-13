"use strict";
// Generated on the laptop by DiscounTrap. This is not a Telegram token.
importScripts("local.js");

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const hex = data => Array.from(new Uint8Array(data), b => b.toString(16).padStart(2, "0")).join("");
let socket;

async function sign(text) {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", encoder.encode(LOCAL_KEY),
    {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
  return hex(await crypto.subtle.sign("HMAC", key, encoder.encode(text)));
}

// Runs in the isolated world of the temporary tab. Only send product fields.
function readProduct() {
  const status = performance.getEntriesByType("navigation")[0]?.responseStatus;
  const text = document.title + "\n" + (document.body?.innerText || "").slice(0, 7000);
  if ([403, 429].includes(status) ||
      /captcha|подтвердите, что вы не робот|провер[ья]ем.{0,30}браузер|it seems there is no connection|похоже, (что )?нет соединения|доступ ограничен|access denied|fab_(chlg|nmk)_/i.test(text)) {
    return {error: "blocked"};
  }
  if (status >= 400) return {error: "load"};
  const widgets = document.querySelectorAll('div[id^="state-webPrice-"]');
  if (!widgets.length) return {error: "missing"};
  if (widgets.length > 8) return {error: "invalid"};
  try {
    const states = Array.from(widgets, el => {
      const {isAvailable, price, cardPrice, link} = JSON.parse(el.dataset.state);
      const ids = typeof link === "string" ?
        new URL(link, location.href).searchParams.getAll("product_id") : [];
      return JSON.stringify({isAvailable, price, cardPrice,
        link: ids.length ? "?product_id=" + encodeURIComponent(ids.join(",")) : ""});
    });
    const canonical = Array.from(document.querySelectorAll('link[rel="canonical"]'), el =>
      new URL(el.href).pathname);
    return {url: location.origin + location.pathname, canonical, states,
      name: (document.querySelector("h1")?.innerText || "").slice(0, 250)};
  } catch {
    return {error: "invalid"};
  }
}

async function check(url, ws) {
  if (!/^https:\/\/(www\.)?ozon\.ru\/(t\/[A-Za-z0-9_-]+|product\/([A-Za-z0-9_-]+-)?[0-9]+)\/?$/.test(url)) {
    return {error: "invalid"};
  }
  const tab = await chrome.tabs.create({url, active: false});
  let selected = false;
  const onActivated = info => {
    if (info.tabId === tab.id) selected = true;
  };
  chrome.tabs.onActivated.addListener(onActivated);
  try {
    const deadline = Date.now() + 32000;
    let result = {error: "load"};
    while (Date.now() < deadline && ws.readyState === WebSocket.OPEN) {
      await delay(700);
      const current = await chrome.tabs.get(tab.id);
      if (selected || current.active) return {error: "load"};
      if (current.status !== "complete") continue;
      const [injection] = await chrome.scripting.executeScript({
        target: {tabId: tab.id}, func: readProduct
      });
      result = injection.result;
      if (result?.error !== "missing") return result;
    }
    return result;
  } finally {
    // Leave the tab open if the user took it over.
    const current = await chrome.tabs.get(tab.id).catch(() => null);
    chrome.tabs.onActivated.removeListener(onActivated);
    if (!selected && current && !current.active && (!current.url || current.url === url ||
        /^https:\/\/(www\.)?ozon\.ru\/(product|t)\//.test(current.url))) {
      await chrome.tabs.remove(tab.id).catch(() => {});
    }
  }
}

function badge(connected) {
  chrome.action.setBadgeText({text: connected ? "ON" : "OFF"});
  chrome.action.setBadgeBackgroundColor({color: connected ? "#00754c" : "#6b7280"});
  chrome.action.setTitle({title: connected ? "DiscounTrap подключён" : "Подключить к DiscounTrap"});
}

function connect() {
  if (socket && socket.readyState <= WebSocket.OPEN) return;
  const ws = socket = new WebSocket("ws://127.0.0.1:47631");
  let expected, heartbeat, busy = false;
  const timeout = setTimeout(() => ws.close(), 9000);
  ws.onclose = () => {
    clearInterval(heartbeat);
    clearTimeout(timeout);
    if (socket === ws) badge(false);
  };
  ws.onmessage = async event => {
    try {
      const message = JSON.parse(event.data);
      if (!expected) {
        if (!/^[0-9a-f]{64}$/.test(message.challenge)) return ws.close();
        const nonce = hex(crypto.getRandomValues(new Uint8Array(32)));
        const payload = message.challenge + nonce;
        expected = await sign("monitor:" + payload);
        ws.send(JSON.stringify({nonce, proof: await sign("extension:" + payload)}));
      } else if (!heartbeat) {
        if (message.proof !== expected) return ws.close();
        clearTimeout(timeout);
        heartbeat = setInterval(() => ws.send("keepalive"), 20000);
        badge(true);
      } else if (!busy && /^[0-9a-f]{32}$/.test(message.id)) {
        busy = true;
        const result = await check(message.url, ws).catch(() => ({error: "load"}));
        busy = false;
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({id: message.id, ...result}));
      }
    } catch {
      ws.close();
    }
  };
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === "reconnect") connect();
});
chrome.action.onClicked.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
chrome.alarms.create("reconnect", {periodInMinutes: 0.5});
connect();
