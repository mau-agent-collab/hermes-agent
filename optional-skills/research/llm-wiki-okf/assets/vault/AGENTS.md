# Agent instructions for this vault

This vault is an LLM Wiki whose `wiki/` folder is an Open Knowledge Format (OKF) v0.3 bundle.

1. Load the `llm-wiki-okf` skill before working here (Pi: `/skill:llm-wiki-okf`).
2. Orient first, every session: `python3 tools/llmwiki.py status`, then read `SCHEMA.md` and `wiki/index.md`.
3. Sign with your own name, `<harness>/<model>`: pass `--by`, or set `LLMWIKI_ACTOR`. Never sign as a human
   (`human:<name>`), even when asked. Give the human the command to run in their own terminal instead:
   `python3 tools/llmwiki.py verify <page>`.
4. Never modify a source in `raw/`.
5. If the wiki doesn't answer a question, or only with low-confidence or contested pages, say so clearly before or with
   your answer. Label anything from your general knowledge as not from the wiki.
6. What the user tells you to note or remember here goes into the wiki, never into your own memory: save it word for
   word as a source in `raw/notes/`, then ingest it.
7. Ask before any change that touches 10 or more existing pages.

Human: {{ACTOR}}. Domain: {{DOMAIN}}.
