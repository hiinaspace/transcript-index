"use strict";

function captureConversation(rules) {
  const route = /^(?:\/g\/[^/]+)?\/c\/([0-9a-f-]{36})\/?$/i;
  const match = location.pathname.match(route);
  if (location.origin !== "https://chatgpt.com" || !match) {
    throw new Error("Open a saved chat on chatgpt.com first.");
  }
  if ([...document.querySelectorAll(rules.streaming)].some(rendered)) {
    throw new Error("Wait for the reply to finish and save again.");
  }

  function rendered(node) {
    const style = getComputedStyle(node);
    if (style.visibility === "hidden" || node.closest('[hidden], [inert], [aria-hidden="true"]')) {
      return false;
    }
    if (node.getClientRects().length) {
      return true;
    }
    if (style.display !== "contents") {
      return false;
    }
    const range = document.createRange();
    range.selectNodeContents(node);
    return !!range.getClientRects().length;
  }

  const messages = [];
  const counts = [];
  for (const {role, selector, body} of rules.turns) {
    const candidates = [...document.querySelectorAll(selector)];
    const scoped = candidates.filter(node => node.closest(rules.roots));
    const picked = [];
    // Resolve roles independently. Some chats expose new markers on only one side.
    for (const node of (scoped.length ? scoped : candidates)) {
      const bodies = node.matches(body) ? [node] : [...node.querySelectorAll(body)];
      const visible = bodies.filter(rendered);
      const parts = !bodies.length && rendered(node) ? [node] : visible;
      const fresh = parts.filter(part => !picked.some(previous => previous.contains(part)));
      const text = fresh.filter(part => !fresh.some(other => other !== part && other.contains(part)))
        .map(part => part.innerText.trim()).filter(Boolean).join("\n\n");
      if (text) {
        picked.push(...fresh);
        messages.push({node, role, text});
      }
    }
    counts.push(`${role} ${picked.length}/${candidates.length}`);
  }
  if (!messages.some(message => message.role === "user")) {
    throw new Error(`No user turns found (${counts.join(", ")}). Let the chat load before saving.`);
  }
  messages.sort((a, b) => a.node.compareDocumentPosition(b.node) & Node.DOCUMENT_POSITION_PRECEDING ? 1 : -1);
  return {
    version: 1,
    id: match[1],
    title: document.title,
    messages: messages.map(({role, text}) => ({role, text})),
  };
}

async function askHost(payload) {
  try {
    return await browser.runtime.sendNativeMessage("tix_chatgpt", payload);
  } catch (error) {
    throw new Error("Firefox could not reach the tix helper. " + error.message);
  }
}

async function saveChat() {
  const status = document.getElementById("status");
  try {
    const [tab] = await browser.tabs.query({active: true, currentWindow: true});
    if (!tab?.url || new URL(tab.url).origin !== "https://chatgpt.com" || tab.incognito) {
      throw new Error("Open a saved ChatGPT chat in a normal Firefox window.");
    }
    const config = await askHost({version: 1, action: "capture_rules"});
    if (!config?.rules) {
      throw new Error("The tix helper could not provide capture rules. Update the local checkout.");
    }
    const [capture] = await browser.scripting.executeScript({
      target: {tabId: tab.id},
      func: captureConversation,
      args: [config.rules],
    });
    if (!capture?.result) {
      throw new Error(capture?.error?.message || "Could not read the open ChatGPT conversation.");
    }
    status.textContent = "Writing to tix…";
    const saved = await askHost(capture.result);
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
