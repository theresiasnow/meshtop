# MeshTop roadmap

Shared direction: [architecture](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md) · [contracts](https://github.com/theresiasnow/radio-ops/blob/main/integration/CONTRACTS.md) · [suite roadmap](https://github.com/theresiasnow/radio-ops/blob/main/ROADMAP.md) · [Integration epic](https://github.com/theresiasnow/rigtop/issues/43).

**Purpose:** offline-first mesh node management, direct communications, telemetry and local history. MeshTop owns mesh connections and protocol-specific state; APRSd owns APRS.

## Now — reliable standalone mesh
- Keep the shared UI/headless runtime reliable and make connection ownership explicit ([#38](https://github.com/theresiasnow/meshtop/issues/38), [#36](https://github.com/theresiasnow/meshtop/issues/36), [#35](https://github.com/theresiasnow/meshtop/issues/35), [#34](https://github.com/theresiasnow/meshtop/issues/34)).
- [#22](https://github.com/theresiasnow/meshtop/issues/22): remove duplicate APRS ownership, keep trusted local fix sharing optional. Mesh messaging works without GPS.
- [#40](https://github.com/theresiasnow/meshtop/issues/40): local API/SSE for node state, telemetry, conversations and explicit sends. Align with [APRSd #15](https://github.com/theresiasnow/aprsd/issues/15).

## Next — useful field operation
- [#24](https://github.com/theresiasnow/meshtop/issues/24): persistent node and conversation history, offline map, last-heard and fix freshness, battery and link observations.
- Participate in the optional unified communications view ([APRSd #16](https://github.com/theresiasnow/aprsd/issues/16)).
- Test portable direct messaging and loss of internet without depending on the public MQTT broker ([RigTop #47](https://github.com/theresiasnow/rigtop/issues/47)).

## Later — transport and gateway interoperability
- [#25](https://github.com/theresiasnow/meshtop/issues/25): optional MeshCore and Reticulum adapters after validating supported interfaces.
- [#41](https://github.com/theresiasnow/meshtop/issues/41): opt-in direct APRS ↔ mesh gateway, validated recipient mapping, no implicit broadcast, dedupe and separate delivery state per leg; use APRSd API instead of another APRS implementation.
- Explore contact identities, gateway health, replay, environmental telemetry, observed network coverage and store-and-forward after proving field demand.

Default to offline local operation, broker opt-in, and avoid exposing private mesh traffic onto public RF. Preserve actual protocol-specific identity, security and delivery semantics. Not every mesh node has GPS.
