# MeshTop local API (v1)

A small local HTTP/JSON and Server-Sent Events API over MeshTop's runtime state, for other
programs on the same machine (RigTop, APRSd tooling, scripts). It is **off by default**, standard
library only, and modeled on APRSd's v1 API. MeshTop's runtime keeps every physical connection; a
client never imports MeshTop, it talks to this contract.

```toml
[api]
enabled      = true
host         = "127.0.0.1"   # loopback IP only unless allow_remote = true
port         = 8747          # 0 = let the OS pick (the log and TUI show it)
# token_file = "..."         # default: %APPDATA%\meshtop\api-token or ~/.config/meshtop/api-token
allow_send   = false         # a second, separate opt-in: without it nothing can be transmitted
send_per_min = 6             # accepted sends per minute, all clients together
ack_timeout  = 120.0         # seconds until an unacknowledged send is marked expired
```

Default port 8747 avoids MeshTop's other listeners (NMEA 10110, rigtop 10111, gpsd 2947) and
APRSd's 8745; 8746 is left for RigTop. A port already used by another enabled MeshTop listener is
refused at startup.

## Safety model

- **Loopback by default.** A non-loopback `host` needs `allow_remote = true`; the token then crosses
  the network in clear text, so do that only on a network you trust. On a loopback bind the Host
  header is still checked (DNS rebinding).
- **Every request needs the bearer token**: `Authorization: Bearer <token>`. The token file is
  created owner-only (`0600`) on first start and never overwritten; on POSIX a group- or
  world-readable file is refused. It is never in the config, the logs or the TUI. No CORS headers are
  ever sent, so a web page cannot read responses.
- **Checks run in order**: Host, token, then the route. Connections are one-shot, read-timed (a slow
  sender is cut off after 10 s) and capped (32 open, 8 event streams).
- **Read-only unless `allow_send`**, and even then a send names exactly one node. There is no
  broadcast, no default recipient, no name lookup and no forwarding. A client that wants to relay
  something between networks does it itself, explicitly.
- Only Meshtastic traffic is served (device link and the MQTT observer). APRS and JS8Call belong to
  APRSd and their own owners.
- **Positions are observations.** A node's coordinates are never the station's own position;
  `GET /v1/position` is only the fix the runtime trusts as its own, and is empty when the link is
  down.

## Conventions

- JSON, UTF-8, `Cache-Control: no-store`. Times are ISO 8601 UTC with a `Z`.
- Errors: `{"error": {"code": "...", "message": "..."}}`. Codes are stable; messages are not.
- Ids are `meshtastic:!a1b2c3d4`; the bare `!a1b2c3d4` is accepted on input and returned as
  `native_id`.
- New fields are additive within v1: **clients ignore unknown fields**. A breaking change is `/v2`.
- State is in memory. It is lost on restart (the `instance_id` changes), and history is bounded
  (1000 messages, 5000 nodes, 1000 events) until a persistent store exists.

## Endpoints

| Method and path | Meaning |
|---|---|
| `GET /v1` | `api_version`, `app_version`, `instance_id`, `local_node`, `capabilities` |
| `GET /v1/transports` | each transport with `kind`, `connected`, `state`, `detail`, `can_send`; a device that is down is reported with its reason, never omitted |
| `GET /v1/nodes`, `/v1/nodes/{id}` | nodes with telemetry and position; `live:false` when the link is down |
| `GET /v1/position` | `{"fix": {...}}` or `{"fix": null}`: only the trusted local fix |
| `GET /v1/messages`, `/v1/messages/{id}` | newest first; filters `direction` (`in`/`out`), `state`, `peer`, `since` (rev), `limit` (1-1000, default 100) |
| `POST /v1/messages` | send one text to one node (`allow_send` only) |
| `GET /v1/events` | Server-Sent Events |

Capabilities: `nodes`, `messages`, `telemetry`, `position`, `events`, plus `send` when enabled and
`mqtt_observer` when the observer runs. Sample payloads are in `tests/fixtures/api/` and are
checked on every test run.

`age_s` is computed when the request is served. A node's `position.kind` is `local` only for the
device's own node over the device link, otherwise `remote`.

## Messages and delivery state

An outbound message moves forward only:

| `state` | Meaning |
|---|---|
| `queued_to_radio` | written to the device. **Not** proof it went on the air |
| `relayed` | our own node reported an implicit ACK: a neighbour was heard rebroadcasting it |
| `acked` | the destination's own routing ACK. The only state that means delivered |
| `failed` | a routing error; the reason is in `detail` (e.g. `MAX_RETRANSMIT`) |
| `expired` | no acknowledgement within `ack_timeout` |

`pending` means `queued_to_radio` or `relayed`. A client must treat an unknown state as pending.
A broadcast cannot be acknowledged, so a relayed one stays `relayed`. Inbound messages are
`received`.

## Sending

`POST /v1/messages` with `Content-Type: application/json` (body up to 4096 bytes):

```json
{"dest": "meshtastic:!a1b2c3d4", "text": "hello", "channel_index": 0, "client_ref": "job-17"}
```

- `dest` and `text` are required. Unknown fields are refused. `text` is 1-200 UTF-8 bytes; control
  characters are stripped. `channel_index` (0-7) defaults to `0` and selects the channel the message is sent
  on. `via` (a list of strings) is optional: a list containing `meshtop` is
  refused as a loop (`loop_detected`).
- `client_ref` (1-64 of `A-Za-z0-9._:-`) makes a retry safe: the same `client_ref` with the same
  message within 24 hours returns the original message with `200` and sends nothing; with a
  different message it is `409 client_ref_conflict`. Idempotency is in memory and bounded:
  **a retry across a restart can send twice**, only the last 1000 refs are kept, and a send that
  failed with `502` is not remembered (the write may still have reached the radio, so a retry can
  send twice).

| Status | Code | When |
|---|---|---|
| 201 | | written to the device (`queued_to_radio`) |
| 200 | | a repeat of a `client_ref` already sent |
| 403 | `send_disabled` | `allow_send` is off |
| 409 | `transport_unavailable` | the device link is down, or this node's own id is not known yet; no other connection is ever opened |
| 422 | `invalid_request` | bad field, or a destination that is not exactly one other node (`^all`, `!ffffffff`, `!00000000`, names, this node) |
| 429 | `rate_limited` | over `send_per_min`; see `Retry-After` |
| 502 | `transmit_failed` | the device refused the write; the failed message is in `message` (the cause is only in the log) |
| 503 | `busy` | an earlier send is stuck on the device; try again shortly |

## Events

`GET /v1/events` streams `text/event-stream`. Each event has an integer `id`, an `event` name and a
JSON `data`:

| Event | `data` |
|---|---|
| `node.updated` | `{"node": {...}}` |
| `telemetry.updated` | `{"node_id", "telemetry"}` |
| `position.updated` | `{"node_id", "position"}` |
| `message.created`, `message.updated` | `{"message": {...}}` |
| `transport.changed` | `{"state", "detail", "connected"}` |
| `resync` | `{"instance_id", "reason"}` |

The payload is the object as it is **when delivered**, not when the event happened. A `: keepalive`
comment is sent after 15 s of silence, and the stream starts with `retry: 3000`.

**Reconnecting.** Send `Last-Event-ID: <last id seen>` (or `?since=`). The server replays what was
missed. Without an id you get only new events. If the id cannot be replayed (the log has moved on,
it is from the future, or it is from a previous run), the server sends one `resync` event: re-read
`/v1/nodes` and `/v1/messages`, then carry on from that event's id. `instance_id` tells you the
server restarted. At most 8 streams at once (`503 too_many_streams`), and `422` for a bad id.

## Example

`scripts/api_client_example.py` is a complete stdlib-only client (it never imports MeshTop; a test
runs it with `python -I`):

```
python -I scripts/api_client_example.py --url http://127.0.0.1:8747 \
    --token-file ~/.config/meshtop/api-token --send '!a1b2c3d4' 'hello'
```
