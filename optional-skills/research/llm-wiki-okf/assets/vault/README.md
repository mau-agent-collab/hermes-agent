# About this vault

A wiki about: {{DOMAIN}}. You choose the sources and ask the questions. An agent with the `llm-wiki-okf` skill writes the
pages and keeps them consistent. This file is for you; agents read `AGENTS.md`.

| Where | What |
|---|---|
| `wiki/` | The pages. Start at `wiki/index.md`. `wiki/log.md` lists what changed. |
| `raw/` | Your sources, exactly as saved. Don't edit them; corrections go in wiki pages. |
| `SCHEMA.md` | The rules for pages. Change them if they don't fit your subject. |
| `llmwiki.toml` | Settings: your name, the tags, limits. |
| `archive/` | Pages that were replaced. |
| `tools/llmwiki.py` | The script behind the wiki. It works without an agent and without internet. |

The folder opens as a vault in Obsidian. `.gitattributes` keeps Git from changing your sources.

## Update the script

The vault has its own copy of the script. After you update the skill, run this in the vault's main folder:

```bash
python3 tools/llmwiki.py --version                                     # this vault's script
python3 ~/.agents/skills/llm-wiki-okf/tools/llmwiki.py --version       # the installed skill's script
# Only if they differ:
python3 ~/.agents/skills/llm-wiki-okf/tools/llmwiki.py init . --update-tools
```

It replaces only the script, never your notes or settings. If the skill is installed somewhere else, change the path.

## Your signature

`{{ACTOR}}` is your name in this wiki. Agents may not sign with it. To confirm that you checked a page, run this yourself, in
your own terminal:

```bash
python3 tools/llmwiki.py verify wiki/concepts/<page>.md
```

This catches mistakes, but it is not proof. A program can imitate a terminal, hide that it is an agent, or write your name
in the files itself.
