# MeshTop architecture

Shared suite documents live in [radio-ops](https://github.com/theresiasnow/radio-ops/blob/main/README.md): [architecture](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md) · [contracts](https://github.com/theresiasnow/radio-ops/blob/main/integration/CONTRACTS.md) · [suite roadmap](https://github.com/theresiasnow/radio-ops/blob/main/ROADMAP.md). This file covers MeshTop only. [Roadmap](ROADMAP.md).

MeshTop Runtime owns device connection lifecycle and mesh transport adapters, nodes, telemetry and native message delivery state. Views and planned local API consume runtime events, never manage device connections themselves. Namespace identities by transport. Preserve remote node positions and observation timestamps; optional explicit trusted local fix sharing must never leak remote coordinates into own-position providers.

The APRS gateway adapter uses APRSd HTTP/SSE, not a second APRS implementation or a direct KISS session. Both RF→mesh and mesh→RF are optional configured direct routes with explicit address mapping, authorized forwarding scope, per-leg delivery, loop/dedup controls and no private-to-public forwarding. Default disabled. Neither gateway nor domain depends on Dire Wolf or Graywolf. Additional MeshCore and Reticulum adapters retain native capabilities and security behavior.

Implementation: [#22](https://github.com/theresiasnow/meshtop/issues/22), [#24](https://github.com/theresiasnow/meshtop/issues/24), [#25](https://github.com/theresiasnow/meshtop/issues/25), [#40](https://github.com/theresiasnow/meshtop/issues/40), [#41](https://github.com/theresiasnow/meshtop/issues/41).
