# Triage — meshtop

## Query values

```
stale-label: P3        # the label the stale rule applies to
stale-days: 90         # strictly greater than, by createdAt, in whole days
```

## Stale rule

A `P3` issue older than 90 days (by `createdAt`) becomes `deferred` with a named trigger (for
example "when a second transport is needed" or "when #21 lands"), or is closed if nothing would
ever trigger it. Replace `P3` with `deferred`; do not keep both.

## Exemptions

There is no `epic` label, and no bot marks blocked issues, so read them:

- **Umbrella issues** span several PRs (for example "Build offline-first mesh node and
  messaging experience"). They are not stale for being old and are done only when every slice
  is closed.
- **Hardware-blocked issues** need a real device, TNC or radio that CI cannot exercise. Look
  for a comment saying so; they are not stale for being old.

## Bots and fallback labels

No bot labels issues on open. The issue templates apply only `bug` or `enhancement`, so every
new templated issue appears in discovery query 1 (no priority yet); that is expected, not a
fallback. Dependabot labels PRs only.

## Notes

- Ordinary maintenance ships in `fix`/`feat` PRs; `CHANGELOG.md` and `bump:` commits are
  automatic, so "shipped but open" candidates come from `Closes #N` / `Refs #N` in merged PRs
  (queries 5a and 5b).
- A priority label on an issue carrying `in progress` is left to its holder unless plainly
  wrong.
