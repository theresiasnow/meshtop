# Labels — meshtop

Overlay for the shared `github-issues` skill. Label names are compared exactly.

## Query values

```
priority-labels: P0 P1 P2 P3        # exactly one per issue, highest first
parked-labels: deferred             # an issue carrying one needs no priority label
needs-triage-label: needs-triage    # left by a person or bot when unsure of the priority
```

**These labels do not exist in the repo yet** (the repo only has GitHub's default labels).
Create them once before the first triage or filing pass, and never create one ad hoc to make
a command succeed:

```bash
gh label create P0 --color b60205 --description "Wrong transmission, leaked location/message, or data loss"
gh label create P1 --color d93f0b --description "Core behaviour broken or exposed, workaround exists"
gh label create P2 --color fbca04 --description "Degraded or missing behaviour, bounded impact"
gh label create P3 --color 0e8a16 --description "Nice to have, exploratory or future architecture"
gh label create deferred --color c5def5 --description "Parked with a named trigger"
gh label create needs-triage --color ededed --description "Priority not yet decided"
gh label create "in progress" --color 5319e7 --description "Claimed by an agent (scripts/claim_issue.sh)"
```

## Priority

By the consequence if the issue is left alone, not by effort:

- **P0**: meshtop transmits something it should not, publishes or relays a position or
  message it should not (RF, APRS-IS, a GPS output, the mesh), or loses data. Fix before
  anything else.
- **P1**: core behaviour is wrong, unsafe or exposed (lifecycle, network exposure, a feature
  that silently does not work) but nothing is sent that should not be, or a workaround exists.
- **P2**: degraded, incomplete or missing behaviour with bounded impact.
- **P3**: nice to have, exploratory or future architecture. The stale rule applies to this
  label (see `triage.md`).

## Type labels

Exactly one per issue: `bug` (something is wrong), `enhancement` (new or changed behaviour),
`documentation`, or `question`. The issue templates in `.github/ISSUE_TEMPLATE/` apply `bug` or
`enhancement` automatically, so a templated issue starts with a type and no priority.

## Area labels

None exist and none are required; do not invent them. Name the component in the title or body
(`sources`, `sinks`, `bridge`, `runtime`, `tui`, `config`), matching the package layout in
`CLAUDE.md`.

## Other labels

- `duplicate`, `invalid`, `wontfix`: applied when closing, never to an open issue.
- `good first issue`, `help wanted`: maintainer discretion; they do not affect priority or
  triage.
- `dependencies`, `python`, `github_actions`: applied by Dependabot to PRs, not to issues.
- `in progress`: owned by `scripts/claim_issue.sh`; never set or removed by hand.
