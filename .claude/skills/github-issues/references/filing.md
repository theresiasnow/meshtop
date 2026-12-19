# Filing — meshtop

## When to file

- **File** a bug or gap you find while doing other work, and any review finding a PR defers
  (the `deferred: <issue>` disposition in `pr-review-and-fix`). Link the PR that surfaced it.
- **Do not file** what the current PR fixes, a one-line typo, or anything already covered:
  search first, open and closed, with two or three distinct terms.
- One concern per issue. A feature with several slices is one issue per slice plus, if useful,
  an umbrella that lists them.

## Extra places to search

`CHANGELOG.md` (was it fixed already?) and `docs/superpowers/specs/` (is it designed there?).

## Body

Use the templates in `.github/ISSUE_TEMPLATE/` (`bug_report`, `feature_request`). In addition:

- **State why the priority is what it is**, in one clause, and write "priority guessed" when
  you chose it without the user.
- **Bug / field report facts:** meshtop version
  (`uv run python -c "import meshtop; print(meshtop.__version__)"`), source type (serial / ble / tcp / lora), device model and firmware,
  OS, and the relevant config keys.
- **Never paste** an APRS-IS passcode, a channel PSK, real positions or message text. Redact
  `meshtop.toml` and `meshtop.log` excerpts first.
- Affected files or symbols help; a reproduction that needs no radio (a fake adapter) is best.

## Title and priority

The label is authoritative. Issues #19-#25 were filed with a `[Pn]` title prefix and a
`**Priority:** Pn` body line; new issues do not need either. If a prefix is present and
disagrees with the label, the label wins and triage corrects the title.

## Linking PRs

`Closes #N` only when the PR completes the issue. `Refs #N` (or `Part of #N`) for partial work
and for umbrella issues; the issue then stays open.
