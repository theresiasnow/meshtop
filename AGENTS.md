# meshtop — agent instructions

MeshTop: mesh communications over Meshtastic (more mesh transports are planned), nodes, telemetry and local sinks. It runs on its own; the rest of the suite is optional.

- Component docs: [ARCHITECTURE.md](ARCHITECTURE.md), [ROADMAP.md](ROADMAP.md). Tooling and workflow: [CLAUDE.md](CLAUDE.md).
- Shared across products (owned by radio-ops, never copied here): [architecture](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md) · [contracts](https://github.com/theresiasnow/radio-ops/blob/main/integration/CONTRACTS.md) · [suite roadmap](https://github.com/theresiasnow/radio-ops/blob/main/ROADMAP.md). Integration epic: [#43](https://github.com/theresiasnow/rigtop/issues/43).

## Boundaries

- Owns mesh connections and mesh message state; APRS belongs to APRSd. Cross-network forwarding is an explicit, opt-in adapter that uses the APRSd API, never an embedded APRS clone.
- No `rigtop` or `aprsd` imports. Stays independently developable, installable and runnable without radio-ops.
