"use strict";

function captureConversation() {
  const route = /^(?:\/g\/[^/]+)?\/c\/([0-9a-f-]{36})\/?$/i;
  const match = location.pathname.match(route);
  if (location.origin !== "https://chatgpt.com" || !match) {
    throw new Error("Open a saved chat on chatgpt.com first.");
  }
  const transcript = document.querySelector('[data-thread-find-target="conversation"]') ||
    document.querySelector("main");
  if (!transcript) {
    throw new Error("ChatGPT hasn't loaded the conversation.");
  }
  const stopButton = document.querySelector(
    '[data-testid="stop-button"], [data-testid="fruitjuice-stop-button"], ' +
    'form[data-chatgpt-composer] button[aria-label="Stop"]',
  );
  if (stopButton || transcript.querySelector('.result-streaming, [data-is-streaming="true"]')) {
    throw new Error("Wait for the reply to finish and save again.");
  }

  // The Chat/Work layout uses search units instead of message author attributes.
  let turns = transcript.querySelectorAll(
    '[data-content-search-unit-key$=":user"], [data-content-search-unit-key$=":assistant"]',
  );
  if (!turns.length) {
    turns = transcript.querySelectorAll(
      '[data-chatgpt-search-unit-key$=":user"], [data-chatgpt-search-unit-key$=":assistant"]',
    );
  }
  if (!turns.length) {
    turns = transcript.querySelectorAll("[data-message-author-role]");
  }
  const messages = [];
  for (const turn of turns) {
    const searchKey = turn.dataset.contentSearchUnitKey || turn.dataset.chatgptSearchUnitKey;
    const role = searchKey?.split(":").at(-1) || turn.dataset.messageAuthorRole;
    if (!["user", "assistant"].includes(role) || !turn.getClientRects().length) {
      continue;
    }
    const body = role === "user" ?
      turn.querySelector('[data-user-message-bubble="true"]') || turn : turn;
    const markdown = '.markdown, [data-markdown-text-style="assistant-message"]';
    const blocks = [...body.querySelectorAll(markdown)].filter(
      node => !node.parentElement.closest(markdown) && node.getClientRects().length,
    );
    const text = (blocks.length ? blocks.map(node => node.innerText).join("\n\n") :
      body.innerText).trim();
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
