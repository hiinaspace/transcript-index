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

async function saveChat() {
  const status = document.getElementById("status");
  try {
    const [tab] = await browser.tabs.query({active: true, currentWindow: true});
    if (!tab?.url || new URL(tab.url).origin !== "https://chatgpt.com" || tab.incognito) {
      throw new Error("Open a saved ChatGPT chat in a normal Firefox window.");
    }
    const [capture] = await browser.scripting.executeScript({
      target: {tabId: tab.id},
      func: captureConversation,
    });
    if (!capture?.result) {
      throw new Error(capture?.error?.message || "Could not read the open ChatGPT conversation.");
    }
    status.textContent = "Writing to tix…";
    let saved;
    try {
      saved = await browser.runtime.sendNativeMessage("tix_chatgpt", capture.result);
    } catch (error) {
      throw new Error("Firefox could not reach the tix helper. " + error.message);
    }
    if (!saved?.ok) {
      throw new Error(saved?.error || "The tix helper did not confirm the save.");
    }
    const noun = saved.messages === 1 ? "turn" : "turns";
    status.textContent = `Saved ${saved.messages} ${noun} to tix.`;
  } catch (error) {
    status.textContent = `Save failed. ${error.message}`;
  }
}

window.addEventListener("DOMContentLoaded", saveChat);
