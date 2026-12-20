"""Outbound messaging adapter for the standalone APRSd service (local HTTP API, v1).

APRSd owns APRS messaging: routes, ACKs, retries and rate limits. This module is only a client
that hands it one message and reports, truthfully, what APRSd said. Contract:
https://github.com/theresiasnow/aprsd/blob/main/docs/api.md

Safety properties (the tests pin each one):

* nothing is sent at construction or startup, and only the bridge calls :meth:`send_forwarded`;
* the URL is a plain ``http://`` loopback IP URL (enforced by ``AprsdConfig``), requests never
  use a proxy from the environment, redirects are not followed, responses are size-capped and
  the whole request has a deadline;
* the route comes from the configuration, never a default or a fallback;
* the bearer token is read from a file for each request and never logged;
* only ``201`` (written to the route) or an idempotent ``200`` for a ``sent``/``acked`` message
  counts as sent; every other outcome raises, so the bridge records ``failed``.

On success APRSd's body is the bare message object; only errors wrap it as
``{"error": {...}, "message": {...}}``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import socket
import threading
import uuid
from pathlib import Path

from loguru import logger

from meshtop.bridge import Origin
from meshtop.config import AprsdConfig

_MAX_RESPONSE = 64 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{8,512}$")
_CODE_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_NETWORK_NAMES = {"mesh": "meshtastic", "js8call": "js8call", "aprs": "aprs"}
_MAX_DETAIL = 200
# A 200 repeats an earlier record; these final states mean it already left the radio.
_TRANSMITTED = {"rejected", "expired"}


class AprsdError(ConnectionError):
    """APRSd refused or failed a send.

    ``code`` is its error code, ``status`` the HTTP status. ``permanent`` means a retry cannot
    succeed (the request is invalid, or it was already transmitted).
    """

    def __init__(
        self, message: str, *, code: str = "", status: int = 0, permanent: bool = False
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.permanent = permanent


def _clean(value: object, limit: int = _MAX_DETAIL) -> str:
    """Printable ASCII only and bounded: APRSd's text ends up in logs and the UI."""
    text = "".join(c if " " <= c <= "~" else "?" for c in str(value))
    return text[:limit]


class AprsdSender:
    """Bridge sender for the ``aprs`` transport, over APRSd's ``POST /v1/messages``."""

    def __init__(self, cfg: AprsdConfig) -> None:
        if not cfg.enabled:
            raise ValueError("AprsdSender needs [aprsd] enabled")
        self._cfg = cfg
        self._nonce = uuid.uuid4().hex[:12]  # keeps an id-less message's key unique per process

    # ------------------------------------------------------------------ public

    def send_message(self, dest: str, text: str) -> str:
        """A direct send with no source message: every call is a new message."""
        return self._send(dest, text, origin=None, ref="mt-" + uuid.uuid4().hex)

    def send_forwarded(self, dest: str, text: str, origin: Origin) -> str:
        """Forward ``text``; returns APRSd's message id. Raises :class:`AprsdError` otherwise."""
        return self._send(
            dest, text, origin=origin, ref=client_ref(dest, text, origin, self._nonce)
        )

    # ----------------------------------------------------------------- private

    def _send(self, dest: str, text: str, origin: Origin | None, ref: str) -> str:
        body: dict = {
            "dest": dest,
            "text": text,
            "route": self._cfg.route,
            "client_ref": ref,
            "via": ["meshtop"],
        }
        if origin is not None and origin.id:
            ident = {"network": _NETWORK_NAMES.get(origin.network, origin.network), "id": origin.id}
            if origin.message_id:
                ident["message_id"] = origin.message_id
            body["origin"] = ident
        status, headers, data = self._post("/v1/messages", body)
        if status in (200, 201):
            return self._accepted(status, data, dest, text, body["route"])
        err = data.get("error") if isinstance(data, dict) else None
        code = str(err.get("code", "")) if isinstance(err, dict) else ""
        code = code if _CODE_RE.match(code) else ""
        detail = _clean(err.get("message", "")) if isinstance(err, dict) else ""
        retry = headers.get("retry-after", "")
        suffix = f"; retry after {retry}s" if status == 429 and retry.isdigit() else ""
        raise AprsdError(
            f"APRSd refused the message ({status} {code or 'error'}): {detail}{suffix}".rstrip(),
            code=code,
            status=status,
            permanent=status == 422 or code == "loop_detected",
        )

    @staticmethod
    def _accepted(status: int, data: object, dest: str, text: str, route: str | None) -> str:
        state = data.get("state") if isinstance(data, dict) else None
        if state in ("sent", "acked"):
            logger.info(f"APRSd accepted a {len(text)}-char message to {dest} via {route}")
            return _clean(data.get("id", ""), 64)
        if status == 200 and state in _TRANSMITTED:
            raise AprsdError(
                f"APRSd already transmitted this message; its final state is {state!r}",
                status=status,
                permanent=True,
            )
        raise AprsdError(
            f"APRSd answered {status} but the message state is {_clean(state, 20)!r}",
            status=status,
        )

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
        conn = http.client.HTTPConnection(self._cfg.host, self._cfg.port, timeout=self._cfg.timeout)
        # ``timeout`` bounds each socket operation; this bounds the whole request, so a listener
        # that trickles bytes cannot hold the caller (the bridge runs on a radio callback thread).
        expired = threading.Event()

        def abort() -> None:
            expired.set()
            sock = conn.sock
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)  # wakes a blocked recv; close() may not
                except OSError:
                    pass
            conn.close()

        deadline = threading.Timer(self._cfg.timeout, abort)
        deadline.daemon = True
        deadline.start()
        try:
            conn.request("POST", path, body=raw, headers=headers)
            resp = conn.getresponse()
            blob = resp.read(_MAX_RESPONSE + 1)
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        except (OSError, http.client.HTTPException, ValueError, AttributeError) as e:
            where = f"{self._cfg.host}:{self._cfg.port}"
            if expired.is_set() or isinstance(e, TimeoutError):
                raise AprsdError(
                    f"APRSd at {where} did not answer within {self._cfg.timeout}s"
                ) from None
            raise AprsdError(f"cannot reach APRSd at {where}: {_clean(e)}") from None
        finally:
            deadline.cancel()
            conn.close()
        if len(blob) > _MAX_RESPONSE:
            raise AprsdError("APRSd response is too large", status=status)
        try:
            data = json.loads(blob.decode("utf-8")) if blob else {}
        except UnicodeDecodeError, ValueError:
            data = {}
        return status, resp_headers, data


def client_ref(dest: str, text: str, origin: Origin, nonce: str = "") -> str:
    """A stable idempotency key (1-64 chars, ``[A-Za-z0-9._:-]``): a retry reuses it.

    Derived from the origin network and id, the source message id and the destination, so one
    Meshtastic message forwarded to two destinations gets two keys. A source with no message id
    falls back to this process's nonce, the bridge delivery id and the text: stable across that
    delivery's retries but never shared with a different message, so APRSd cannot answer an
    unrelated message with an earlier record and report it sent.
    """
    ident = origin.message_id or f"{nonce}\x1f{origin.delivery_id}\x1f{text}"
    basis = "\x1f".join((origin.network, origin.id, ident, dest))
    return "mt-" + hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:32]
