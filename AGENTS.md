# AGENTS.md

This repository maintains standalone agent skills, one directory per skill.

## Conventions

- Write skill instructions and references in English.
- When a skill includes `agents/openai.yaml`, keep its invocation policy aligned with the `SKILL.md` frontmatter.
- For skills with bundled scripts, resolve paths relative to the skill directory, invoke scripts through their interpreter in examples, and keep documented commands, options, and outputs in sync with the script.

## Checks

When changing Python scripts or tests, run from the repository root:

```sh
python3 -m unittest discover -s tests -v
ruff check tests ./*/scripts
```

Keep unit tests offline (no installed CLIs, credentials, or network access).
