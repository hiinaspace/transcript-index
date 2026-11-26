"use strict";

const syncKey = "recent-chat-sync";
const maxChats = 20;
const privateAccess = {origins: ["https://chatgpt.com/*"]};

function historyLinks(max) {
  const route = /^(?:\/g\/[^/]+)?\/c\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\/?$/i;
  const entries = new Map();
  if (location.origin !== "https://chatgpt.com") return [];
  const links = document.querySelectorAll(
    'nav a[href], aside a[href], #history a[href], [data-testid="history-item"] a[href], a[data-testid="history-item"][href]'
  );
  for (const link of links) {
    if (entries.size >= max) break;
    if (!link.getClientRects().length || link.closest('[hidden], [inert], [aria-hidden="true"]')) continue;
    const url = new URL(link.href);
    const id = url.origin === location.origin && url.pathname.match(route)?.[1].toLowerCase();
    if (!id || entries.has(id)) continue;
    const title = link.innerText.trim() || link.getAttribute("aria-label") || "Untitled chat";
    entries.set(id, {id, url: url.origin + url.pathname, title});
  }
  return [...entries.values()];
}

async function discoverChats(sourceId) {
  const source = await browser.tabs.get(sourceId);
  if (source.incognito || new URL(source.url).origin !== "https://chatgpt.com") {
    throw new Error("Open ChatGPT in a normal Firefox window and reopen Sync recent chats.");
  }
  const [inventory] = await browser.scripting.executeScript({
    target: {tabId: sourceId},
    func: historyLinks,
    args: [maxChats],
  });
  if (!inventory?.result?.length) {
    throw new Error("No recent chats found. Open the ChatGPT history sidebar and try again.");
  }
  return inventory.result;
}

async function loadScanTab(tabId, rules, expectedId) {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    const tab = await browser.tabs.get(tabId);
    if (tab.status === "complete") {
      if (!tab.url || new URL(tab.url).origin !== "https://chatgpt.com") {
        throw new Error("ChatGPT redirected this chat. Check that you're signed in.");
      }
      if (!new URL(tab.url).pathname.replace(/\/$/, "").toLowerCase().endsWith("/c/" + expectedId)) {
        throw new Error("ChatGPT did not open the expected chat.");
      }
      const [ready] = await browser.scripting.executeScript({
        target: {tabId},
        func: (selectors) => selectors.some(selector =>
          [...document.querySelectorAll(selector)].some(node =>
            node.getClientRects().length && !node.closest('[hidden], [inert], [aria-hidden="true"]')
          )
        ),
        args: [rules.turns.filter(turn => turn.role === "user").map(turn => turn.selector)],
      });
      if (ready?.result) {
        const capture = await captureTab(tabId, rules);
        if (capture.id.toLowerCase() !== expectedId) throw new Error("ChatGPT opened a different chat.");
        return capture;
      }
    }
    await new Promise(resolve => setTimeout(resolve, 300));
  }
  throw new Error("Timed out waiting for the chat transcript.");
}

function renderSync(queue, running = false) {
  const progress = document.getElementById("progress");
  const run = document.getElementById("run");
  const list = document.getElementById("chats");
  run.disabled = running;
  document.getElementById("restart").hidden = running || !queue?.entries.some(entry => !entry.saved);
  run.textContent = queue?.entries.some(entry => !entry.saved)
    ? "Resume or retry missing chats"
    : "Sync visible history";
  if (!queue) {
    progress.textContent = `Reads up to ${maxChats} chats visible in the history sidebar when you start.`;
    list.replaceChildren();
    return;
  }
  const done = queue.entries.filter(entry => entry.saved).length;
  progress.textContent = `${done} of ${queue.entries.length} chats saved.` +
    (running ? " Keep this tab open while syncing." : "");
  list.replaceChildren(...queue.entries.map(entry => {
    const li = document.createElement("li");
    li.textContent = `${entry.title} — ${entry.saved ? "Saved" : entry.error || "Pending"}`;
    return li;
  }));
}

async function runSync(sourceId, fresh = false) {
  const run = document.getElementById("run");
  run.disabled = true;
  try {
    await navigator.locks.request(syncKey, {ifAvailable: true}, async lock => {
      if (!lock) throw new Error("Sync is running in another tab.");
      if (!await browser.permissions.contains(privateAccess)) {
        throw new Error("Reopen Sync recent chats from the toolbar to give Firefox access.");
      }
      const source = await browser.tabs.get(sourceId);
      if (source.incognito || !source.url || new URL(source.url).origin !== "https://chatgpt.com") {
        throw new Error("Reopen Sync recent chats from a ChatGPT tab in your normal window.");
      }
      let queue = (await browser.storage.local.get(syncKey))[syncKey];
      if (fresh || !queue || queue.entries.every(entry => entry.saved)) {
        queue = {cookieStoreId: source.cookieStoreId, entries: await discoverChats(sourceId)};
        await browser.storage.local.set({[syncKey]: queue});
      } else if (queue.cookieStoreId !== source.cookieStoreId) {
        throw new Error("Open the sync from the Firefox container that started it.");
      }
      const rules = await captureRules();
      const worker = await browser.tabs.duplicate(sourceId, {active: false});
      const closeWorker = () => browser.tabs.remove(worker.id).catch(() => {});
      window.addEventListener("pagehide", closeWorker, {once: true});
      try {
        renderSync(queue, true);
        for (const entry of queue.entries) {
          if (entry.saved) continue;
          entry.error = "Scanning…";
          renderSync(queue, true);
          try {
            await browser.tabs.update(worker.id, {url: entry.url});
            const capture = await loadScanTab(worker.id, rules, entry.id);
            const saved = await storeCapture(capture);
            if (saved.kept || capture.coverage !== "swept") {
              throw new Error("Whole chat unconfirmed. Retry to check coverage.");
            }
            entry.saved = true;
            delete entry.error;
          } catch (error) {
            entry.error = error.message;
          }
          await browser.storage.local.set({[syncKey]: queue});
        }
      } finally {
        window.removeEventListener("pagehide", closeWorker);
        await closeWorker();
      }
      renderSync(queue);
    });
  } catch (error) {
    renderSync((await browser.storage.local.get(syncKey))[syncKey]);
    document.getElementById("progress").textContent = error.message;
  } finally {
    run.disabled = false;
  }
}

window.addEventListener("DOMContentLoaded", async () => {
  const sourceId = Number(new URL(location.href).searchParams.get("source"));
  document.getElementById("run").addEventListener("click", () => runSync(sourceId));
  document.getElementById("restart").addEventListener("click", () => runSync(sourceId, true));
  try {
    renderSync((await browser.storage.local.get(syncKey))[syncKey]);
  } catch (error) {
    document.getElementById("progress").textContent = error.message;
  }
});
