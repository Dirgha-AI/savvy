// Savvy Browser Bridge - Manifest V3 service worker (no build step, no deps).
//
// One local WebSocket carries JSON: {id, method, params} in,
// {id, result} | {id, error} out, and chrome.debugger.onEvent streamed back as
// {id: null, event, params, tabId}. Commands are forwarded to
// chrome.debugger.sendCommand after attaching to the active tab on demand
// (CDP version 1.3). Fail closed: no tab, no attach or no command -> {id, error}.
//
// popup.html loads this same file because MV3 forbids inline scripts and the
// popup is not allowed a file of its own: the worker half runs only when
// `window` is undefined, the popup half only when #status exists.

"use strict";

const DEFAULT_PORT = 9223;
const CDP_VERSION = "1.3";
const RECONNECT_MIN_MS = 500;
const RECONNECT_MAX_MS = 10000;

// ---- shared helpers -------------------------------------------------------

function storageGet(defaults) {
  return new Promise((resolve) => chrome.storage.local.get(defaults, resolve));
}

function storageSet(values) {
  return new Promise((resolve) => chrome.storage.local.set(values, resolve));
}

// ---- popup half -----------------------------------------------------------

function initPopup() {
  const statusEl = document.getElementById("status");
  const portEl = document.getElementById("port");
  const saveEl = document.getElementById("save");
  if (!statusEl || !portEl || !saveEl) return;

  const render = () => {
    chrome.storage.local.get({ port: DEFAULT_PORT, bridgeStatus: null }, (data) => {
      const status = data.bridgeStatus;
      const connected = Boolean(status && status.connected);
      statusEl.textContent = connected
        ? `connected to ws://127.0.0.1:${data.port}`
        : `disconnected - is Savvy listening on ws://127.0.0.1:${data.port}?`;
      statusEl.className = connected ? "ok" : "bad";
      if (document.activeElement !== portEl) portEl.value = String(data.port);
    });
  };

  saveEl.addEventListener("click", () => {
    const port = Number.parseInt(portEl.value, 10);
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      statusEl.textContent = "port must be 1-65535";
      statusEl.className = "bad";
      return;
    }
    storageSet({ port });
  });
  chrome.storage.onChanged.addListener(render);
  render();
}

// ---- worker half ----------------------------------------------------------

function initWorker() {
  let socket = null;
  let reconnectTimer = null;
  let reconnectDelay = RECONNECT_MIN_MS;
  let attachedTabId = null;
  let queue = Promise.resolve(); // serialize attach/send so ids can't interleave

  function setStatus(connected, detail) {
    storageSet({ bridgeStatus: { connected, detail } });
  }

  function send(payload) {
    if (!socket || socket.readyState !== WebSocket.OPEN) return false;
    try {
      socket.send(JSON.stringify(payload));
      return true;
    } catch (_) {
      return false;
    }
  }

  function scheduleReconnect() {
    if (reconnectTimer !== null) return;
    const delay = reconnectDelay;
    reconnectDelay = Math.min(reconnectDelay * 2, RECONNECT_MAX_MS);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, delay);
  }

  async function connect() {
    const { port } = await storageGet({ port: DEFAULT_PORT });
    const url = `ws://127.0.0.1:${port}`;
    let ws;
    try {
      ws = new WebSocket(url);
    } catch (_) {
      scheduleReconnect();
      return;
    }
    socket = ws;
    ws.onopen = () => {
      reconnectDelay = RECONNECT_MIN_MS;
      setStatus(true, url);
    };
    ws.onmessage = (message) => {
      queue = queue.then(() => handleMessage(message.data)).catch(() => {});
    };
    ws.onerror = () => {
      try {
        ws.close();
      } catch (_) {
        // already closing
      }
    };
    ws.onclose = () => {
      if (socket !== ws) return;
      socket = null;
      attachedTabId = null;
      setStatus(false, url);
      scheduleReconnect();
    };
  }

  function tabsQuery(query) {
    return new Promise((resolve) => chrome.tabs.query(query, (tabs) => resolve(tabs || [])));
  }

  function debuggerAttach(target) {
    return new Promise((resolve, reject) => {
      chrome.debugger.attach(target, CDP_VERSION, () => {
        const err = chrome.runtime.lastError;
        if (err) reject(new Error(err.message));
        else resolve();
      });
    });
  }

  function debuggerDetach(target) {
    return new Promise((resolve) => {
      chrome.debugger.detach(target, () => {
        void chrome.runtime.lastError;
        resolve();
      });
    });
  }

  function debuggerSend(target, method, params) {
    return new Promise((resolve, reject) => {
      chrome.debugger.sendCommand(target, method, params, (result) => {
        const err = chrome.runtime.lastError;
        if (err) reject(new Error(err.message));
        else resolve(result || {});
      });
    });
  }

  async function ensureAttached() {
    const tabs = await tabsQuery({ active: true, lastFocusedWindow: true });
    const tab = tabs[0];
    if (!tab || typeof tab.id !== "number") throw new Error("no active tab to attach to");
    if (attachedTabId === tab.id) return { tabId: tab.id };
    if (attachedTabId !== null) {
      await debuggerDetach({ tabId: attachedTabId });
      attachedTabId = null;
    }
    try {
      await debuggerAttach({ tabId: tab.id });
    } catch (exc) {
      // "Already attached" may be our own stale attachment after a worker
      // restart; keep going and let sendCommand be the judge. Any other
      // attach error (no permission, chrome:// page, another debugger) is
      // fatal for this request and becomes {id, error}.
      if (!/already attached/i.test(String((exc && exc.message) || exc))) throw exc;
    }
    attachedTabId = tab.id;
    return { tabId: tab.id };
  }

  async function handleMessage(raw) {
    let message;
    try {
      message = JSON.parse(raw);
    } catch (_) {
      return; // not JSON: ignore
    }
    if (!message || typeof message.method !== "string") return;
    if (message.id === undefined || message.id === null) return;
    const { id, method } = message;
    const params = message.params && typeof message.params === "object" ? message.params : {};
    try {
      const target = await ensureAttached();
      const result = await debuggerSend(target, method, params);
      send({ id, result });
    } catch (exc) {
      send({ id, error: String((exc && exc.message) || exc) });
    }
  }

  chrome.debugger.onEvent.addListener((source, method, params) => {
    send({ id: null, event: method, params: params || {}, tabId: source.tabId });
  });
  chrome.debugger.onDetach.addListener((source, reason) => {
    if (source.tabId === attachedTabId) attachedTabId = null;
    send({ id: null, event: "Savvy.detached", params: { reason: reason || "" }, tabId: source.tabId });
  });
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local" || !changes.port) return;
    reconnectDelay = RECONNECT_MIN_MS;
    if (socket) {
      try {
        socket.close();
      } catch (_) {
        // already closing
      }
    } else {
      scheduleReconnect();
    }
  });
  chrome.runtime.onStartup.addListener(() => connect());
  chrome.runtime.onInstalled.addListener(() => connect());
  connect();
}

// ---- entry ----------------------------------------------------------------

if (typeof window === "undefined") {
  initWorker();
} else {
  initPopup();
}
