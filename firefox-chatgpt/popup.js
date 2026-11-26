"use strict";

const chatgptAccess = {origins: ["https://chatgpt.com/*"]};

async function saveChat() {
  const status = document.getElementById("status");
  try {
    const [tab] = await browser.tabs.query({active: true, currentWindow: true});
    if (!tab?.url || new URL(tab.url).origin !== "https://chatgpt.com" || tab.incognito) {
      throw new Error("Open a saved chat on ChatGPT in a normal Firefox window.");
    }
    status.textContent = "Reading this chat…";
    const capture = await captureTab(tab.id, await captureRules());
    status.textContent = "Writing to tix…";
    const saved = await storeCapture(capture);
    const noun = saved.messages === 1 ? "turn" : "turns";
    if (saved.kept) {
      status.textContent = `Kept the earlier snapshot of ${saved.messages} ${noun}. This scan had less coverage.`;
    } else if (capture.coverage === "visible-only") {
      status.textContent = `Saved ${saved.messages} visible ${noun}. Couldn't check the whole chat.`;
    } else {
      status.textContent = `Saved ${saved.messages} ${noun} after scanning from top to bottom.`;
    }
  } catch (error) {
    status.textContent = `Save failed. ${error.message}`;
  }
}

async function openSync() {
  try {
    if (!await browser.permissions.request(chatgptAccess)) return;
    const [source] = await browser.tabs.query({active: true, currentWindow: true});
    if (!source?.url || new URL(source.url).origin !== "https://chatgpt.com" || source.incognito) {
      throw new Error("Open ChatGPT in a normal Firefox window to start a sync.");
    }
    const url = new URL(browser.runtime.getURL("sync.html"));
    url.searchParams.set("source", source.id);
    await browser.tabs.create({url: url.href});
  } catch (error) {
    document.getElementById("status").textContent = error.message;
  }
}

window.addEventListener("DOMContentLoaded", () => {
  document.getElementById("sync").addEventListener("click", openSync);
  saveChat();
});
