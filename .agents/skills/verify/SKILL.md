---
name: verify
description: Run before committing or reporting a change to transcript-index.
---

# Verify transcript-index

Run `uv run pytest -q` from the checkout. Tests use temporary stores and fixtures.
For changes to Firefox capture, also run `node --test firefox-chatgpt/capture.test.cjs`
and check that the fixture's full answer reaches the framed native host and FTS search
in the Python tests. For live review, use a throwaway ChatGPT conversation, save it
twice, and check that `tix search --service chatgpt` sees the regenerated answer.
