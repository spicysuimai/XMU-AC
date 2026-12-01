"""Synthetic, offline listener tests; no account or live attendance requests."""
import json
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from email.utils import formatdate

import requests
import number_push as n


class NumberPushTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.now = 1800000000.0
        self.mono = 100.0
        self.sid, self.generation = 81, 1
        self.stop, self.wake = threading.Event(), threading.Event()
        self.sessions = []
        self.push = self.make_push()

    def tearDown(self):
        self.push.close()
        self.temp.cleanup()

    def provider(self):
        session = requests.Session()
        session.cookies.set("synthetic_session", "COOKIE_TEST_ONLY", domain=n.HOST)
        self.sessions.append(session)
        return session, self.sid, self.generation

    def make_push(self):
        push = n.NumberPush(self.root, self.provider, self.stop, self.wake)
        push._clock = lambda: self.now
        push._monotonic = lambda: self.mono
        push.set_courses([7, 8])
        return push

    def authenticate(self, push=None):
        push = push or self.push
        with push._lock:
            push._adopt_scope_locked(n.scope_key(self.sid, self.generation)[1])
            push._authenticated = True

    def packet(self, name="number_rollcall_start", body=None):
        body = {"course_id": 7, "rollcall_id": 42, "number_code": "0123"} if body is None else body
        return "42/schoolTimeTable," + json.dumps([name, body])

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds

    def test_candidate_exact_scope_and_wake(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        self.assertEqual(self.push.get_code("7", "42"), "0123")
        self.assertIsNone(self.push.get_code(8, 42))
        self.assertIsNone(self.push.get_code(7, 43))
        self.assertTrue(self.wake.is_set())

    def test_unverified_scope_never_exposes_code(self):
        self.push.handle_packet(self.packet())
        self.assertIsNone(self.push.get_code(7, 42))
        self.assertFalse(self.wake.is_set())

    def test_schema_rejects_non_ascii_non_string_and_bad_ids(self):
        self.authenticate()
        bad = [1234, None, True, "123", "12345", " 1234", "１２３４", "١٢٣٤", "1234\n", {"code": "0123"}]
        for value in bad:
            self.push.handle_packet(self.packet(body={"course_id": 7, "rollcall_id": 42, "number_code": value}))
            self.assertIsNone(self.push.get_code(7, 42))
        for field in ("course_id", "rollcall_id"):
            for value in (True, 7.0, "-7", "07", None, [], {}, "x"):
                body = {"course_id": 7, "rollcall_id": 42, "number_code": "0123", field: value}
                self.push.handle_packet(self.packet(body=body))
                self.assertIsNone(self.push.get_code(7, 42))

    def test_nested_or_unknown_course_and_aliases_rejected(self):
        self.authenticate()
        for body in ({"data": {"course_id": 7, "rollcall_id": 42, "number_code": "0123"}},
                     {"course_id": 9, "rollcall_id": 42, "number_code": "0123"},
                     {"course_id": 7, "id": 42, "number_code": "0123"},
                     {"course_id": 7, "rollcall_id": 42, "numberCode": "0123"}):
            self.push.handle_packet(self.packet(body=body))
        self.assertEqual(self.push.status()["candidate_count"], 0)

    def test_duplicate_keys_rejected_anywhere(self):
        self.authenticate()
        for body in ('{"course_id":7,"course_id":8,"rollcall_id":42,"number_code":"0123"}',
                     '{"course_id":7,"rollcall_id":42,"number_code":"0123","number_code":"4567"}',
                     '{"course_id":7,"rollcall_id":42,"number_code":"0123","extra":{"x":1,"x":2}}'):
            with self.assertRaises(ValueError):
                self.push.handle_packet('42/schoolTimeTable,["number_rollcall_start",' + body + ']')
        self.assertIsNone(self.push.get_code(7, 42))

    def test_student_answer_and_entered_never_supply_candidate(self):
        self.authenticate()
        self.push.handle_packet(self.packet("student_answer_rollcall"))
        self.push.handle_packet(self.packet("entered_time_table"))
        self.push.handle_packet('42/schoolTimeTable,["entered_time_table"]')
        self.assertIsNone(self.push.get_code(7, 42))

    def test_duplicate_does_not_extend_ttl_even_with_updated_code(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        original = self.push._candidates[("7", "42")]["expires"]
        self.advance(1200)
        self.push.handle_packet(self.packet(body={"course_id": 7, "rollcall_id": 42, "number_code": "4567"}))
        self.assertEqual(self.push.get_code(7, 42), "4567")
        self.assertEqual(self.push._candidates[("7", "42")]["expires"], original)
        self.advance(600)
        self.assertIsNone(self.push.get_code(7, 42))

    def test_stop_and_discard_block_replayed_start(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        self.push.handle_packet(self.packet("instructor_stop_rollcall", {"course_id": 7, "rollcall_id": 42}))
        self.push.handle_packet(self.packet())
        self.assertIsNone(self.push.get_code(7, 42))
        self.push.handle_packet(self.packet(body={"course_id": 8, "rollcall_id": 43, "number_code": "4567"}))
        self.push.discard(8, 43)
        self.push.handle_packet(self.packet(body={"course_id": 8, "rollcall_id": 43, "number_code": "4567"}))
        self.assertIsNone(self.push.get_code(8, 43))

    def test_cache_restore_needs_profile_and_preserves_original_expiry(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        self.advance(1200)
        restored = self.make_push()
        self.assertIsNone(restored.get_code(7, 42))
        self.authenticate(restored)
        self.assertEqual(restored.get_code(7, 42), "0123")
        self.advance(600)
        self.assertIsNone(restored.get_code(7, 42))
        restored.close()

    def test_discarded_cache_survives_restart(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        self.push.discard(7, 42)
        restored = self.make_push()
        self.authenticate(restored)
        restored.handle_packet(self.packet())
        self.assertIsNone(restored.get_code(7, 42))
        restored.close()

    def test_discard_idempotent_and_rollcall_discard_saves_only_changes(self):
        self.authenticate()
        with patch.object(self.push, "_save_locked", wraps=self.push._save_locked) as save:
            for rid in range(1, 200):
                self.push.discard_rollcall(rid)
            save.assert_not_called()
            self.assertEqual(self.push._discarded, {})
            self.push.handle_packet(self.packet())
            self.push.handle_packet(self.packet(body={"course_id": 8, "rollcall_id": 42, "number_code": "4567"}))
            save.reset_mock()
            self.push.discard_rollcall(42)
            save.assert_called_once()
            self.assertIsNone(self.push.get_code(7, 42))
            self.assertIsNone(self.push.get_code(8, 42))
            expiry = self.push._discarded[("7", "42")]
            save.reset_mock()
            self.advance(10)
            self.push.discard(7, 42)
            self.push.discard_rollcall(42)
            save.assert_not_called()
            self.assertEqual(self.push._discarded[("7", "42")], expiry)

    def test_old_connection_failure_cannot_override_new_session(self):
        self.authenticate()
        epoch = self.push._epoch
        self.generation += 1
        self.push.refresh_session()
        self.authenticate()
        self.push._failure(n.AuthRequired(), epoch=epoch)
        self.assertTrue(self.push.status()["authenticated"])
        self.assertFalse(self.push.status()["auth_refresh_required"])
        self.assertEqual(self.push.status()["retry_seconds"], 0)

    def test_old_refresh_failure_cannot_override_new_refresh(self):
        entered, release = threading.Event(), threading.Event()
        def blocked_provider():
            entered.set()
            release.wait(2)
            raise RuntimeError("Private old session failure")
        self.push._provider = blocked_provider
        thread = threading.Thread(target=self.push.refresh_session)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            self.push._provider = self.provider
            self.generation += 1
            self.push.refresh_session()
            self.authenticate()
        finally:
            release.set()
            thread.join(2)
        self.assertTrue(self.push.status()["authenticated"])
        self.assertFalse(self.push.status()["auth_refresh_required"])

    def test_locked_old_cache_cannot_restore_discarded_code(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        original_unlink = Path.unlink
        def locked_unlink(path, *args, **kwargs):
            if path == self.push._path:
                raise PermissionError("Synthetic locked old cache")
            return original_unlink(path, *args, **kwargs)
        with patch.object(n.os, "replace", side_effect=PermissionError()), patch.object(Path, "unlink", new=locked_unlink), patch.object(n.time, "sleep"):
            self.push.discard(7, 42)
        self.assertTrue(self.push._invalid_path.exists())
        self.assertTrue(self.push._path.exists())
        restored = self.make_push()
        self.authenticate(restored)
        self.assertIsNone(restored.get_code(7, 42))
        restored.close()

    def test_startup_removes_only_own_stale_temporary(self):
        temporary = self.push._path.with_name(self.push._path.name + ".tmp")
        other = self.root / "unrelated.tmp"
        temporary.write_text("SYNTHETIC_OLD_PRIVATE_CACHE")
        other.write_text("leave this file")
        restored = self.make_push()
        self.assertFalse(temporary.exists())
        self.assertTrue(other.exists())
        restored.close()

    def test_clock_rollback_keeps_stop_tombstone_and_scope_is_exact(self):
        self.authenticate()
        self.push.discard(7, 42)
        self.now -= 600
        self.mono += 10
        self.push.handle_packet(self.packet())
        self.assertIsNone(self.push.get_code(7, 42))
        self.assertTrue(self.push.is_discarded(7, 42))
        self.assertFalse(self.push.is_discarded(8, 42))
        self.assertFalse(self.push.is_discarded(7, 43))
        self.mono += n.TTL
        self.assertFalse(self.push.is_discarded(7, 42))

    def test_scope_and_generation_change_clear_cache_and_old_packets(self):
        self.authenticate()
        old_epoch = self.push._epoch
        self.push.handle_packet(self.packet())
        self.generation += 1
        self.push.refresh_session()
        with self.assertRaises(n.Reconnect):
            self.push.handle_packet(self.packet(), old_epoch)
        self.authenticate()
        self.assertIsNone(self.push.get_code(7, 42))
        self.push.handle_packet(self.packet())
        self.sid += 1
        self.push.refresh_session()
        self.authenticate()
        self.assertIsNone(self.push.get_code(7, 42))

    def test_same_generation_refresh_revalidates_but_keeps_expiry(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        expiry = self.push._candidates[("7", "42")]["expires"]
        self.advance(100)
        self.push.refresh_session()
        self.assertIsNone(self.push.get_code(7, 42))
        self.authenticate()
        self.assertEqual(self.push.get_code(7, 42), "0123")
        self.assertEqual(self.push._candidates[("7", "42")]["expires"], expiry)

    def test_restore_rejects_different_identity_and_corrupt_ttl(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        self.sid += 1
        restored = self.make_push()
        self.authenticate(restored)
        self.assertIsNone(restored.get_code(7, 42))
        restored.close()
        self.sid -= 1
        self.push.handle_packet(self.packet())
        data = json.loads(self.push._path.read_text())
        data["candidates"][0]["expires"] += n.TTL
        self.push._path.write_text(json.dumps(data))
        restored = self.make_push()
        self.authenticate(restored)
        self.assertIsNone(restored.get_code(7, 42))
        restored.close()

    def test_maximum_cache_and_scope_reduction(self):
        self.authenticate()
        for rid in range(1, 21):
            self.advance(1)
            self.push.handle_packet(self.packet(body={"course_id": 7, "rollcall_id": rid, "number_code": "0123"}))
        self.assertEqual(self.push.status()["candidate_count"], 10)
        self.push.set_courses([8])
        self.assertEqual(self.push.status()["candidate_count"], 0)

    def test_clock_rollback_cannot_extend_ttl(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        self.mono += n.TTL
        self.now += 1
        self.assertIsNone(self.push.get_code(7, 42))

    def test_status_contains_no_ids_codes_or_payload(self):
        self.authenticate()
        self.push.handle_packet(self.packet())
        text = json.dumps(self.push.status())
        for forbidden in ("0123", "COOKIE_TEST_ONLY", "course_id", "rollcall_id", "student_id", "number_code", "scope"):
            self.assertNotIn(forbidden, text)

    def test_protocol_send_allowlist_and_namespace_variants(self):
        connection = MagicMock()
        self.push._connection = connection
        self.push.handle_packet('0{"sid":"SYNTHETIC_SID","pingInterval":25000,"pingTimeout":20000}')
        self.push.handle_packet("2")
        for ack in ("40/schoolTimeTable", '40/schoolTimeTable,{"sid":"SYNTHETIC_SID"}'):
            self.push.handle_packet(ack)
        self.assertEqual(self.push.status()["namespace_connections"], 1)
        self.assertEqual([x.args[0] for x in connection.send.call_args_list], ["40/schoolTimeTable,", "3"])
        with self.assertRaises(ValueError):
            n.send_protocol(connection, '42/schoolTimeTable,["write"]')
        self.assertNotIn("SYNTHETIC_SID", json.dumps(self.push.status()))

    def test_invalid_packets_and_close_paths(self):
        for packet in (b"binary", "x" * (n.MAX_PACKET + 1), "0[]", '0{"pingInterval":true}', '0{"pingTimeout":-1}', '0{"pingInterval":NaN}', '42/schoolTimeTable,{}', '42/schoolTimeTable,["number_rollcall_start",{},{}]'):
            with self.assertRaises(ValueError):
                self.push.handle_packet(packet)
        for packet in ("1", "41/schoolTimeTable", "41/schoolTimeTable,"):
            with self.assertRaises(n.ClosedConnection):
                self.push.handle_packet(packet)
        for packet in ("44/schoolTimeTable", "44/schoolTimeTable,"):
            with self.assertRaises(n.AuthRequired):
                self.push.handle_packet(packet)

    def test_backoff_auth_refresh_and_retry_after(self):
        self.push._failure(n.AuthRequired())
        self.assertTrue(self.push.status()["auth_refresh_required"])
        self.assertTrue(self.wake.is_set())
        self.push.refresh_session()
        self.assertFalse(self.push.status()["auth_refresh_required"])
        delays = []
        for _ in range(6):
            self.push._failure(ConnectionError("MUST_NOT_LOG"))
            delays.append(self.push._retry_until - self.now)
            self.advance(delays[-1])
        self.assertEqual(delays, [30, 60, 120, 240, 300, 300])
        self.push._failure(n.ResponseDenied(403))
        self.assertEqual(self.push.status()["retry_seconds"], 300)
        self.push._failure(n.ResponseDenied(429, {"Retry-After": "900"}))
        self.assertEqual(self.push.status()["retry_seconds"], 900)
        self.generation += 1
        self.push.refresh_session()
        self.assertEqual(self.push.status()["retry_seconds"], 900)
        self.assertNotIn("MUST_NOT_LOG", json.dumps(self.push.status()))

    def test_retry_after_date_large_and_persistent(self):
        self.assertEqual(n.retry_after(formatdate(self.now + 900, usegmt=True), self.now), self.now + 900)
        self.assertEqual(n.retry_after("9" * 100, self.now), n.MAX_DEADLINE)
        self.push._failure(n.ResponseDenied(429, {"retry-after": "900"}))
        restored = self.make_push()
        self.assertEqual(restored.status()["retry_seconds"], 900)
        restored.close()

    def test_ipv4_verified_tls_only(self):
        raw, context = MagicMock(), MagicMock()
        with patch.object(n.socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]) as dns, patch.object(n.socket, "socket", return_value=raw), patch.object(n.ssl, "create_default_context", return_value=context):
            self.assertIs(n.ipv4_tls_connect(lambda: False), context.wrap_socket.return_value)
            dns.assert_called_once_with(n.HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
            context.wrap_socket.assert_called_once_with(raw, server_hostname=n.HOST)
        context = ssl.create_default_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def fake_transport(self, profile_id=81, status=200):
        session, response, ws = MagicMock(), MagicMock(), MagicMock()
        response.status_code = status
        response.headers = {"Content-Type": "application/json"}
        response.content = json.dumps({"id": profile_id, "name": "PRIVATE_PROFILE_TEST"}).encode()
        session.get.return_value.__enter__.return_value = response
        session.prepare_request.return_value.headers = {"Cookie": "synthetic=COOKIE_TEST_ONLY"}
        ws.getstatus.return_value = 101
        ws.handshake_response = None
        def finish():
            self.stop.set()
            return self.packet()
        ws.recv.side_effect = ['0{"sid":"PRIVATE_SID_TEST"}', '42/schoolTimeTable,["entered_time_table"]', "40/schoolTimeTable,", self.packet(), finish]
        module = MagicMock()
        module.WebSocket.return_value = ws
        module.WebSocketTimeoutException = TimeoutError
        return session, response, ws, module

    def test_transport_profile_fixed_url_identity_and_lifecycle(self):
        session, response, ws, module = self.fake_transport()
        calls = iter(['0{"sid":"PRIVATE_SID_TEST"}', '42/schoolTimeTable,["entered_time_table"]', "40/schoolTimeTable,", self.packet(), ""])
        ws.recv.side_effect = lambda: next(calls)
        self.push._provider = lambda: (session, 81, 1)
        with patch.dict("sys.modules", {"websocket": module}), patch.object(n, "ipv4_tls_connect", return_value=MagicMock()):
            self.push._attempt(self.push._epoch)
        session.get.assert_called_once_with(n.BASE + "/api/profile", allow_redirects=False, timeout=(5, 10))
        self.assertFalse(session.trust_env)
        self.assertTrue(session.verify)
        self.assertEqual(ws.connect.call_args.args, (n.SOCKET_URL,))
        self.assertEqual(ws.connect.call_args.kwargs["redirect_limit"], 0)
        self.assertEqual(ws.connect.call_args.kwargs["origin"], n.BASE)
        self.assertEqual(self.push.status()["namespace_connections"], 1)
        self.assertEqual(self.push.status()["candidate_count"], 1)
        ws.close.assert_called_once_with(timeout=1)
        session.close.assert_called_once()
        text = json.dumps(self.push.status())
        for secret in ("PRIVATE_PROFILE_TEST", "PRIVATE_SID_TEST", "COOKIE_TEST_ONLY", "0123"):
            self.assertNotIn(secret, text)

    def test_profile_identity_mismatch_never_connects(self):
        session, response, ws, module = self.fake_transport(profile_id=82)
        self.push._provider = lambda: (session, 81, 1)
        with patch.dict("sys.modules", {"websocket": module}), patch.object(n, "ipv4_tls_connect") as transport:
            self.push._attempt(self.push._epoch)
        transport.assert_not_called()
        self.assertTrue(self.push.status()["auth_refresh_required"])
        self.assertFalse(self.push.status()["authenticated"])

    def test_profile_duplicate_nonjson_and_redirect_require_refresh(self):
        for kind in ("duplicate", "nonjson", "redirect"):
            session, response, ws, module = self.fake_transport()
            if kind == "duplicate":
                response.content = b'{"id":81,"id":82}'
            elif kind == "nonjson":
                response.headers = {"Content-Type": "text/html"}
            else:
                response.status_code = 302
            self.push._provider = lambda: (session, 81, 1)
            with patch.dict("sys.modules", {"websocket": module}), patch.object(n, "ipv4_tls_connect") as transport:
                self.push._attempt(self.push._epoch)
            transport.assert_not_called()
            self.assertTrue(self.push.status()["auth_refresh_required"])

    def test_upgrade_must_be101_and_redirect_exception_keeps_policy(self):
        for exceptional in (False, True):
            session, response, ws, module = self.fake_transport()
            ws.getstatus.return_value = 302
            ws.getheaders.return_value = {}
            if exceptional:
                ws.connect.side_effect = RuntimeError("Private redirect location")
                ws.handshake_response = type("Handshake", (), {"status": 302, "headers": {}})()
            self.push._provider = lambda: (session, 81, 1)
            with patch.dict("sys.modules", {"websocket": module}), patch.object(n, "ipv4_tls_connect", return_value=MagicMock()):
                self.push._attempt(self.push._epoch)
            ws.recv.assert_not_called()
            self.assertTrue(self.push.status()["auth_refresh_required"])
            self.assertEqual(self.push.status()["connections"], 0)

    def test_heartbeat_timeout_closes_owned_transport_and_backs_off(self):
        session, response, ws, module = self.fake_transport()
        self.push._provider = lambda: (session, 81, 1)
        count = [0]
        def receive():
            count[0] += 1
            if count[0] == 1:
                return '0{"pingInterval":25000,"pingTimeout":20000}'
            self.mono += 56
            raise TimeoutError()
        ws.recv.side_effect = receive
        with patch.dict("sys.modules", {"websocket": module}), patch.object(n, "ipv4_tls_connect", return_value=MagicMock()):
            self.push._attempt(self.push._epoch)
        self.assertEqual(self.push.status()["last_error_type"], "TimeoutError")
        self.assertEqual(self.push.status()["retry_seconds"], 30)
        ws.close.assert_called_once_with(timeout=1)
        session.close.assert_called_once()

    def test_session_refresh_during_profile_prevents_old_transport(self):
        session, response, ws, module = self.fake_transport()
        self.push._provider = lambda: (session, 81, 1)
        def changed_session():
            with self.push._lock:
                self.push._epoch += 1
            return response
        session.get.return_value.__enter__.side_effect = changed_session
        with patch.dict("sys.modules", {"websocket": module}), patch.object(n, "ipv4_tls_connect") as transport:
            old_epoch = self.push._epoch
            self.push._attempt(old_epoch)
        transport.assert_not_called()
        self.assertFalse(self.push.status()["authenticated"])

    def test_auth_failure_wait_loop_does_not_retry_until_refresh(self):
        self.push._failure(n.AuthRequired())
        with patch.object(self.push, "_attempt") as attempt, patch.object(self.push._reconnect, "wait", side_effect=lambda timeout: self.stop.set()):
            self.push._run()
        attempt.assert_not_called()

    def test_thread_start_once_close_and_stop_no_network(self):
        self.stop.set()
        with patch.object(self.push, "_attempt") as attempt:
            self.push.start()
            self.push.close()
            attempt.assert_not_called()
        self.assertFalse(self.push.status()["running"])
        with self.assertRaises(RuntimeError):
            self.push.start()


if __name__ == "__main__":
    unittest.main()
