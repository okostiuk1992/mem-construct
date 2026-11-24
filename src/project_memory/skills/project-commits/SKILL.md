---
name: project-commits
description: Write a Git commit message in a short, stable format that commitlint accepts. Use when you write or review a commit message.
---

# Project commits

Follow the commit rules of the repository first: a commitlint configuration, `AGENTS.md`, `CLAUDE.md`, or `CONTRIBUTING.md`. If it has none, use this format. `@commitlint/config-conventional` accepts it.

```text
<type>(<scope>): <summary>

<body>
```

- Type: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `build`, `ci`, `chore`, `style`, or `revert`.
- Scope: the top-level folder or module that the commit changes, in lowercase. Omit it when the commit changes many areas.
- Summary: an imperative phrase that starts in lowercase and has no period. Name the behavior, rule, or value, for example `fix(billing): round invoice totals to cents`. Keep the header within 72 characters.
- Body: optional. Put one blank line after the header and wrap lines at 100 characters. Say why the change is necessary. Then state the rule, limit, or value that it adds. Do not repeat what the diff shows.
- Breaking change: put `!` before the colon and add a `BREAKING CHANGE:` footer.

Write the summary and the body in ASD-STE100 style: short sentences, active voice, one statement in each sentence. Use the fewest words that stay clear. Do not hedge, and do not abbreviate words. Keep identifiers, paths, commands, and values exact.

If the repository has commitlint, check the message before you commit:

```bash
printf '%s\n' "$MESSAGE" | npx --no-install commitlint
```
