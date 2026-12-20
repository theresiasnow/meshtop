"""Messaging adapter for the standalone APRSd service (local HTTP API, v1).

APRSd owns APRS messaging: routes, ACKs, retries and rate limits. This module is only a client:
:class:`AprsdSender` hands it one message and reports, truthfully, what APRSd said;
:class:`AprsdInbound` follows its message list and event stream, read-only. Contract:
https://github.com/theresiasnow/aprsd/blob/main/docs/api.md

Safety properties of the sender (the tests pin each one):

* nothing is sent at construction or startup, and only the bridge calls :meth:`send_forwarded`;
* the URL is a plain ``http://`` loopback IP URL (enforced by ``AprsdConfig``), requests never
  use a proxy from the environment, redirects are not followed, responses are size-capped and
  the whole request has a deadline;
* the route comes from the configuration, never a default or a fallback;
* the bearer token is read from a file for each request and never logged;
* only a ``2xx`` for a message APRSd has accepted counts, and the state it reports is passed on
  (:class:`RemoteRef`): ``sent`` and ``acked`` read as such, ``queued_to_tnc`` and any state this
  client does not know are only *accepted*, never sent or acked. A final failure state, an error
  status or no message at all raises, so the bridge records ``failed``.

On success APRSd's body is the bare message object; only errors wrap it as
``{"error": {...}, "message": {...}}``.

:class:`AprsdInbound` only ever issues ``GET``: it can not transmit. It keeps no message store
of its own (APRSd's list is the truth), de-duplicates by APRSd's message id, and a failure of
APRSd or of the network only changes its reported status: nothing here can raise into the app.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import socket
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from meshtop.bridge import DeliveryState, Origin, RemoteRef
from meshtop.config import AprsdConfig
from meshtop.sources._sse import SseEvent, StreamReader, ascii_int, iter_sse, open_event_stream
from meshtop.sources.meshtastic import TextMessage

_MAX_RESPONSE = 64 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{8,512}$")
_CODE_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_NETWORK_NAMES = {"mesh": "meshtastic", "js8call": "js8call", "aprs": "aprs"}
_MAX_DETAIL = 200
# A 200 repeats an earlier record; these final states mean it already left the radio.
_TRANSMITTED = {"rejected", "expired"}
# A 2xx send that reports one of these is not a success: the message is already finally failed.
# Any other state (``sent``, ``acked``, ``queued_to_tnc`` or one this client does not know) means
# APRSd took the message; the bridge maps it (``queued_to_tnc`` is accepted by the KISS TNC, not
# on the air, not delivered) and a later ``message.updated`` settles it.
_FAILED_STATES = frozenset({"failed", "rejected", "expired"})

_REJECTED = "APRSd rejected the token (check [aprsd] token_file)"
_MAX_SNAPSHOT = 256 * 1024  # a list of _SNAPSHOT_LIMIT messages
_SNAPSHOT_LIMIT = 100
_RESYNC_LIMIT = 1000  # APRSd's maximum: a resync may have to cover a long gap
_BYTES_PER_MESSAGE = 2560  # response cap per listed message (text is cut to 200 chars)
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_MAX_EVENT_ID = 10**17  # aprsd refuses a longer Last-Event-ID; never send it one
_MAX_SEEN = 2000  # message ids remembered for de-duplication
_SETTLED = frozenset({"acked", "rejected", "expired", "failed"})  # final states of an out message
_STREAM_IDLE = 45.0  # aprsd keeps a stream alive every 15 s: three missed means it is dead
_STREAM_STABLE = 30.0  # a stream that lived this long and then dropped is a real outage
_MAX_BACKOFF = 60.0  # seconds; the retry delay never grows past this
_RESYNC_MIN_GAP = 1.0  # a server asking for resyncs faster than this is misbehaving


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
    def _accepted(status: int, data: object, dest: str, text: str, route: str | None) -> RemoteRef:
        state = data.get("state") if isinstance(data, dict) else None
        if not isinstance(state, str):
            state = None  # untrusted: a list or an object must not reach a set lookup
        if status == 200 and state in _TRANSMITTED:
            raise AprsdError(
                f"APRSd already transmitted this message; its final state is {state!r}",
                status=status,
                permanent=True,
            )
        mid = data.get("id") if isinstance(data, dict) else None
        if not isinstance(mid, str) or not _ID_RE.match(mid) or state in _FAILED_STATES:
            raise AprsdError(
                f"APRSd answered {status} but the message state is {_clean(state, 20)!r}",
                status=status,
            )
        # Anything else APRSd took: report its own word for the state, never a stronger one.
        remote_state = _clean(state, 20) if state else "unknown"
        logger.info(
            f"APRSd accepted a {len(text)}-char message to {dest} via {route}: {remote_state}"
        )
        return RemoteRef(mid, remote_state)

    def _post(self, path: str, payload: dict) -> tuple[int, dict[str, str], object]:
        return _request(self._cfg, "POST", path, payload)


def read_token(token_file: str) -> str:
    """The bearer token, read afresh each time (so a rotated token needs no restart)."""
    path = Path(token_file).expanduser()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise AprsdError(f"cannot read the APRSd token file: {e.strerror or e}") from None
    if not _TOKEN_RE.match(token):
        raise AprsdError("the APRSd token file does not hold a valid token")
    return token


def _request(
    cfg: AprsdConfig,
    method: str,
    path: str,
    payload: dict | None = None,
    max_response: int = _MAX_RESPONSE,
) -> tuple[int, dict[str, str], object]:
    """One authenticated request with a total deadline. Returns (status, headers, JSON body)."""
    raw = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {read_token(cfg.token_file)}",
        "Accept": "application/json",
    }
    if raw is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw))
    conn = http.client.HTTPConnection(cfg.host, cfg.port, timeout=cfg.timeout)
    # ``timeout`` bounds each socket operation; this bounds the whole request, so a listener
    # that trickles bytes cannot hold the caller.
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

    deadline = threading.Timer(cfg.timeout, abort)
    deadline.daemon = True
    deadline.start()
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        blob = resp.read(max_response + 1)
        status = resp.status
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    except (OSError, http.client.HTTPException, ValueError, AttributeError) as e:
        where = f"{cfg.host}:{cfg.port}"
        if expired.is_set() or isinstance(e, TimeoutError):
            raise AprsdError(f"APRSd at {where} did not answer within {cfg.timeout}s") from None
        raise AprsdError(f"cannot reach APRSd at {where}: {_clean(e)}") from None
    finally:
        deadline.cancel()
        conn.close()
    if len(blob) > max_response:
        raise AprsdError("APRSd response is too large", status=status)
    try:
        data = json.loads(blob.decode("utf-8")) if blob else {}
    except UnicodeDecodeError, ValueError:
        data = {}
    return status, resp_headers, data


def client_ref(dest: str, text: str, origin: Origin, nonce: str = "") -> str:
    """A stable idempotency key (1-64 chars, ``[A-Za-z0-9._:-]``): a retry reuses it.

    Derived from the origin network and id, the source message id, the destination and a digest of
    the text, so one Meshtastic message forwarded to two destinations gets two keys, and an
    edited or colliding id can never answer a different text with an earlier record. A source
    with no message id falls back to this process's nonce, the bridge delivery id and the text:
    stable across that delivery's retries but never shared with a different message, so APRSd
    cannot answer an unrelated message with an earlier record and report it sent.
    """
    ident = origin.message_id or f"{nonce}\x1f{origin.delivery_id}\x1f{text}"
    body = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    basis = "\x1f".join((origin.network, origin.id, ident, dest, body))
    return "mt-" + hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:32]


# ──────────────────────────────────────────────────────────────────────────── inbound (read-only)


class _Unauthorized(AprsdError):
    """APRSd rejected the bearer token."""


class _Incompatible(Exception):
    """APRSd answered, but not with an API this client can use."""


@dataclass(frozen=True)
class AprsdRoute:
    route: str  # "aprs-is" | "rf"
    enabled: bool
    connected: bool
    tx_enabled: bool
    detail: str = ""


@dataclass(frozen=True)
class AprsdStatus:
    """What the views show. ``state`` is the only thing that says whether data is live:

    ``connecting`` (nothing heard yet), ``live`` (following the event stream), ``polling``
    (the stream is unavailable; the list is re-read periodically), or ``down`` /
    ``unauthorized`` / ``incompatible`` (the last data shown is stale).
    """

    state: str = "connecting"
    detail: str = ""
    callsign: str = ""
    routes: tuple[AprsdRoute, ...] = ()


@dataclass(frozen=True)
class AprsdMessage:
    id: str
    direction: str  # "in" | "out"
    peer: str
    text: str
    state: str
    route: str
    created: datetime | None  # None: APRSd gave none, or none that can be trusted


def _parse_message(obj: object) -> AprsdMessage | None:
    """Validate one message. Its text came from the public network: bound it and clean it."""
    if not isinstance(obj, dict):
        return None
    mid, direction = obj.get("id"), obj.get("direction")
    if not isinstance(mid, str) or not _ID_RE.match(mid) or direction not in ("in", "out"):
        return None
    created = None  # never invented: how old a message is decides whether it may be forwarded
    raw_created = obj.get("created")
    if isinstance(raw_created, str):
        try:
            parsed = datetime.fromisoformat(raw_created)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:  # a time with no zone is ambiguous
            created = parsed.astimezone(UTC)
    return AprsdMessage(
        id=mid,
        direction=direction,
        peer=_clean(obj.get("peer", ""), 9).upper(),
        text=_clean(obj.get("text", ""), 200),
        state=_clean(obj.get("state", ""), 20),
        route=_clean(obj.get("route", ""), 10),
        created=created,
    )


def _parse_route(obj: object) -> AprsdRoute | None:
    if not isinstance(obj, dict) or obj.get("route") not in ("aprs-is", "rf"):
        return None
    return AprsdRoute(
        route=obj["route"],
        enabled=obj.get("enabled") is True,
        connected=obj.get("connected") is True,
        tx_enabled=obj.get("tx_enabled") is True,
        detail=_clean(obj.get("detail", ""), 80),
    )


class AprsdInbound:
    """Follows APRSd's messages and events, read-only. Runs on its own daemon thread.

    ``on_message(text_message, live)`` gets each inbound message once. ``live`` is False only for
    a message found by the first listing after start (history); it is True for one that arrived as
    an event and for a message a *later* list (polling, or after a resync) shows for the first
    time: those are new to us, and the receiver judges their age. ``on_settle(id, state, detail)``
    reports
    the final state of an outbound message: ``state`` is ACKED for APRSd's ``acked`` and FAILED
    for ``rejected``/``expired``/``failed`` (``detail`` is APRSd's word). It returns True when it
    used the report; a report nobody used is offered again when the message is listed again.
    ``on_status(status)`` reports connection health. Callbacks run on this client's thread and
    a failing callback is logged, never propagated.

    Protocol: list once (``GET /v1/messages``), then follow ``GET /v1/events`` resuming from the
    last event id seen; a ``resync`` event means re-list. If the stream is unavailable the list
    is re-read every ``poll_interval`` instead (data stays fresh, the status says ``polling``).
    All failures back off to at most a minute; none is fatal.
    """

    def __init__(
        self,
        cfg: AprsdConfig,
        on_message: Callable[[TextMessage, bool], None],
        on_settle: Callable[[str, DeliveryState, str], bool] | None = None,
        on_status: Callable[[AprsdStatus], None] | None = None,
    ) -> None:
        if not cfg.inbound:
            raise ValueError("AprsdInbound needs [aprsd] inbound = true")
        self._cfg = cfg
        self._on_message = on_message
        self._on_settle = on_settle
        self._on_status = on_status
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stream: StreamReader | None = None
        self._stream_lock = threading.Lock()
        self.status = AprsdStatus()
        self._info_ok = False  # GET /v1 passed the compatibility check
        self._events = False  # APRSd advertises the event stream
        self._routes_cap = False
        self._callsign = ""
        self._routes: dict[str, AprsdRoute] = {}
        self._synced = False  # the list has been read; events continue from _last_id
        self._listed = False  # the first (history) listing has completed
        self._last_id = 0  # highest event id seen (or implied by a listed message's rev)
        self._failures = 0
        self._stream_failures = 0
        self._stream_retry_at = 0.0
        self._retry_hint = 0.0
        self._last_resync = float("-inf")
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._settled: OrderedDict[tuple[str, str], None] = OrderedDict()

    # ------------------------------------------------------------------ public

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="aprsd-inbound", daemon=True)
        self._thread.start()
        logger.info(f"APRSd inbound (read-only) following {self._cfg.url}")

    def stop(self, wait: float = 2.0) -> None:
        """Ask the worker to stop and wake an open stream at once; a list request in flight
        ends within ``[aprsd].timeout``. The thread is a daemon, so this never blocks exit."""
        self._stop.set()
        with self._stream_lock:
            reader = self._stream
        if reader is not None:
            reader.wake()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(wait)

    # ------------------------------------------------------------------ loop

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._cycle()
            except _Unauthorized as e:
                self._fail(str(e), "unauthorized")
            except _Incompatible as e:
                self._fail(str(e), "incompatible")
            except (OSError, ValueError, TypeError, RecursionError) as e:
                self._fail(_clean(e) or type(e).__name__)
            except Exception as e:  # a follower that dies silently is worse than a noisy one
                logger.exception("APRSd inbound crashed")
                self._fail(f"client error ({type(e).__name__})")
            self._stop.wait(self._delay())

    def _delay(self) -> float:
        """Seconds before the next cycle: the poll interval, doubled per failure, capped."""
        interval = self._cfg.poll_interval
        if self._failures == 0:
            return interval
        return min(interval * 2 ** min(self._failures, 10), max(_MAX_BACKOFF, interval))

    def _cycle(self) -> None:
        if not self._info_ok:
            self._load_info()
        if not self._synced:
            self._snapshot()
        if self._events and time.monotonic() >= self._stream_retry_at:
            self._follow_events()
            return
        self._synced = False  # polling: list again next cycle
        why = "event stream unavailable" if self._events else "APRSd offers no event stream"
        self._publish("polling", f"{why}; listing every {self._cfg.poll_interval:g}s")

    # ------------------------------------------------------------------ requests

    def _get(self, path: str, max_response: int = _MAX_RESPONSE) -> object:
        status, _headers, data = _request(self._cfg, "GET", path, max_response=max_response)
        if status in (401, 403):
            raise _Unauthorized(_REJECTED, status=status)
        if status != 200:
            what = f"APRSd answered HTTP {status} for GET {path.split('?')[0]}"
            raise AprsdError(what, status=status)
        return data

    def _load_info(self) -> None:
        body = self._get("/v1")
        if not isinstance(body, dict):
            raise TypeError("unexpected APRSd response")
        caps = body.get("capabilities")
        if body.get("api_version") != "1" or not isinstance(caps, list):
            raise _Incompatible(
                f"APRSd API v{_clean(body.get('api_version', '?'), 8)} is not supported (need v1)"
            )
        if "messages" not in caps:
            raise _Incompatible("APRSd has no 'messages' capability")
        self._events = "events" in caps
        self._routes_cap = "routes" in caps
        self._callsign = _clean(body.get("callsign", ""), 9).upper()
        self._info_ok = True

    def _snapshot(self, resume_from: int | None = None, limit: int = _SNAPSHOT_LIMIT) -> None:
        cap = max(_MAX_SNAPSHOT, limit * _BYTES_PER_MESSAGE)
        body = self._get(f"/v1/messages?limit={limit}", cap)
        msgs = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(msgs, list):
            raise TypeError("unexpected APRSd response")
        if len(msgs) >= limit:
            # The list is newest first and has no way to continue past the limit.
            logger.warning(
                f"APRSd listed {len(msgs)} messages, its limit: older ones may be missed"
            )
        top = 0
        for obj in reversed(msgs):  # the API lists newest first
            msg = _parse_message(obj)
            if msg is not None:
                self._handle(msg, live=self._listed)
            rev = obj.get("rev") if isinstance(obj, dict) else None
            if isinstance(rev, int) and not isinstance(rev, bool) and 0 < rev < _MAX_EVENT_ID:
                top = max(top, rev)
        self._last_id = resume_from if resume_from is not None else max(self._last_id, top)
        self._synced = True
        self._listed = True
        self._failures = 0
        if self._routes_cap:
            self._refresh_routes()

    def _refresh_routes(self) -> None:
        try:
            body = self._get("/v1/routes")
        except OSError, ValueError, TypeError:
            return  # route state is a nicety; the messages are what matter
        rows = body.get("routes") if isinstance(body, dict) else None
        if isinstance(rows, list):
            parsed = [r for r in map(_parse_route, rows) if r is not None]
            self._routes = {r.route: r for r in parsed}

    # ------------------------------------------------------------------ events

    def _open_stream(self) -> StreamReader:
        reader = open_event_stream(
            self._cfg.url,
            "/v1/events",
            {
                "Authorization": f"Bearer {read_token(self._cfg.token_file)}",
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                "Last-Event-ID": str(self._last_id),
            },
            self._stop,
            _STREAM_IDLE,
            on_open=self._register_stream,
            connect_timeout=self._cfg.timeout,
        )
        if reader.status in (401, 403):
            raise _Unauthorized(_REJECTED)
        if reader.status != 200:
            raise AprsdError(f"APRSd answered HTTP {reader.status} for GET /v1/events")
        if "text/event-stream" not in reader.headers.get("content-type", ""):
            raise OSError("APRSd /v1/events is not an event stream")
        return reader

    def _register_stream(self, reader: StreamReader) -> None:
        with self._stream_lock:
            self._stream = reader
        if self._stop.is_set():
            reader.wake()  # stop() raced the open

    def _close_stream(self) -> None:
        with self._stream_lock:
            reader, self._stream = self._stream, None
        if reader is not None:
            reader.close()

    def _follow_events(self) -> None:
        """Read events until the stream ends or fails. Never raises."""
        opened_at: float | None = None
        try:
            resp = self._open_stream()
            opened_at = time.monotonic()
            self._failures = 0
            self._publish("live", "")
            for item in iter_sse(resp):
                if self._stop.is_set():
                    return
                if isinstance(item, float):
                    self._retry_hint = item
                elif isinstance(item, SseEvent):
                    self._on_event(item)
            raise OSError("APRSd closed the event stream")
        except _Unauthorized as e:
            self._fail(str(e), "unauthorized")
        except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException) as e:
            self._stream_ended(opened_at, _clean(e) or type(e).__name__)
        except Exception as e:
            logger.exception("APRSd event stream crashed")
            self._stream_ended(opened_at, f"client error ({type(e).__name__})")
        finally:
            self._close_stream()

    def _stream_ended(self, opened_at: float | None, reason: str) -> None:
        if self._stop.is_set():
            return
        lived = time.monotonic() - opened_at if opened_at is not None else 0.0
        if lived >= _STREAM_STABLE:
            # A healthy stream dropped (APRSd stopped, network gone): live data has stopped, so
            # say so and back off. The next stream resumes from the last event id.
            self._stream_failures = 0
            self._fail(reason)
            return
        # The stream never proved stable (stream limit, a proxy that buffers, an endpoint that
        # is not really offered). The list still works: poll, and retry the stream later with
        # its own growing delay, re-reading GET /v1 in case the service changed.
        self._stream_failures += 1
        grown = min(self._cfg.poll_interval * 2 ** min(self._stream_failures, 10), _MAX_BACKOFF)
        delay = max(grown, min(self._retry_hint, _MAX_BACKOFF))
        self._stream_retry_at = time.monotonic() + delay
        self._info_ok = False
        logger.warning(f"APRSd event stream unavailable ({reason}); polling, retry in {delay:.0f}s")

    def _on_event(self, ev: SseEvent) -> None:
        n = ascii_int(ev.id)
        if n is not None and n >= _MAX_EVENT_ID:
            raise OSError("APRSd sent an implausible event id")
        if ev.event == "resync":
            # The server could not replay everything after our id (history too short, restart,
            # or our id is from the future): list again, then go on from the id it names.
            now = time.monotonic()
            if now - self._last_resync < _RESYNC_MIN_GAP:
                raise OSError("APRSd keeps asking for a resync")
            self._last_resync = now
            # Not ``since=<our id>``: a resync also means our id may be ahead of the server's.
            self._snapshot(resume_from=n, limit=_RESYNC_LIMIT)
            return
        if n is not None:
            self._last_id = max(self._last_id, n)
        if ev.event == "route.changed":
            route = self._decode(ev.data, _parse_route)
            if route is not None:
                self._routes[route.route] = route
                self._publish(self.status.state, self.status.detail)
            return
        if ev.event not in ("message.created", "message.updated"):
            return  # additive events this client does not know
        msg = self._decode(ev.data, _parse_message)
        if msg is not None:
            self._handle(msg, live=True)

    @staticmethod
    def _decode(data: str, parse):
        try:
            return parse(json.loads(data))
        except ValueError:
            logger.debug("APRSd: skipping an event with malformed data")
            return None

    # ------------------------------------------------------------------ messages

    def _handle(self, msg: AprsdMessage, live: bool) -> None:
        if msg.direction == "out":
            if msg.state in _SETTLED:
                self._settle(msg)
            return
        if msg.id in self._seen:  # a snapshot, a replay or an update of one already shown
            return
        self._seen[msg.id] = None
        while len(self._seen) > _MAX_SEEN:
            self._seen.popitem(last=False)
        text = TextMessage(
            from_id=msg.peer,
            to_id=self._callsign,
            text=msg.text,
            channel=msg.route,
            timestamp=msg.created or datetime.now(UTC),  # for display only
            timestamp_known=msg.created is not None,
            source_type="aprs",
            msg_id=msg.id,
        )
        try:
            self._on_message(text, live)
        except Exception as e:
            logger.warning(f"APRSd inbound callback failed: {type(e).__name__}: {e}")

    def _settle(self, msg: AprsdMessage) -> None:
        key = (msg.id, msg.state)
        if self._on_settle is None or key in self._settled:
            return
        state = DeliveryState.ACKED if msg.state == "acked" else DeliveryState.FAILED
        try:
            used = self._on_settle(msg.id, state, msg.state)
        except Exception as e:
            logger.warning(f"APRSd settle callback failed: {type(e).__name__}: {e}")
            return
        if used is True:  # only a report that was used is final: else a later list may settle it
            self._settled[key] = None
            while len(self._settled) > _MAX_SEEN:
                self._settled.popitem(last=False)

    # ------------------------------------------------------------------ status

    def _fail(self, reason: str, state: str = "down") -> None:
        if self._stop.is_set():
            return
        self._info_ok = False  # re-read GET /v1 next time: the service may have been replaced
        self._failures += 1
        self._publish(state, reason)

    def _publish(self, state: str, detail: str) -> None:
        if self._stop.is_set():
            return
        status = AprsdStatus(state, detail, self._callsign, tuple(self._routes.values()))
        if status == self.status:
            return
        if state != self.status.state:
            log = logger.info if state in ("live", "polling") else logger.warning
            log(f"APRSd inbound: {state}{(' - ' + detail) if detail else ''}")
        self.status = status
        if self._on_status is not None:
            try:
                self._on_status(status)
            except Exception as e:
                logger.warning(f"APRSd status callback failed: {type(e).__name__}: {e}")
