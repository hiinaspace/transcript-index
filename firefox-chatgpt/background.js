"use strict";

function captureConversation() {
  const route = /^(?:\/g\/[^/]+)?\/c\/([0-9a-f-]{36})\/?$/i;
  const match = location.pathname.match(route);
  if (location.origin !== "https://chatgpt.com" || !match) {
    throw new Error("Open a saved chat on chatgpt.com first.");
  }
  const main = document.querySelector("main");
  if (!main) {
    throw new Error("ChatGPT hasn't loaded the conversation.");
  }
  if (document.querySelector('[data-testid="stop-button"], [data-testid="fruitjuice-stop-button"]') ||
      main.querySelector('.result-streaming, [data-is-streaming="true"]')) {
    throw new Error("Wait for the reply to finish and save again.");
  }

  const messages = [];
  for (const turn of main.querySelectorAll("[data-message-author-role]")) {
    const role = turn.dataset.messageAuthorRole;
    if (!["user", "assistant"].includes(role) || !turn.getClientRects().length) {
      continue;
    }
    // ChatGPT wraps normal answer prose and code in Markdown containers.
    const blocks = [...turn.querySelectorAll(".markdown")].filter(
      node => !node.parentElement.closest(".markdown") && node.getClientRects().length,
    );
    const text = (blocks.length ? blocks.map(node => node.innerText).join("\n\n") :
      turn.innerText).trim();
    if (text) {
      messages.push({role, text});
    }
  }
  if (!messages.some(message => message.role === "user")) {
    throw new Error("No user turns found. Let the conversation load before saving.");
  }
  return {version: 1, id: match[1], title: document.title, messages};
}

browser.action.onClicked.addListener(async tab => {
  const tabId = tab.id;
  let label;
  let badge;
  try {
    if (!tab.url || new URL(tab.url).origin !== "https://chatgpt.com" || tab.incognito) {
      throw new Error("Open a saved ChatGPT chat in a normal Firefox window.");
    }
    const [capture] = await browser.scripting.executeScript({
      target: {tabId},
      func: captureConversation,
    });
    if (!capture?.result) {
      throw new Error(capture?.error?.message || "Could not read the open ChatGPT conversation.");
    }
    const saved = await browser.runtime.sendNativeMessage("tix_chatgpt", capture.result);
    if (!saved.ok) {
      throw new Error(saved.error);
    }
    badge = "OK";
    label = `Saved ${saved.messages} rendered turns to tix`;
  } catch (error) {
    badge = "!";
    label = error.message;
  }
  // The tab may close while the native helper is writing.
  await Promise.allSettled([
    browser.action.setBadgeText({tabId, text: badge}),
    browser.action.setTitle({tabId, title: label}),
  ]);
});
