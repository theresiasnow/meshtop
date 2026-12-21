"""Example client for the MeshTop local API. Standard library only: it never imports meshtop.

    python -I scripts/api_client_example.py --url http://127.0.0.1:8747 \
        --token-file ~/.config/meshtop/api-token --send '!a1b2c3d4' 'hello'

Reads the snapshots, opens the event stream, sends one message to one explicit node when asked,
and prints what it sees as JSON lines. The destination is always named; there is no default.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path


def call(base: str, token: str, method: str, path: str, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.load(resp)


def open_events(base: str, token: str, last_id: str | None = None):
    """Connect to the event stream now. Pass the last event id to resume after a disconnect."""
    req = urllib.request.Request(base + "/v1/events")
    req.add_header("Authorization", f"Bearer {token}")
    if last_id:
        req.add_header("Last-Event-ID", last_id)
    return urllib.request.urlopen(req, timeout=30)


def parse_events(resp):
    """Yield (id, event, data) from an open stream."""
    ev_id = kind = None
    for raw in resp:
        line = raw.decode().rstrip("\n")
        if line.startswith("id: "):
            ev_id = line[4:]
        elif line.startswith("event: "):
            kind = line[7:]
        elif line.startswith("data: ") and kind:
            yield ev_id, kind, json.loads(line[6:])
            kind = None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--send", nargs=2, metavar=("DEST", "TEXT"))
    args = ap.parse_args()
    token = Path(args.token_file).expanduser().read_text(encoding="ascii").strip()

    _, info = call(args.url, token, "GET", "/v1")
    print(json.dumps({"info": info}))
    _, nodes = call(args.url, token, "GET", "/v1/nodes")
    print(json.dumps({"nodes": len(nodes["nodes"]), "live": nodes["live"]}))

    stream = open_events(args.url, token)  # connected before sending, so no event is missed
    if args.send:
        status, msg = call(
            args.url, token, "POST", "/v1/messages", {"dest": args.send[0], "text": args.send[1]}
        )
        print(json.dumps({"sent": status, "id": msg["id"], "state": msg["state"]}))
        for ev_id, kind, data in parse_events(stream):
            if kind == "message.created" and data["message"]["id"] == msg["id"]:
                print(json.dumps({"event": kind, "id": ev_id}))
                break
    print(json.dumps({"imported_meshtop": "meshtop" in sys.modules}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
