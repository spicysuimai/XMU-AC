"""Receive authenticated number-rollcall notifications; never submit attendance.

The provider returns an owned requests.Session clone, student ID, and a stable
session generation (str/int). Codes exist only in the private, account-scoped
30-minute cache and get_code(); status and exceptions contain no event values.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import threading
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

BASE = "https://lnt.xmu.edu.cn"
HOST = "lnt.xmu.edu.cn"
SOCKET_URL = "wss://lnt.xmu.edu.cn/socket.io/?EIO=4&transport=websocket"
NAMESPACE = "/schoolTimeTable"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
TTL = 1800
MAX_CANDIDATES = 10
MAX_TOMBSTONES = 100
MAX_PACKET = 262144
MAX_DEADLINE = 253402214400.0
OUTBOUND = frozenset({"3", "40/schoolTimeTable,", "41/schoolTimeTable,"})


def identifier(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if re.fullmatch(r"[1-9][0-9]{0,19}", text) else None


def scope_key(student_id, generation):
    sid = identifier(student_id)
    if sid is None or isinstance(generation, bool) or not isinstance(generation, (str, int)):
        raise ValueError("InvalidSessionScope")
    material = json.dumps([sid, type(generation).__name__, generation], separators=(",", ":"))
    return sid, hashlib.sha256(material.encode("utf-8")).hexdigest()


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DuplicateJSONKey")
        result[key] = value
    return result


def strict_json(value):
    def invalid_constant(_):
        raise ValueError("InvalidJSONConstant")
    return json.loads(value, object_pairs_hook=strict_object, parse_constant=invalid_constant)


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def retry_after(value, now):
    deadline = now + 300
    if not isinstance(value, str):
        return deadline
    try:
        text = value.strip()
        if re.fullmatch(r"[0-9]+", text):
            seconds = MAX_DEADLINE if len(text) > 12 else int(text)
            parsed = min(MAX_DEADLINE, now + seconds)
        else:
            parsed_date = parsedate_to_datetime(text)
            if parsed_date.tzinfo is None:
                parsed_date = parsed_date.replace(tzinfo=timezone.utc)
            parsed = parsed_date.timestamp()
        return min(MAX_DEADLINE, max(deadline, parsed))
    except (ValueError, TypeError, OverflowError):
        return deadline


def send_protocol(connection, packet):
    if packet not in OUTBOUND:
        raise ValueError("OutboundPacketNotAllowed")
    connection.send(packet)


class Reconnect(Exception):
    pass


class ClosedConnection(Exception):
    pass


class AuthRequired(Exception):
    pass


class ResponseDenied(Exception):
    def __init__(self, status, headers=None):
        super().__init__("ResponseDenied")
        self.status_code = status
        self.resp_headers = headers or {}


def ipv4_tls_connect(cancelled):
    """Select IPv4 for this connection only; retain normal CA and hostname checks."""
    addresses = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
    error = None
    started = time.monotonic()
    for family, kind, protocol, _, address in addresses[:4]:
        if cancelled():
            raise Reconnect()
        if time.monotonic() - started >= 15:
            break
        raw = socket.socket(family, kind, protocol)
        try:
            raw.settimeout(5)
            raw.connect(address)
            if cancelled():
                raise Reconnect()
            raw.settimeout(5)
            secured = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
            if cancelled():
                secured.close()
                raise Reconnect()
            return secured
        except Exception as exc:
            raw.close()
            error = exc
            if isinstance(exc, Reconnect):
                raise
    raise error if error is not None else ConnectionError("IPv4ConnectionUnavailable")


class NumberPush:
    def __init__(self, root, session_provider, stop_event, wake_event):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._path = self.root / "number_push_candidates.json"
        self._invalid_path = self.root / "number_push_candidates.invalid"
        self._provider = session_provider
        self._stop = stop_event
        self._wake = wake_event
        self._lock = threading.RLock()
        self._reconnect = threading.Event()
        self._closed = threading.Event()
        self._thread = None
        self._connection = None
        self._epoch = 0
        self._scope = None
        self._courses = set()
        self._candidates = {}
        self._discarded = {}
        self._clock = time.time
        self._monotonic = time.monotonic
        self._authenticated = False
        self._engine_opened = False
        self._idle_seconds = 70
        self._backoff = 30
        self._retry_until = 0
        self._retry_mode = None
        self._stats = {"enabled": True, "authenticated": False, "connected": False,
                       "namespace_connected": False, "auth_refresh_required": False,
                       "stage": "idle", "attempts": 0, "connections": 0,
                       "namespace_connections": 0, "candidates_received": 0,
                       "pongs_sent": 0, "last_error_type": None, "profile_http_status": None}
        try:
            self._path.with_name(self._path.name + ".tmp").unlink(missing_ok=True)
        except OSError as exc:
            self._stats["cache_error_type"] = type(exc).__name__
        self._stored = self._read_cache()
        if isinstance(self._stored, dict):
            deadline = self._stored.get("retry_until")
            mode = self._stored.get("retry_mode")
            if finite_number(deadline) and 0 <= deadline <= MAX_DEADLINE and mode in {"rate_limited", "forbidden"}:
                self._retry_until, self._retry_mode = deadline, mode

    def _read_cache(self):
        try:
            if self._invalid_path.exists():
                # This independent marker survives a locked old cache. Restore
                # only rate-limit metadata, never its discarded candidate values.
                data = strict_json(self._invalid_path.read_text(encoding="utf-8"))
                return {"version": 1, "retry_until": data.get("retry_until"),
                        "retry_mode": data.get("retry_mode")} if isinstance(data, dict) else None
            if self._path.stat().st_size <= 131072:
                data = strict_json(self._path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version") == 1:
                    return data
        except (OSError, ValueError, RecursionError):
            pass
        return None

    def _save_locked(self):
        value = {"version": 1, "scope": self._scope, "retry_until": self._retry_until,
                 "retry_mode": self._retry_mode,
                 "candidates": [{k: v for k, v in row.items() if k != "monotonic_expiry"}
                                for row in self._candidates.values()],
                 "discarded": [{"course_id": cid, "rollcall_id": rid, "expires": row["expires"]}
                               for (cid, rid), row in self._discarded.items()]}
        temporary = self._path.with_name(self._path.name + ".tmp")
        try:
            # Invalidate the previous version before replacement. If Windows
            # denies both replace and unlink of the old cache, it stays rejected
            # after restart because this separate marker remains in place.
            with self._invalid_path.open("w", encoding="utf-8") as marker:
                json.dump({"retry_until": self._retry_until, "retry_mode": self._retry_mode}, marker)
                marker.flush()
                os.fsync(marker.fileno())
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(value, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(6):
                try:
                    os.replace(temporary, self._path)
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.05 * 2 ** attempt)
                else:
                    self._invalid_path.unlink()
                    self._stats.pop("cache_error_type", None)
                    return
        except OSError as exc:
            self._stats["cache_error_type"] = type(exc).__name__
            # A stale cache is less useful than losing it. Never retain a failed
            # discard intentionally; a corrupt/absent cache is rejected on load.
            try:
                self._path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _prune_locked(self):
        now, monotonic = self._clock(), self._monotonic()
        before = (len(self._candidates), len(self._discarded))
        self._candidates = {key: row for key, row in self._candidates.items()
                            if key[0] in self._courses and row["observed"] <= now < row["expires"]
                            and monotonic < row["monotonic_expiry"]}
        self._discarded = {key: row for key, row in self._discarded.items()
                           if key[0] in self._courses and monotonic < row["monotonic_expiry"]}
        return before != (len(self._candidates), len(self._discarded))

    def _restore_locked(self, data):
        now = self._clock()
        if not isinstance(data, dict) or data.get("scope") != self._scope:
            return
        records = data.get("candidates", [])
        for row in records[:MAX_CANDIDATES] if isinstance(records, list) else []:
            if not isinstance(row, dict):
                continue
            key = identifier(row.get("course_id")), identifier(row.get("rollcall_id"))
            observed, expires, code = row.get("observed"), row.get("expires"), row.get("number_code")
            if key[0] not in self._courses or key[1] is None or key in self._candidates:
                continue
            if not isinstance(code, str) or re.fullmatch(r"[0-9]{4}", code) is None:
                continue
            if not finite_number(observed) or not finite_number(expires) or not observed <= now < expires or not 0 < expires - observed <= TTL:
                continue
            self._candidates[key] = {"course_id": key[0], "rollcall_id": key[1], "number_code": code,
                                     "observed": observed, "expires": expires,
                                     "monotonic_expiry": self._monotonic() + (expires - now)}
        discarded = data.get("discarded", [])
        for row in discarded[:MAX_TOMBSTONES] if isinstance(discarded, list) else []:
            if not isinstance(row, dict):
                continue
            key = identifier(row.get("course_id")), identifier(row.get("rollcall_id"))
            expires = row.get("expires")
            if key[0] in self._courses and key[1] is not None and finite_number(expires) and now < expires <= now + TTL:
                self._discarded[key] = {"expires": expires, "monotonic_expiry": self._monotonic() + (expires - now)}
                self._candidates.pop(key, None)

    def _adopt_scope_locked(self, scope):
        if self._scope != scope:
            first = self._scope is None
            self._scope = scope
            self._authenticated = False
            self._candidates.clear()
            self._discarded.clear()
            if first:
                self._restore_locked(self._stored)
            self._stored = None
            self._save_locked()

    def set_courses(self, course_ids):
        courses = {identifier(value) for value in course_ids}
        if None in courses:
            raise ValueError("InvalidCourseScope")
        with self._lock:
            self._courses = courses
            if self._prune_locked():
                self._save_locked()

    def refresh_session(self):
        with self._lock:
            self._epoch += 1
            refresh_epoch = self._epoch
            self._authenticated = False
            self._stats.update(authenticated=False, auth_refresh_required=False, stage="refreshing_session")
        self._reconnect.set()
        self._abort_connection()
        session = None
        try:
            session, sid, generation = self._provider()
            _, scope = scope_key(sid, generation)
            with self._lock:
                if self._epoch != refresh_epoch or self._closed.is_set():
                    return
                self._adopt_scope_locked(scope)
                if self._retry_mode not in {"rate_limited", "forbidden"}:
                    self._retry_until = 0
                    self._backoff = 30
        except Exception as exc:
            with self._lock:
                if self._epoch != refresh_epoch or self._closed.is_set():
                    return
                self._stats.update(auth_refresh_required=True, last_error_type=type(exc).__name__)
            self._wake.set()
        finally:
            if session is not None:
                session.close()

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._closed.is_set():
                raise RuntimeError("ListenerAlreadyClosed")
            self._thread = threading.Thread(target=self._run, name="xmu-number-push", daemon=True)
            self._thread.start()

    def _abort_connection(self):
        with self._lock:
            connection = self._connection
        if connection is not None:
            try:
                connection.abort()
            except Exception:
                pass

    def close(self):
        self._closed.set()
        self._reconnect.set()
        with self._lock:
            self._epoch += 1
            self._authenticated = False
            self._stats.update(authenticated=False, stage="stopping")
        self._abort_connection()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        with self._lock:
            self._stats["stage"] = "stopped" if thread is None or not thread.is_alive() else "stopping"

    def status(self):
        with self._lock:
            if self._prune_locked():
                self._save_locked()
            result = dict(self._stats)
            result.update(authenticated=self._authenticated,
                          running=self._thread is not None and self._thread.is_alive(),
                          candidate_count=len(self._candidates),
                          retry_seconds=math.ceil(max(0, self._retry_until - self._clock())))
            return result

    def get_code(self, cid, rid):
        key = identifier(cid), identifier(rid)
        with self._lock:
            if self._prune_locked():
                self._save_locked()
            if not self._authenticated or self._closed.is_set() or self._stop.is_set() or key[0] not in self._courses:
                return None
            item = self._candidates.get(key)
            return item["number_code"] if item is not None else None

    def discard(self, cid, rid):
        key = identifier(cid), identifier(rid)
        with self._lock:
            if key[0] not in self._courses or key[1] is None:
                return
            current = self._discarded.get(key)
            if key not in self._candidates and current is not None and current["monotonic_expiry"] > self._monotonic():
                return
            self._candidates.pop(key, None)
            if current is None or current["monotonic_expiry"] <= self._monotonic():
                self._discarded[key] = {"expires": self._clock() + TTL, "monotonic_expiry": self._monotonic() + TTL}
            self._discarded = dict(sorted(self._discarded.items(), key=lambda item: item[1]["monotonic_expiry"], reverse=True)[:MAX_TOMBSTONES])
            self._save_locked()

    def is_discarded(self, cid, rid):
        key = identifier(cid), identifier(rid)
        with self._lock:
            if self._prune_locked():
                self._save_locked()
            return key[0] in self._courses and key in self._discarded

    def discard_rollcall(self, rid):
        """Forget only existing candidates; historical polling creates no entries."""
        rid = identifier(rid)
        with self._lock:
            matches = [key for key in self._candidates if key[1] == rid]
            if not matches:
                return
            for key in matches:
                self._candidates.pop(key, None)
                current = self._discarded.get(key)
                if current is None or current["monotonic_expiry"] <= self._monotonic():
                    self._discarded[key] = {"expires": self._clock() + TTL, "monotonic_expiry": self._monotonic() + TTL}
            self._discarded = dict(sorted(self._discarded.items(), key=lambda item: item[1]["monotonic_expiry"], reverse=True)[:MAX_TOMBSTONES])
            self._save_locked()

    def _cancelled(self, epoch):
        with self._lock:
            return self._closed.is_set() or self._stop.is_set() or self._epoch != epoch

    def _apply_event(self, name, body, epoch):
        if name not in {"number_rollcall_start", "instructor_stop_rollcall"} or not isinstance(body, dict):
            return
        key = identifier(body.get("course_id")), identifier(body.get("rollcall_id"))
        with self._lock:
            if self._cancelled(epoch) or not self._authenticated or key[0] not in self._courses or key[1] is None:
                return
            self._prune_locked()
            if name == "instructor_stop_rollcall":
                self.discard(*key)
                self._wake.set()
                return
            code = body.get("number_code")
            if key in self._discarded or not isinstance(code, str) or re.fullmatch(r"[0-9]{4}", code) is None:
                return
            previous = self._candidates.get(key)
            observed = previous["observed"] if previous else self._clock()
            expires = previous["expires"] if previous else observed + TTL
            self._candidates[key] = {"course_id": key[0], "rollcall_id": key[1], "number_code": code,
                                     "observed": observed, "expires": expires,
                                     "monotonic_expiry": previous["monotonic_expiry"] if previous else self._monotonic() + TTL}
            self._candidates = dict(sorted(self._candidates.items(), key=lambda item: item[1]["observed"], reverse=True)[:MAX_CANDIDATES])
            self._stats["candidates_received"] += 1
            self._save_locked()
        self._wake.set()

    def handle_packet(self, packet, epoch=None):
        """Protocol parser; tests may call it after establishing a verified scope."""
        if epoch is None:
            with self._lock:
                epoch = self._epoch
        if self._cancelled(epoch):
            raise Reconnect()
        if not isinstance(packet, str) or len(packet.encode("utf-8")) > MAX_PACKET:
            raise ValueError("InvalidPacket")
        if packet.startswith("0"):
            data = strict_json(packet[1:])
            if not isinstance(data, dict):
                raise ValueError("InvalidHandshake")
            interval, timeout = data.get("pingInterval", 25000), data.get("pingTimeout", 20000)
            if not finite_number(interval) or not finite_number(timeout) or interval <= 0 or timeout <= 0:
                raise ValueError("InvalidHeartbeat")
            with self._lock:
                if self._engine_opened:
                    return
                self._idle_seconds = max(30, min(120, (interval + timeout) / 1000 + 10))
                send_protocol(self._connection, "40/schoolTimeTable,")
                self._engine_opened = True
        elif packet == "2":
            with self._lock:
                send_protocol(self._connection, "3")
                self._stats["pongs_sent"] += 1
        elif packet == "40" + NAMESPACE or packet.startswith("40" + NAMESPACE + ","):
            with self._lock:
                if not self._stats["namespace_connected"]:
                    self._stats["namespace_connections"] += 1
                self._stats.update(namespace_connected=True, stage="observing", last_error_type=None)
        elif packet == "44" + NAMESPACE or packet.startswith("44" + NAMESPACE + ","):
            raise AuthRequired()
        elif packet == "1" or packet == "41" + NAMESPACE or packet.startswith("41" + NAMESPACE + ","):
            raise ClosedConnection()
        elif packet.startswith("42" + NAMESPACE + ","):
            event = strict_json(packet[len("42" + NAMESPACE + ","):])
            if not isinstance(event, list) or not event or not isinstance(event[0], str):
                raise ValueError("InvalidEvent")
            if event[0] not in {"number_rollcall_start", "instructor_stop_rollcall"}:
                return
            if len(event) != 2:
                raise ValueError("InvalidEvent")
            self._apply_event(event[0], event[1], epoch)

    def _deny(self, status, headers=None):
        if status == 401 or 300 <= status < 400:
            raise AuthRequired()
        raise ResponseDenied(status, headers)

    def _failure(self, exc, connection=None, epoch=None, stable=False):
        code = getattr(exc, "status_code", None)
        headers = getattr(exc, "resp_headers", {}) or {}
        handshake = getattr(connection, "handshake_response", None)
        if code is None and handshake is not None:
            code = getattr(handshake, "status", None)
            headers = getattr(handshake, "headers", {}) or {}
        with self._lock:
            if epoch is not None and self._cancelled(epoch):
                return
            if stable:
                self._backoff = 30
            self._authenticated = False
            self._stats.update(authenticated=False, last_error_type=type(exc).__name__)
            if isinstance(exc, AuthRequired) or code == 401 or isinstance(code, int) and 300 <= code < 400:
                self._stats.update(auth_refresh_required=True, stage="waiting_session_refresh")
                self._wake.set()
            elif code == 403:
                self._retry_until = max(self._retry_until, self._clock() + 300)
                self._retry_mode = "forbidden"
                self._stats["stage"] = "forbidden"
            elif code == 429:
                value = headers.get("Retry-After", headers.get("retry-after"))
                self._retry_until = max(self._retry_until, retry_after(value, self._clock()))
                self._retry_mode = "rate_limited"
                self._stats["stage"] = "rate_limited"
            else:
                self._retry_until = max(self._retry_until, self._clock() + self._backoff)
                self._backoff = min(300, self._backoff * 2)
                self._retry_mode = "network_backoff"
                self._stats["stage"] = "network_backoff"
            self._save_locked()

    def _attempt(self, epoch):
        import requests
        import websocket
        session = connection = secured = None
        connected_at = None
        try:
            with self._lock:
                if self._cancelled(epoch):
                    raise Reconnect()
                self._stats.update(stage="validating_profile", attempts=self._stats["attempts"] + 1, profile_http_status=None)
                self._authenticated = False
            session, sid, generation = self._provider()
            sid, scope = scope_key(sid, generation)
            with self._lock:
                if self._cancelled(epoch):
                    raise Reconnect()
                self._adopt_scope_locked(scope)
            session.trust_env = False
            session.verify = True
            session.proxies = {}
            session.headers.update({"User-Agent": UA, "Accept": "application/json"})
            if self._cancelled(epoch):
                raise Reconnect()
            with session.get(BASE + "/api/profile", allow_redirects=False, timeout=(5, 10)) as response:
                with self._lock:
                    self._stats["profile_http_status"] = response.status_code
                if response.status_code != 200:
                    self._deny(response.status_code, response.headers)
                try:
                    if "json" not in response.headers.get("Content-Type", "").lower() or len(response.content) > MAX_PACKET:
                        raise ValueError("InvalidProfile")
                    profile = strict_json(response.content)
                    if not isinstance(profile, dict) or identifier(profile.get("id")) != sid:
                        raise ValueError("ProfileIdentityMismatch")
                except (ValueError, TypeError, RecursionError):
                    raise AuthRequired() from None
            with self._lock:
                if self._cancelled(epoch):
                    raise Reconnect()
                self._authenticated = True
                self._stats.update(authenticated=True, auth_refresh_required=False, last_error_type=None, stage="connecting_socket")
            prepared = session.prepare_request(requests.Request("GET", BASE + "/socket.io/"))
            cookies = prepared.headers.get("Cookie", "")
            if not cookies or "\r" in cookies or "\n" in cookies:
                raise AuthRequired()
            secured = ipv4_tls_connect(lambda: self._cancelled(epoch))
            connection = websocket.WebSocket()
            with self._lock:
                self._connection = connection
            if self._cancelled(epoch):
                raise Reconnect()
            connection.settimeout(10)
            connection.connect(SOCKET_URL, socket=secured, origin=BASE, cookie=cookies, header=["User-Agent: " + UA], timeout=10, redirect_limit=0)
            secured = None
            if connection.getstatus() != 101:
                self._deny(connection.getstatus(), connection.getheaders())
            connection.settimeout(1)
            connected_at = last_packet = self._monotonic()
            with self._lock:
                self._engine_opened = False
                self._stats.update(connected=True, stage="joining_namespace", connections=self._stats["connections"] + 1)
            while not self._cancelled(epoch):
                try:
                    packet = connection.recv()
                except websocket.WebSocketTimeoutException:
                    if self._monotonic() - last_packet > self._idle_seconds:
                        raise TimeoutError("HeartbeatTimeout") from None
                    continue
                if packet == "":
                    raise ClosedConnection()
                last_packet = self._monotonic()
                self.handle_packet(packet, epoch)
        except Reconnect:
            pass
        except Exception as exc:
            if not self._cancelled(epoch):
                stable = connected_at is not None and self._monotonic() - connected_at >= 300
                self._failure(exc, connection, epoch=epoch, stable=stable)
        finally:
            if connection is not None:
                try:
                    with self._lock:
                        joined = self._stats["namespace_connected"]
                    if joined:
                        send_protocol(connection, "41/schoolTimeTable,")
                    connection.close(timeout=1)
                except Exception:
                    pass
            if secured is not None:
                secured.close()
            if session is not None:
                session.close()
            with self._lock:
                self._connection = None
                self._stats.update(connected=False, namespace_connected=False)

    def _run(self):
        try:
            while not self._closed.is_set() and not self._stop.is_set():
                with self._lock:
                    if self._prune_locked():
                        self._save_locked()
                    ready = bool(self._courses) and not self._stats["auth_refresh_required"] and self._clock() >= self._retry_until
                    epoch = self._epoch
                    self._reconnect.clear()
                if ready:
                    self._attempt(epoch)
                self._reconnect.wait(0.5)
        except Exception as exc:
            with self._lock:
                self._stats.update(last_error_type=type(exc).__name__, stage="failed")
        finally:
            with self._lock:
                self._authenticated = False
                self._stats.update(authenticated=False, connected=False, namespace_connected=False, stage="stopped")
