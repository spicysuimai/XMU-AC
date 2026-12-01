"""Isolated local fake-platform tests. Never contacts XMU or sends desktop notices."""
import contextlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

os.environ.setdefault("STUDENT_ID", "test-student")
os.environ.setdefault("PASSWORD", "test-only")
fake_login = types.ModuleType("xmulogin")
fake_login.xmulogin = Mock(side_effect=AssertionError("Tests must never log in"))
sys.modules["xmulogin"] = fake_login
import auto_checkin as app
from checkin_service import Service
from xmu_runtime import QrApi, State, Notices, parse_qr_payload, read_json, worker_guard


class Platform:
    def __init__(self):
        self.events = []
        self.signed = False
        self.accept = True
        self.commit_then_disconnect = False
        self.confirm_after = 0
        self.reads_after_put = 0
        self.puts = 0
        self.qr_http = 200
        self.course_http = 200
        self.detail_status = "in_progress"
        self.kind = "数字"
        self.member = True
        self.missing_detail = False
        self.code = "4821"
        self.timetable_code = "4821"
        self.payloads = []
        self.detail_identity = {}
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, data):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                platform.events.append(("GET", self.path))
                if "/student/" in self.path:
                    self.reply(platform.course_http, [platform.row()])
                elif self.path.endswith("/qr_code"):
                    self.reply(platform.qr_http, {"data": "1792425000" + "a" * 32})
                elif "timetable_rollcalls" in self.path:
                    self.reply(200, {"rollcalls": [{"id": 9001, "number_code": platform.timetable_code}]})
                elif self.path.endswith("/student_rollcalls"):
                    if platform.puts:
                        platform.reads_after_put += 1
                        if platform.accept and platform.reads_after_put > platform.confirm_after:
                            platform.signed = True
                    self.reply(200, {} if platform.missing_detail else platform.detail())
                else:
                    self.reply(404, {})

            def do_PUT(self):
                platform.payloads.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)))))
                platform.events.append(("PUT", self.path))
                platform.puts += 1
                if platform.commit_then_disconnect:
                    platform.signed = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                self.reply(200, {"ok": platform.accept})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])

    def row(self):
        return {"rollcall_id": 9001, "type": "qr_rollcall" if self.kind == "二维码" else "another",
                "is_number": self.kind == "数字", "is_radar": self.kind == "GPS",
                "status": "on_call_fine" if self.signed else "absent",
                "rollcall_time": datetime.now(timezone.utc).isoformat()}

    def detail(self):
        end = datetime.now(timezone.utc) + timedelta(minutes=10)
        mine = {"student_id": 88, "user_no": app.STUDENT_ID,
                "rollcall_status": "on_call_fine" if self.signed else "absent"}
        return {**self.detail_identity, "status": self.detail_status, "type": self.row()["type"], "number_code": self.code,
                "end_time": end.isoformat(), "student_rollcalls": [mine] if self.member else []}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="xmu-isolated-")
        self.root = Path(self.tmp.name)
        self.platform = Platform()
        self.patches = [patch.object(app, "BASE_URL", self.platform.url),
                        patch.object(app, "SESSION_FILE", self.root / "session-unused.json"),
                        patch.object(app, "checkin_gate", return_value=(False, "test gate"))]
        for p in self.patches:
            p.start()
        self.session = app.requests.Session()
        self.service = Service(app, self.session, 88, desktop=False)
        self.course = {"id": 111, "name": "测试课程"}
        self.service.courses = [self.course]
        app.TIMETABLE_CODE_CACHE.clear()

    def tearDown(self):
        self.service.stop.set()
        self.session.close()
        self.platform.stop()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def records(self):
        return read_json(self.root / "checkin_record.json", [])

    def process(self):
        self.service.process(self.platform.row(), self.course, self.session)

    def test_numeric_confirmed_and_restart_deduplicated(self):
        self.service.poll_once()
        self.assertEqual(1, self.platform.puts)
        self.assertEqual("confirmed", self.service.state.handled["9001"]["reason"])
        self.assertEqual(1, len(self.records()))
        restored = Service(app, self.session, 88, desktop=False)
        restored.courses = [self.course]
        restored.poll_once()
        self.assertEqual(1, self.platform.puts)

    def test_http_200_without_confirmation_never_success(self):
        self.platform.accept = False
        self.process()
        self.assertNotIn("9001", self.service.state.handled)
        self.assertIn("9001", self.service.state.pending)
        self.assertEqual([], self.records())
        self.process()
        self.assertEqual(1, self.platform.puts)

    def test_delayed_confirmation_does_not_duplicate_submission(self):
        self.platform.confirm_after = 2
        self.process()
        self.assertEqual(1, self.platform.puts)
        self.assertEqual(1, len(self.records()))

    def test_disconnect_after_commit_is_recovered_by_readback(self):
        self.platform.commit_then_disconnect = True
        self.process()
        self.assertEqual(1, self.platform.puts)
        self.assertEqual(1, len(self.records()))

    def test_restart_with_pending_receipt_rechecks_before_put(self):
        self.platform.accept = False
        self.process()
        restored = Service(app, self.session, 88, desktop=False)
        self.platform.signed = True
        restored.process(self.platform.row(), self.course, self.session)
        self.assertEqual(1, self.platform.puts)
        self.assertEqual(1, len(self.records()))

    def test_missing_detail_status_retries_and_recovers(self):
        self.platform.missing_detail = True
        self.process()
        self.assertNotIn("9001", self.service.state.handled)
        self.assertEqual(0, self.platform.puts)
        self.platform.missing_detail = False
        self.process()
        self.assertEqual(1, len(self.records()))

    def test_finished_history_is_silent(self):
        self.platform.detail_status = "finished"
        self.platform.kind = "二维码"
        self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual([], read_json(self.root / "checkin_alerts.json", []))
        self.assertEqual({}, self.service.targets)

    def test_already_signed_qr_avoids_giveup_and_resubmission(self):
        self.platform.kind = "二维码"
        self.platform.signed = True
        self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual("already_signed", self.service.state.handled["9001"]["reason"])

    def test_numeric_fallback_timetable(self):
        self.platform.code = None
        self.process()
        self.assertTrue(any("timetable_rollcalls" in path for _, path in self.platform.events))
        self.assertEqual(1, len(self.records()))

    def test_push_candidate_submits_with_leading_zero_and_confirms(self):
        self.platform.code = self.platform.timetable_code = None
        with patch.object(self.service.number_push, "get_code", return_value="0042") as get_code:
            self.service.poll_once()
        get_code.assert_called_with(111, "9001")
        self.assertEqual("0042", self.platform.payloads[0]["numberCode"])
        self.assertFalse(any("timetable_rollcalls" in path for _, path in self.platform.events))
        self.assertEqual("confirmed", self.service.state.handled["9001"]["reason"])
        self.assertNotIn("0042", json.dumps(self.records()))
        self.assertNotIn("0042", json.dumps(self.service.status()))

    def test_no_candidate_and_null_http_codes_waits_without_submit(self):
        self.platform.code = self.platform.timetable_code = None
        self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual({}, self.service.state.pending)
        self.assertEqual([], self.records())

    def test_push_expired_during_revalidation_creates_no_intent(self):
        with patch.object(self.service.number_push, "get_code", side_effect=["0042", None]):
            self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual({}, self.service.state.pending)

    def test_push_removed_just_before_action_never_submits_or_confirms(self):
        with patch.object(self.service.number_push, "get_code", side_effect=["0042", "0042", None]):
            self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual([], self.records())
        self.assertNotIn("9001", self.service.state.handled)

    def test_activity_ends_while_gate_runs(self):
        def ended(*args):
            self.platform.detail_status = "finished"
            return False, "allowed"
        app.checkin_gate.side_effect = ended
        with patch.object(self.service.number_push, "get_code", return_value="0042"):
            self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual("ended", self.service.state.handled["9001"]["reason"])

    def test_own_status_changes_while_gate_runs(self):
        def signed(*args):
            self.platform.signed = True
            return False, "allowed"
        app.checkin_gate.side_effect = signed
        with patch.object(self.service.number_push, "get_code", return_value="0042"):
            self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual("already_signed", self.service.state.handled["9001"]["reason"])

    def test_push_still_respects_gate(self):
        app.checkin_gate.return_value = True, "waiting"
        with patch.object(self.service.number_push, "get_code", return_value="0042") as get_code:
            self.process()
        get_code.assert_not_called()
        self.assertEqual(0, self.platform.puts)

    def test_fresh_mismatched_course_is_rejected(self):
        original_detail = self.service.detail
        def other_course(*args):
            return dict(original_detail(*args), course_id=112)
        with patch.object(self.service, "detail", side_effect=other_course), \
                patch.object(self.service.number_push, "get_code", return_value="0042"):
            self.process()
        self.assertEqual(0, self.platform.puts)

    def test_mismatched_detail_cannot_mark_signed_or_ended(self):
        for state in ("in_progress", "finished"):
            self.platform.detail_status = state
            self.platform.detail_identity = {"id": 9002, "course_id": 112}
            with self.assertRaisesRegex(ValueError, "ActivityIdentityMismatch"):
                self.process()
            self.assertNotIn("9001", self.service.state.handled)
            self.assertEqual(0, self.platform.puts)
        self.platform.signed = True
        self.assertFalse(self.service.confirm("9001", self.session, retries=1))

    def test_mismatched_fallback_detail_never_supplies_code(self):
        # The first response is correct. The fallback's distinct response is not.
        original = self.platform.detail
        calls = []
        def replies():
            calls.append(1)
            result = original()
            if len(calls) == 2:
                result.update(id=9002, course_id=112)
            return result
        with patch.object(self.platform, "detail", side_effect=replies), \
                self.assertRaisesRegex(ValueError, "ActivityIdentityMismatch"):
            self.process()
        self.assertEqual(2, len(calls))
        self.assertEqual(0, self.platform.puts)

    def test_wrong_signed_detail_cannot_mark_current_activity_done(self):
        original = self.platform.detail
        def signed_other_activity():
            result = original()
            result["student_rollcalls"][0]["rollcall_status"] = "on_call_fine"
            return dict(result, id=9002, course_id=112)
        with patch.object(self.platform, "detail", side_effect=signed_other_activity), \
                self.assertRaisesRegex(ValueError, "ActivityIdentityMismatch"):
            self.process()
        self.assertNotIn("9001", self.service.state.handled)
        self.assertEqual([], self.records())

    def test_teacher_stop_blocks_http_fallback_despite_lagging_active_state(self):
        from number_push import scope_key
        push = self.service.number_push
        push.set_courses([111])
        with push._lock:
            push._adopt_scope_locked(scope_key(88, 0)[1])
            push._authenticated = True
        push.handle_packet('42/schoolTimeTable,["instructor_stop_rollcall",{"course_id":111,"rollcall_id":9001}]')
        self.process()
        self.assertEqual(0, self.platform.puts)
        self.assertEqual({}, self.service.state.pending)

    def test_decoded_start_event_reaches_service_and_is_removed_after_confirmation(self):
        from number_push import scope_key
        self.platform.code = self.platform.timetable_code = None
        push = self.service.number_push
        push.set_courses([111])
        with push._lock:
            push._adopt_scope_locked(scope_key(88, 0)[1])
            push._authenticated = True
        push.handle_packet('42/schoolTimeTable,["student_answer_rollcall",{"course_id":111,"rollcall_id":9001,"number_code":"9999"}]')
        self.assertIsNone(push.get_code(111, 9001))
        push.handle_packet('42/schoolTimeTable,["number_rollcall_start",{"course_id":111,"rollcall_id":9001,"number_code":"0042"}]')
        self.assertTrue(self.service.wake.is_set())
        self.service.poll_once()
        self.assertEqual("0042", self.platform.payloads[0]["numberCode"])
        self.assertEqual("confirmed", self.service.state.handled["9001"]["reason"])
        self.assertIsNone(push.get_code(111, 9001))
        self.assertNotIn("0042", (self.root / "private_number_push" / "number_push_candidates.json").read_text())

    def test_mismatched_confirm_does_not_create_success_record(self):
        self.service.activity_courses["9001"] = 111
        self.platform.signed = True
        self.platform.detail_identity = {"course_id": 112}
        self.assertFalse(self.service.confirm("9001", self.session, retries=1))
        self.assertEqual([], self.records())

    def test_invalid_fallback_code_is_rejected(self):
        self.platform.code = "１２３４"
        self.platform.timetable_code = "12 4"
        self.process()
        self.assertEqual(0, self.platform.puts)

    def test_push_http_200_alone_is_not_success(self):
        self.platform.accept = False
        with patch.object(self.service.number_push, "get_code", return_value="0042"):
            self.process()
        self.assertEqual(1, self.platform.puts)
        self.assertEqual([], self.records())
        self.assertIn("9001", self.service.state.pending)

    def test_push_auth_refresh_uses_original_login_and_reconnects(self):
        new_session = app.requests.Session()
        with patch.object(self.service.number_push, "status", return_value={"auth_refresh_required": True}), \
                patch.object(app, "do_login", return_value=(new_session, 88)), \
                patch.object(self.service.number_push, "refresh_session") as refresh:
            self.service.poll_once()
        refresh.assert_called_once()
        self.assertEqual(1, self.service.session_generation)
        new_session.close()

    def test_qr_fetch_success_is_confirmed(self):
        self.platform.kind = "二维码"
        self.process()
        self.service.qr_tick()
        self.assertEqual(1, self.platform.puts)
        self.assertEqual("二维码", self.records()[0]["type"])
        self.assertEqual({}, self.service.targets)

    def test_qr_http_200_unconfirmed_stays_pending(self):
        self.platform.kind = "二维码"
        self.platform.accept = False
        self.process()
        self.service.qr_tick()
        self.assertEqual([], self.records())
        self.assertIn("9001", self.service.state.pending)

    def test_qr_403_notifies_without_fake_submission_or_permanent_skip(self):
        self.platform.kind = "二维码"
        self.platform.qr_http = 403
        self.process()
        self.service.qr_tick()
        self.service.qr_tick()
        self.assertEqual(0, self.platform.puts)
        self.assertNotIn("9001", self.service.state.handled)
        alerts = read_json(self.root / "checkin_alerts.json", [])
        self.assertEqual(1, len(alerts))
        self.assertIn("403", alerts[0]["message"])
        self.assertEqual(1, sum(path.endswith("qr_code") for _, path in self.platform.events))

    def test_cached_wait_gate_does_not_accidentally_allow_next_tick(self):
        self.platform.kind = "二维码"
        self.process()
        app.checkin_gate.return_value = (True, "waiting")
        self.service.qr_tick()
        self.service.qr_tick()
        self.assertFalse(any(path.endswith("qr_code") for _, path in self.platform.events))

    def test_manual_payload_and_platform_confirmation(self):
        self.platform.kind = "二维码"
        result = self.service.submit_manual({"rollcallId": "9001", "data": "real-test-payload"})
        self.assertTrue(result["ok"])
        self.assertEqual(1, len(self.records()))

    def test_manual_finished_payload_is_rejected_without_put(self):
        self.platform.kind = "二维码"
        self.platform.detail_status = "finished"
        self.assertFalse(self.service.submit_manual({"rollcallId": "9001", "data": "test"})["ok"])
        self.assertEqual(0, self.platform.puts)

    def test_manual_nonmember_is_rejected_without_put(self):
        self.platform.kind = "二维码"
        self.platform.member = False
        self.assertFalse(self.service.submit_manual({"rollcallId": "9001", "data": "test"})["ok"])
        self.assertEqual(0, self.platform.puts)

    def test_transient_course_error_is_backed_off(self):
        self.platform.course_http = 503
        self.service.poll_once()
        before = len(self.platform.events)
        self.service.poll_once()
        self.assertEqual(before, len(self.platform.events))
        self.assertNotIn("9001", self.service.state.handled)

    def test_401_uses_existing_login_module(self):
        self.platform.course_http = 401
        with patch.object(self.service, "renew_login") as renew:
            self.service.poll_once()
            renew.assert_called_once()

    def test_notice_dedup_and_resolution(self):
        n = self.service.notices
        n.emit("same", "test", "message", "9001")
        n.emit("same", "test", "message", "9001")
        self.assertEqual(1, len(read_json(n.path, [])))
        n.resolve("9001")
        self.assertTrue(read_json(n.path, [])[0]["resolved"])

    def test_confirmed_records_preserve_existing_entries(self):
        (self.root / "checkin_record.json").write_text('[{"course":"existing","time":"2026-11-10"}]', encoding="utf-8")
        self.process()
        self.assertEqual("existing", self.records()[0]["course"])
        self.service.state.confirmed("9001", "测试课程", "数字")
        self.assertEqual(2, len(self.records()))

    def test_corrupt_records_are_preserved_instead_of_overwritten(self):
        path = self.root / "checkin_record.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.service.state.confirmed("9001", "test", "数字")
        self.assertEqual("{broken", path.read_text(encoding="utf-8"))
        self.assertNotIn("9001", self.service.state.handled)

    def test_cookie_updates_survive_cloned_requests(self):
        clone = self.service.clone_session()
        clone.cookies.set("session", "rotated", domain="example.test")
        self.service.close_session(clone)
        self.assertEqual("rotated", self.service.session.cookies.get("session"))

    def test_old_clone_cannot_overwrite_new_login_cookie(self):
        clone = self.service.clone_session()
        clone.cookies.set("session", "old", domain="example.test")
        self.service.session_generation += 1
        self.service.session.cookies.set("session", "new", domain="example.test")
        self.service.close_session(clone)
        self.assertEqual("new", self.service.session.cookies.get("session"))

    def test_concurrent_manual_submissions_are_deduplicated(self):
        self.platform.kind = "二维码"
        threads = [threading.Thread(target=self.service.submit_manual,
                                    args=({"rollcallId": "9001", "data": "test"},)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(1, self.platform.puts)
        self.assertEqual(1, len(self.records()))

    def test_worker_guard_and_actual_pid(self):
        with worker_guard(self.root):
            self.assertEqual(str(os.getpid()), (self.root / "auto_checkin.pid").read_text())
            with self.assertRaises(RuntimeError):
                with worker_guard(self.root):
                    self.fail("duplicate worker allowed")
        self.assertFalse((self.root / "auto_checkin.pid").exists())

    def test_local_api_auth_and_manual_e2e(self):
        self.platform.kind = "二维码"
        api = QrApi(self.service, port=0)
        api.start()
        url = f"http://127.0.0.1:{api.port}"
        try:
            self.assertEqual(200, self.session.get(url + "/health").status_code)
            self.assertEqual(200, self.session.get(url + "/").status_code)
            content = {"payload": json.dumps({"rollcallId": "9001", "data": "test-payload"})}
            self.assertEqual(403, self.session.post(url + "/qr", json=content).status_code)
            result = self.session.post(url + "/qr", json=content, headers={"X-XMU-Token": api.token})
            self.assertTrue(result.json()["ok"])
            self.assertEqual(1, len(self.records()))
        finally:
            api.stop()


class PayloadTests(unittest.TestCase):
    def test_json(self):
        self.assertEqual({"rollcallId": "9001", "data": "valid"}, parse_qr_payload('{"rollcallId":9001,"data":"valid"}'))

    def test_url_json(self):
        text = json.dumps({"rollcallId": 9001, "data": "valid"})
        self.assertEqual("valid", parse_qr_payload("https://example.test/j?p=" + quote(text))["data"])

    def test_compact_base36_id(self):
        self.assertEqual({"rollcallId": "9001", "data": "valid"}, parse_qr_payload("!3~valid!4~" + chr(16) + "6y1"))

    def test_url_compact(self):
        text = "!3~valid!4~9001"
        self.assertEqual("9001", parse_qr_payload("tronclass://scanner-jumper?_wg_p=" + quote(text))["rollcallId"])

    def test_invalid_payloads(self):
        for text in ["", "random", "{}", '{"rollcallId":1}', '{"rollcallId":"../1","data":"x"}', "x" * 65537]:
            self.assertIsNone(parse_qr_payload(text))


if __name__ == "__main__":
    unittest.main(verbosity=2)
