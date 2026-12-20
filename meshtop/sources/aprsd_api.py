"""Outbound messaging adapter for the standalone APRSd service (local HTTP API, v1).

APRSd owns APRS messaging: routes, ACKs, retries and rate limits. This module is only a client
that hands it one message and reports, truthfully, what APRSd said. Contract:
https://github.com/theresiasnow/aprsd/blob/main/docs/api.md

Safety properties (the tests pin each one):

* nothing is sent at construction or startup, and only the bridge calls :meth:`send_forwarded`;
* the URL is a loopback ``http://`` URL (enforced by ``AprsdConfig``), requests never use a
  proxy from the environment, redirects are not followed and responses are size-capped;
* the route comes from the configuration, never a default or a fallback;
* the bearer token is read from a file for each request and never logged;
* only ``201`` (written to the route) or ``200`` (an idempotent repeat of a message that was
  already written) count as sent; every other outcome raises, so the bridge records ``failed``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from loguru import logger

from meshtop.bridge import Origin
from meshtop.config import AprsdConfig

_MAX_RESPONSE = 64 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{8,512}$")
_NETWORK_NAMES = {"mesh": "meshtastic", "js8call": "js8call", "aprs": "aprs"}


class AprsdError(ConnectionError):
    """APRSd refused or failed a send. ``code`` is its error code, ``status`` the HTTP status."""

    def __init__(self, message: str, *, code: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class AprsdSender:
    """Bridge sender for the ``aprs`` transport, over APRSd's ``POST /v1/messages``."""

    def __init__(self, cfg: AprsdConfig) -> None:
        if not cfg.enabled:
            raise ValueError("AprsdSender needs [aprsd] enabled")
        self._cfg = cfg
        parts = urlsplit(cfg.url)
        self._host = parts.hostname or ""
        self._port = parts.port or 80
        self._base = parts.path.rstrip("/")

    # ------------------------------------------------------------------ public

    def send_message(self, dest: str, text: str) -> None:
        self.send_forwarded(dest, text, Origin(network="mesh", id="", message_id=""))

    def send_forwarded(self, dest: str, text: str, origin: Origin) -> None:
        body: dict = {
            "dest": dest,
            "text": text,
            "route": self._cfg.route,
            "client_ref": client_ref(dest, text, origin),
            "via": ["meshtop"],
        }
        if origin.id:
            ident = {"network": _NETWORK_NAMES.get(origin.network, origin.network), "id": origin.id}
            if origin.message_id:
                ident["message_id"] = origin.message_id
            body["origin"] = ident
        status, headers, data = self._post("/v1/messages", body)
        message = data.get("message") if isinstance(data, dict) else None
        if status in (200, 201):
            state = message.get("state") if isinstance(message, dict) else None
            if state not in ("sent", "acked"):
                raise AprsdError(
                    f"APRSd answered {status} but the message state is {state!r}", status=status
                )
            logger.info(f"APRSd accepted a {len(text)}-char message to {dest} via {body['route']}")
            return
        err = data.get("error") if isinstance(data, dict) else None
        code = str(err.get("code", "")) if isinstance(err, dict) else ""
        detail = str(err.get("message", "")) if isinstance(err, dict) else ""
        retry = headers.get("retry-after", "")
        suffix = f"; retry after {retry}s" if status == 429 and retry else ""
        raise AprsdError(
            f"APRSd refused the message ({status} {code or 'error'}): {detail}{suffix}".rstrip(),
            code=code,
            status=status,
        )

    # ----------------------------------------------------------------- private

    def _token(self) -> str:
        path = Path(self._cfg.token_file).expanduser()
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise AprsdError(f"cannot read the APRSd token file: {e.strerror or e}") from None
        if not _TOKEN_RE.match(token):
            raise AprsdError("the APRSd token file does not hold a valid token")
        return token

    def _post(self, path: str, payload: dict) -> tuple[int, dict[str, str], object]:
        raw = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Content-Length": str(len(raw)),
        }
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._cfg.timeout)
        try:
            conn.request("POST", self._base + path, body=raw, headers=headers)
            resp = conn.getresponse()
            blob = resp.read(_MAX_RESPONSE + 1)
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        except (OSError, http.client.HTTPException) as e:
            raise AprsdError(f"cannot reach APRSd at {self._host}:{self._port}: {e}") from None
        finally:
            conn.close()
        if len(blob) > _MAX_RESPONSE:
            raise AprsdError("APRSd response is too large", status=status)
        try:
            data = json.loads(blob.decode("utf-8")) if blob else {}
        except UnicodeDecodeError, ValueError:
            data = {}
        return status, resp_headers, data


def client_ref(dest: str, text: str, origin: Origin) -> str:
    """A stable idempotency key (1-64 chars): a retry of the same forward reuses it.

    Derived from the origin network and id, the source message id and the destination, so one
    Meshtastic message forwarded to two destinations gets two keys. When the source protocol has
    no message id the text is part of the key, so two different texts never collide.
    """
    basis = "\x1f".join(
        (origin.network, origin.id, origin.message_id, dest, "" if origin.message_id else text)
    )
    return "mt-" + hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:32]
