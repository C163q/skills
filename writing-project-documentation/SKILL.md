---
name: writing-project-documentation
description: Use when writing, updating, reviewing, or consolidating project documentation, or when code changes affect documented behavior, interfaces, configuration, or workflows. Also use to fix stale docs or strip development history out of current guides.
---

# Writing Project Documentation

**Project-specific documentation rules always take precedence.** Read applicable `AGENTS.md` files, documentation policies, and nearby docs first, and follow the project's language, structure, naming, lifecycle, and reporting conventions.

Write for a reader who has the repository, not the conversation. Keep what helps them act, understand a constraint, or make a decision, and avoid maintaining the same fact by hand in multiple places.

## Decide what belongs in documentation

Start from the reader's task. Separate how-to steps, reference facts, and explanations of why, and fit the structure to that goal instead of forcing a fixed template. State prerequisites that affect the task, and explain project-specific concepts without assuming insider context.

Respect the document's role:

- **Current guides** describe how the system works today.
- **Specifications** state requirements. An active spec still governs its task even if it was written earlier.
- **Task records** capture conclusions and check results for a specific task or snapshot.

Before adding prose, find its existing home and decide whether a doc is the right place:

| Information | Preferred home |
| --- | --- |
| Fields, enums, defaults, resource values | Types, schemas, config, or data files; generate reference docs when useful |
| Local implementation details | Clear code, brief comments for non-obvious reasons, and focused tests |
| Cross-module contracts, lifecycle rules, invariants | A focused explanation or reference linked to the owning code and checks |
| Setup, operation, troubleshooting, extension steps | A task-oriented guide with prerequisites and expected results |
| Goals, accepted requirements, constraints, trade-offs | Design docs or specs; decision records when the history matters |

Code shows what is built, not whether it meets requirements. Keep user-facing guides usable without forcing readers into the source code. In developer guides, point responsibilities and workflows to real entry points, key types, and tests so readers can find and modify the implementation.

Keep one full definition of a rule. Elsewhere, give only the brief context that reader needs and a direct link. Short linked summaries help; copy-pasted definitions drift.

## Write the current meaning

Update existing explanations around how things work now instead of appending a note about the edit.

- State behavior and requirements directly, with conditions, limits, and practical consequences.
- For procedures, cover prerequisites, steps, expected results, and failure or recovery paths.
- Separate current behavior, unbuilt requirements, proposals, and open questions. Mark unknowns explicitly instead of guessing.
- Use clear headings and enough standalone context that a section makes sense when found via search.
- Keep reasons and trade-offs that still inform decisions. Cut chat attribution, dropped ideas, edit play-by-play, and completion announcements from current docs.

For example, replace:

> This round we removed timeout retries after user feedback. The focused test passed.

With the actual behavior and what the caller needs to do:

> The client does not automatically retry a timed-out submission. A timeout can happen after the server has already accepted the request. Check status with the operation ID before resubmitting; if no ID came back, confirm whether the server accepted it first.

Keep check results and progress notes in the task record or delivery summary; create a new record only when the project requires one or follow-up work needs it.

## Use clear language

Use plain, precise words and the project's established names consistently. Explain unfamiliar terms where readers need them, and tie concepts to real code identifiers. Use abbreviations only when they help readers, and spell them out on first use. Coin a new term only when existing names do not fit, and define it immediately.

Define concepts by what they mean, when they apply, and how to use them. Describe required actions directly.

Add "do not confuse X with Y" or "not X, but Y" disclaimers only when readers have actually run into that confusion (a question showing the mix-up, an observed mistake, or a past incident). Do not invent misunderstandings just to argue against them.

State real limits, unsupported cases, and failure conditions plainly; negative phrasing is fine when it states a restriction directly. Compare real alternatives when the reader has to choose.

## Sync docs from behavior changes

When code changes, trace what changed in behavior, contracts, config, compatibility, or workflows; a changed file list alone misses affected docs.

1. Find the main explanation and all affected mentions. Search for related concepts, old and new identifiers, removed options, and old behavior. Follow links into overview pages, examples, tables, and caveats.
2. Update current docs in the same change. Fix or remove stale summaries alongside the main definition, keep unique constraints when moving or merging text, and repair incoming links.
3. When code conflicts with an accepted requirement, keep the requirement and report the conflict under project rules. Never rewrite intended behavior to match a bug. If you cannot tell which side is right, say what remains unconfirmed.
4. Re-read the full sections you touched so the explanation stays coherent and no contradictory old guidance remains elsewhere.

Skip doc edits for internal refactors when existing docs and code references remain accurate. Leave historical task records tied to their original state, and pull still-relevant conclusions into current guides when needed.

## Fix recurring drift

When the same passage keeps going stale, fix how it is maintained rather than only patching the wording:

- Merge duplicate definitions into one place and keep short linked summaries where needed.
- Generate reference facts (fields, flags, defaults) from source code or schemas instead of copying them by hand, and edit them through that source.
- Move local implementation notes next to the owning code.
- Delete prose that no longer helps any reader, after preserving any useful facts or links.
- For important contracts that keep getting missed, link the doc to the owning code or tests; suggest targeted automation only when it pays for itself.

Keep structural cleanup within the current task's scope.

## Check your claims

Match your checks to what changed: links and file paths, runnable examples, config validation, comparing regenerated reference output, or tests covering documented behavior.

Before finishing, check:

- Can a reader act without the chat history?
- Are unfamiliar terms defined, and are any "don't confuse this with..." disclaimers backed by real confusion?
- Are current behavior, unbuilt requirements, and open questions clearly separated?
- Are affected definitions, summaries, examples, and links updated together?
- Are progress notes and check results kept out of current guides?
- Have you checked the changed claims against actual code or runs, and noted anything left unconfirmed?

A passing link check or a recent edit date does not prove accuracy. In your reply, state plainly what changed, what you checked, and anything left unconfirmed or conflicting with the code.
