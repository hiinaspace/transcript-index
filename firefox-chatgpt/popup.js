"use strict";

function captureConversation(rules, sweep = false) {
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

  function collectLinks(parts) {
    const links = new Map();
    for (const part of parts) {
      const anchors = [...part.querySelectorAll("a[href]")];
      if (part.matches("a[href]")) anchors.unshift(part);
      for (const anchor of anchors) {
        if (!rendered(anchor)) continue;
        let url;
        try {
          url = new URL(anchor.href);
        } catch {
          continue;
        }
        if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) continue;
        const label = anchor.innerText.trim().replace(/\s+/g, " ");
        if (!links.get(url.href)) links.set(url.href, label);
      }
    }
    return links;
  }

  function snapshot(scope = document) {
    const messages = [];
    const counts = [];
    for (const {role, selector, body} of rules.turns) {
      const candidates = [...scope.querySelectorAll(selector)];
      const scoped = candidates.filter(node => node.closest(rules.roots));
      const picked = [];
      // Resolve roles independently. Some chats expose new markers on only one side.
      for (const node of (scoped.length ? scoped : candidates)) {
        const bodies = node.matches(body) ? [node] : [...node.querySelectorAll(body)];
        const visible = bodies.filter(rendered);
        const parts = !bodies.length && rendered(node) ? [node] : visible;
        const fresh = parts.filter(part => !picked.some(previous => previous.contains(part)));
        const distinct = fresh.filter(part => !fresh.some(other => other !== part && other.contains(part)));
        const text = distinct.map(part => {
          // ChatGPT clips long prompts with CSS and adds a Show more button.
          // The bubble still contains the whole prompt in its text nodes.
          if (sweep && role === "user" && part.matches('[data-user-message-bubble="true"], .whitespace-pre-wrap')) {
            return part.textContent.trim();
          }
          return part.innerText.trim();
        }).filter(Boolean).join("\n\n");
        if (text) {
          picked.push(...fresh);
          messages.push({node, role, text, links: collectLinks(distinct)});
        }
      }
      counts.push(`${role} ${picked.length}/${candidates.length}`);
    }
    if (!sweep && !messages.some(message => message.role === "user")) {
      throw new Error(`No user turns found (${counts.join(", ")}). Let the chat load before saving.`);
    }
    messages.sort((a, b) => a.node.compareDocumentPosition(b.node) & Node.DOCUMENT_POSITION_PRECEDING ? 1 : -1);
    return messages;
  }

  function payload(messages) {
    return {
      version: 1,
      id: match[1],
      title: document.title,
      messages: messages.map(({role, text, links}) => {
        const entries = [...links].filter(([url]) => !text.includes(url));
        const list = entries.map(([url, label]) => label ? `- ${label} — ${url}` : `- ${url}`);
        return {role, text: list.length ? text + "\n\nLinks:\n" + list.join("\n") : text};
      }),
    };
  }

  if (!sweep) return payload(snapshot());

  const scroller = [...document.querySelectorAll(".thread-scroll-container")]
    .find(node => rendered(node) && node.clientHeight);
  if (!scroller) {
    if (/\bLoading older messages[.…]*/i.test(document.body?.innerText || "")) {
      throw new Error("Older messages are loading. Try again when the chat is ready.");
    }
    return payload(snapshot());
  }

  return sweepConversation();

  async function sweepConversation() {
    const start = scroller.scrollTop;
    const initialPath = location.pathname;
    const deadline = performance.now() + 150000;
    const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
    const incomplete = () => new Error("Couldn't verify the whole chat. Let older messages load and try again.");
    const atBottom = () => scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2;
    const olderLoading = () => /^\s*Loading older messages(?:…|\.{3})?\s*$/im.test(scroller.innerText);
    const ids = "[data-chatgpt-search-unit-key], [data-content-search-unit-key], [data-message-id]";

    function check() {
      if (performance.now() > deadline || !scroller.isConnected ||
          initialPath !== location.pathname || [...document.querySelectorAll(rules.streaming)].some(rendered)) {
        throw incomplete();
      }
    }

    async function move(top) {
      check();
      scroller.scrollTo({top, behavior: "instant"});
      await pause(90);
      check();
    }

    try {
      // Prepending history can move scrollTop away from zero as ChatGPT
      // preserves the current reading position. Keep asking for the top.
      let stable = 0;
      let previousHeight = -1;
      while (stable < 4) {
        await move(0);
        const height = scroller.scrollHeight;
        stable = scroller.scrollTop <= 2 && height === previousHeight && !olderLoading() ? stable + 1 : 0;
        previousHeight = height;
        await pause(160);
      }

      const messages = new Map();
      let position = -1;
      let stalled = 0;
      let bottom = 0;
      while (bottom < 4) {
        check();
        let current = snapshot(scroller);
        for (let retry = 0; retry < 5 && !current.length; retry++) {
          await pause(160);
          check();
          current = snapshot(scroller);
        }
        const now = scroller.scrollTop;
        if (!current.length || olderLoading() ||
            (position >= 0 && (now < position - 2 || now - position >= scroller.clientHeight)) ||
            (position < 0 && current[0].role !== "user")) {
          throw incomplete();
        }
        let appended = false;
        const seen = new Set();
        for (const message of current) {
          const node = message.node.closest(ids) || message.node.querySelector(ids);
          const id = node && (node.getAttribute("data-chatgpt-search-unit-key") ||
            node.getAttribute("data-content-search-unit-key") || node.getAttribute("data-message-id"));
          if (!id) throw incomplete();
          const key = message.role + ":" + id;
          const old = messages.get(key);
          if (!seen.has(key)) {
            // Previously collected messages must precede any new messages
            // in a forward sweep. A late mount would break the saved order.
            if (old && appended) throw incomplete();
            if (!old) appended = true;
            seen.add(key);
          }
          if (old) {
            if (message.text.length > old.text.length) old.text = message.text;
            for (const [url, label] of message.links) {
              if (!old.links.get(url)) old.links.set(url, label);
            }
          } else {
            messages.set(key, {role: message.role, text: message.text, links: message.links});
          }
        }
        stalled = now <= position + 1 ? stalled + 1 : 0;
        bottom = atBottom() ? bottom + 1 : 0;
        if (!bottom && stalled >= 12) throw incomplete();
        position = now;
        await move(now + Math.max(1, scroller.clientHeight * 0.4));
      }
      return payload([...messages.values()]);
    } finally {
      if (scroller.isConnected && initialPath === location.pathname) {
        scroller.scrollTo({top: start, behavior: "instant"});
      }
    }
  }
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
    status.textContent = "Loading and reading the whole chat…";
    const [capture] = await browser.scripting.executeScript({
      target: {tabId: tab.id},
      func: captureConversation,
      args: [config.rules, true],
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
