---
name: writing-docs
description: "Use when writing, editing, restructuring, reviewing, or trimming documentation in any project: READMEs, user guides, tutorials, how-to pages, API and CLI reference, configuration and troubleshooting docs, or documentation-like prose such as comments, error messages, and UI copy (写文档、改 README、精简文档、审查文档). Preserves complete facts, prerequisites, defaults, limits, exceptions, and failure behavior while removing narration and repetition, and verifies commands, paths, links, and examples against the source of truth."
metadata:
  short-description: Write accurate, actionable documentation
---

# Writing Documentation

Write documentation a reader can trust and act on. Match the document's audience, genre, and project conventions; keep every fact and obligation; remove narration, repetition, and decoration. This skill is guidance, not a rigid script.

## Workflow

1. **Confirm scope and document type.** Identify the target files or topic and whether the user wants edits or a review/report. Determine the audience and genre: README, tutorial, how-to, reference, explanation, troubleshooting, or documentation-like text such as comments, prompts, error messages, or UI copy. Stay within the requested scope; do not rewrite unrelated files.
2. **Read before writing.** Read the existing document, nearby docs, and the source of truth (code, configuration schema, CLI help, tests, examples, API definitions). Verify behavior instead of guessing. If a fact cannot be verified, state it as unverified or leave it out; never invent commands, flags, defaults, limits, output, or guarantees.
3. **Choose the right location and structure.** Prefer updating an existing page over creating a duplicate. Give each fact one home and link to it rather than repeating it.
   - **README:** purpose, audience, prerequisites, install, quickstart, core usage, configuration, and next steps.
   - **Tutorial:** a complete learning path with executable steps and expected results.
   - **How-to:** one concrete goal, prerequisites, steps, verification, and troubleshooting.
   - **Reference:** complete, scannable coverage with exact names, types, defaults, limits, and errors.
   - **Explanation:** concepts, design, tradeoffs, and constraints.
4. **Match local conventions.** Use the user's language and the document's existing language, terminology, heading levels, link style, code-fence languages, and file layout. If the project keeps alternate-language documentation, update the affected versions with the same facts. Preserve existing terminology unless it is wrong.
5. **Preserve complete information.** Keep every relevant actor and action, prerequisite, default, valid range, unit, ordering, condition, exception, fallback, failure behavior, side effect, ownership rule, security warning, version or platform constraint, and unsupported case. Do not drop a qualifier or warning to save words. Prefer complete and clear over short.
6. **Remove noise.** Delete reasoning transcripts, change narration ("we changed", "previously", "as discussed"), review history, planning residue, repeated statements, empty claims, and decorative adjectives. State current behavior in the present tense; use concrete verbs and active voice; keep identifiers, commands, and protocol names exact. Prefer direct terms over metaphors, and define necessary jargon or link to a definition.
7. **Make commands and examples reproducible.** Include required working directory, shell, operating system, or version assumptions when they matter. Use unambiguous placeholders such as `<project-path>`, tag code fences with their language, never invent output, and show expected results or verification when useful. Never include real credentials or private data.
8. **Verify links and references.** Check relative links, anchors, headings, file paths, and image paths. Preserve heading text that other pages link to unless you update every reference.
9. **Treat model-facing and UI prose as behavior.** For prompts, tool descriptions, error messages, and UI copy, preserve conditions, limits, failure states, and recovery instructions. Keep every localized version consistent, and do not translate code identifiers, protocol fields, or user data.
10. **Review the result.** Re-read the document against the source of truth, then check structure, audience fit, consistency, and examples. In a Git checkout, run `git diff --check`; run the project's documentation build, linter, or docs tests when available. Report files changed, checks actually run, and any remaining assumptions or unverified facts.

## Guidelines

- Lead with what the reader needs to accomplish. Put the most common path first and put lengthy background later or behind a link.
- Use headings that name the task or topic and keep parallel sections consistent. Keep paragraphs focused, and use lists or tables only where they make scanning or comparison easier.
- Distinguish required steps from optional ones, and mark defaults and platform-specific behavior explicitly.
- Do not add implementation details, design analyses, investigation records, task plans, or change summaries to user documentation unless the user asks for them.
- Do not expose internal-only names, secrets, credentials, runtime logs, or production data in docs, examples, or tests.
- Keep comments and documentation complementary: comments explain non-obvious code contracts, while documentation explains usage and behavior. Link instead of duplicating long passages.
- Avoid unsupported absolutes such as "always" or "never" unless the behavior actually guarantees them.
- If a decision about audience, scope, or product behavior would change what you write, ask one focused question instead of inventing an answer. Otherwise apply clear edits directly.

## References

Read [the distilled examples](references/examples.md) when calibrating structure, fact preservation, or trimming decisions.
