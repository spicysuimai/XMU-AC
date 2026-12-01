"""Polling and confirmed attendance results, retaining XMU-AC's login/GPS helpers."""
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

from xmu_runtime import VERSION, State, Notices, QrApi, atomic_json, read_json
from number_push import NumberPush

ACTIVE = {"in_progress", "active", "on_going", "started"}
ENDED = {"finished", "expired", "closed", "stopped", "cancelled"}
SIGNED = "on_call_fine"


class Service:
    def __init__(self, app, session=None, student_id=None, desktop=True):
        self.app = app
        self.root = Path(app.SESSION_FILE).parent
        self.session, self.student_id = session, student_id
        self.state = State(self.root)
        self.notices = Notices(self.root, desktop=desktop)
        self.stop = threading.Event()
        self.session_lock = threading.RLock()
        self.session_generation = 0
        self.targets_lock = threading.RLock()
        self.action_locks = {}
        self.targets = {}
        self.activity_courses = {}
        self.courses = []
        self.failures = {}
        self.retry_at = {}
        self.first_seen = {}
        self.query_count = 0
        self.last_poll = 0
        self.last_error = ""
        self.last_relogin = 0
        self.api = None
        self.wake = threading.Event()
        self.number_push = NumberPush(self.root / "private_number_push", self.push_session, self.stop, self.wake)

    def push_session(self):
        with self.session_lock:
            return self.clone_session(), self.student_id, self.session_generation

    def forget_number(self, rid):
        self.number_push.discard_rollcall(rid)

    @staticmethod
    def valid_number(code):
        return isinstance(code, str) and re.fullmatch(r"[0-9]{4}", code) is not None

    def clone_session(self):
        with self.session_lock:
            cloned = self.app.requests.Session()
            cloned.headers.update(self.session.headers)
            cloned.cookies.update(self.session.cookies)
            cloned.xmu_generation = self.session_generation
            return cloned

    def close_session(self, session):
        # Preserve sliding/rotated cookies, but never overwrite a newly logged-in session.
        with self.session_lock:
            if getattr(session, "xmu_generation", -1) == self.session_generation:
                self.session.cookies.update(session.cookies)
        session.close()

    def action_lock(self, rid):
        with self.targets_lock:
            return self.action_locks.setdefault(str(rid), threading.RLock())

    def me(self, detail):
        for row in detail.get("student_rollcalls", []):
            if not isinstance(row, dict):
                continue
            if (row.get("user_no") is not None and str(row["user_no"]) == str(self.app.STUDENT_ID)) or (
                    row.get("student_id") is not None and str(row["student_id"]) == str(self.student_id)):
                return row
        return None

    def detail(self, rid, session):
        response = session.get(f"{self.app.BASE_URL}/api/rollcall/{rid}/student_rollcalls", timeout=10)
        response.raise_for_status()
        detail = response.json()
        if not isinstance(detail, dict):
            raise ValueError("点名详情不是有效对象")
        with self.targets_lock:
            cid = self.activity_courses.get(str(rid))
        for field, expected in (("id", rid), ("rollcall_id", rid), ("course_id", cid)):
            if expected is not None and detail.get(field) is not None and str(detail[field]) != str(expected):
                raise ValueError("ActivityIdentityMismatch")
        return detail

    def confirm(self, rid, session, retries=3):
        for attempt in range(retries):
            try:
                mine = self.me(self.detail(rid, session))
                if mine and mine.get("rollcall_status") == SIGNED:
                    return True
            except Exception:
                pass
            if attempt + 1 < retries:
                self.stop.wait(0.4 * (attempt + 1))
        return False

    def complete(self, rid, name, kind):
        self.state.confirmed(rid, name, kind)
        self.forget_number(rid)
        self.notices.resolve(rid)
        with self.targets_lock:
            self.targets.pop(str(rid), None)
        self.retry_at.pop(str(rid), None)
        print(f"[OK] {kind} {name} rid={rid} 平台名单已确认")

    def failure(self, key, title, message, rid=None):
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        self.last_error = message
        if count == 1 or count % 10 == 0:
            print(f"[WARN] {title}：{message}（第 {count} 次，将重试）")
        if count >= 3:
            self.notices.emit(key, title, message, rid)

    def mark_closed(self, rid, name):
        self.forget_number(rid)
        with self.state.lock:
            pending = self.state.pending.get(str(rid))
        if pending:
            self.notices.emit(f"unconfirmed:{rid}", name + " 签到结果待核实",
                              "点名已结束，提交后仍未确认本人已签到，请核对平台考勤。", rid)
        self.state.done(rid, "ended")
        with self.targets_lock:
            self.targets.pop(str(rid), None)

    @staticmethod
    def kind(rc):
        if "qr" in str(rc.get("type") or "").lower():
            return "二维码"
        if rc.get("is_radar"):
            return "GPS"
        if rc.get("is_number"):
            return "数字"
        return "其他"

    def is_active(self, detail):
        return detail.get("status") in ACTIVE and not self.app._end_time_passed(detail.get("end_time"))

    def pending_wait(self, rid, session):
        with self.state.lock:
            pending = dict(self.state.pending.get(str(rid), {}))
        if not pending:
            return False
        if self.confirm(rid, session, retries=1):
            self.complete(rid, pending["course"], pending["kind"])
            return True
        if time.time() - pending["at"] < 30:
            return True
        self.notices.emit(f"pending:{rid}", pending["course"] + " 尚未确认签到成功",
                          "已提交，但平台名单尚未确认。程序将继续回查和重试，请留意考勤。", rid)
        # Keep the pending receipt across restarts until a confirmed result or known end.
        return False

    def submit(self, rid, name, kind, session, action):
        """A timeout can still mean the server committed; always read back before retry."""
        rid = str(rid)
        with self.action_lock(rid):
            with self.state.lock:
                if rid in self.state.handled:
                    return {"ok": self.state.handled[rid]["reason"] == "confirmed", "error": "点名已处理"}
            if self.pending_wait(rid, session):
                return {"ok": rid in self.state.handled, "pending": rid not in self.state.handled}
            # Persist intent before the PUT, so a restart cannot blindly submit again.
            with self.state.lock:
                self.state.pending[rid] = {"at": time.time(), "course": name, "kind": kind}
                self.state.save()
            accepted = False
            try:
                accepted = bool(action())
            except Exception:
                pass
            if self.confirm(rid, session):
                self.complete(rid, name, kind)
                return {"ok": True}
            self.retry_at[rid] = time.time() + 30
            self.failure(f"submit:{rid}", name + " 签到未确认",
                         "接口已接受，等待平台确认" if accepted else "提交未确认，稍后回查并重试", rid)
            return {"ok": False, "pending": True}

    def process(self, rc, course, session):
        rid = str(rc.get("id") or rc.get("rollcall_id") or "")
        if not rid:
            return
        with self.targets_lock:
            self.activity_courses[rid] = course["id"]
        with self.state.lock:
            if rid in self.state.handled:
                self.forget_number(rid)
                return
        name = course.get("display_name") or course.get("name") or "未知课程"
        # All types keep their real personal status, including QR.
        if rc.get("status") in {SIGNED, "on_personal_leave"}:
            self.forget_number(rid)
            with self.state.lock:
                receipt = self.state.pending.get(rid)
            if rc.get("status") == SIGNED and receipt:
                self.complete(rid, receipt["course"], receipt["kind"])
            else:
                self.state.done(rid, "already_signed" if rc.get("status") == SIGNED else "leave")
                self.notices.resolve(rid)
                with self.targets_lock:
                    self.targets.pop(rid, None)
            return
        detail = self.detail(rid, session)
        mine = self.me(detail)
        if mine and mine.get("rollcall_status") == SIGNED:
            self.forget_number(rid)
            with self.state.lock:
                receipt = self.state.pending.get(rid)
            if receipt:
                self.complete(rid, receipt["course"], receipt["kind"])
            else:
                self.state.done(rid, "already_signed")
                self.notices.resolve(rid)
            return
        if detail.get("status") in ENDED or self.app._end_time_passed(detail.get("end_time")):
            self.mark_closed(rid, name)
            return
        if not self.is_active(detail) or mine is None:
            # Missing/unknown status is transient. It is never persisted as completed.
            self.failure(f"detail:{rid}", name + " 状态暂不可用", "点名状态或本人名单信息不完整", rid)
            return
        kind = self.kind(rc)
        if rid not in self.first_seen:
            self.first_seen[rid] = time.time()
            print(f"[NEW] {name} ({kind}) rid={rid}")
        if kind == "二维码":
            with self.targets_lock:
                self.targets.setdefault(rid, {"cid": course["id"], "name": name,
                                               "next_fetch": 0, "gate_at": 0, "gate_wait": True})
            return
        if kind == "其他":
            self.notices.emit(f"unsupported:{rid}", name + " 需要手动签到",
                              "检测到当前脚本不支持的签到类型，请在畅课完成。", rid)
            return
        if self.pending_wait(rid, session) or time.time() < self.retry_at.get(rid, 0):
            return
        wait, _ = self.app.checkin_gate(rid, session, time.time() - self.first_seen[rid])
        if wait:
            return
        if kind == "数字":
            self.process_number(rid, course, rc, session)
        else:
            self.submit(rid, name, kind, session, lambda: self.app.answer_radar_auto(rid, session)[0])

    def process_number(self, rid, course, rc, session):
        """Use a scoped start-event candidate, then confirm the current own status."""
        name = course.get("display_name") or course.get("name") or "未知课程"
        cid = course["id"]
        if self.number_push.is_discarded(cid, rid):
            return
        code = self.number_push.get_code(cid, rid)
        from_push = self.valid_number(code)
        if not from_push:
            detail = self.detail(rid, session)
            code = detail.get("number_code")
            if not self.valid_number(code):
                code = self.app.get_number_code_from_timetable(rid, cid, rc.get("rollcall_time"), session)
        if not self.valid_number(code):
            self.failure(f"code:{rid}", name + " 暂无有效数字码",
                         "推送及备用接口尚未提供有效数字码，程序将继续等待。", rid)
            return
        # A gate, fallback request or pending-result read can take time. Revalidate
        # both the activity and our own row before creating a submission intent.
        detail = self.detail(rid, session)
        mine = self.me(detail)
        if mine and mine.get("rollcall_status") in {SIGNED, "on_personal_leave"}:
            self.process(dict(rc, status=mine["rollcall_status"]), course, session)
            return
        if detail.get("status") in ENDED or self.app._end_time_passed(detail.get("end_time")):
            self.mark_closed(rid, name)
            return
        if not self.is_active(detail) or mine is None:
            return
        # A response carrying identities must agree with the requested activity.
        for field, expected in (("course_id", cid), ("rollcall_id", rid), ("id", rid)):
            if detail.get(field) is not None and str(detail[field]) != str(expected):
                self.failure(f"identity:{rid}", name + " 活动信息不一致", "将重新读取活动信息，暂不提交。", rid)
                return
        if from_push and not self.valid_number(self.number_push.get_code(cid, rid)):
            return
        if self.number_push.is_discarded(cid, rid):
            return

        def action():
            # The receiver can remove an expired/stopped candidate concurrently.
            if self.number_push.is_discarded(cid, rid):
                return False
            current = self.number_push.get_code(cid, rid) if from_push else code
            if not self.valid_number(current):
                return False
            return self.app.answer_number(rid, current, session)

        self.submit(rid, name, "数字", session, action)

    def poll_once(self):
        self.number_push.set_courses([course["id"] for course in self.courses])
        if self.number_push.status().get("auth_refresh_required"):
            self.renew_login()
        session = self.clone_session()
        try:
            for course in self.courses:
                key = "course:" + str(course["id"])
                if time.time() < self.retry_at.get(key, 0):
                    continue
                try:
                    rows = self.app.get_rollcalls(course["id"], session, self.student_id)
                    self.query_count += 1
                    self.failures.pop(key, None)
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        try:
                            self.process(row, course, session)
                        except self.app.requests.HTTPError as exc:
                            if exc.response is not None and exc.response.status_code == 401:
                                raise
                            self.failure("rollcall:" + str(row.get("rollcall_id") or row.get("id")),
                                         "读取点名失败", type(exc).__name__)
                        except Exception as exc:
                            self.failure("rollcall:" + str(row.get("rollcall_id") or row.get("id")),
                                         "处理点名暂时失败", type(exc).__name__)
                except self.app.requests.HTTPError as exc:
                    if exc.response is not None and exc.response.status_code == 401:
                        self.renew_login()
                        break
                    self.course_error(key, course, exc)
                except Exception as exc:
                    self.course_error(key, course, exc)
            self.last_poll = time.time()
        finally:
            self.close_session(session)
        self.write_status()

    def course_error(self, key, course, exc):
        self.failure(key, course.get("name", "课程") + " 查询失败", type(exc).__name__)
        self.retry_at[key] = time.time() + min(120, 15 * 2 ** min(self.failures[key] - 1, 3))

    def renew_login(self):
        if time.time() - self.last_relogin < 300:
            return
        self.last_relogin = time.time()
        session, sid = self.app.do_login()
        if session and sid:
            with self.session_lock:
                old = self.session
                self.session, self.student_id = session, sid
                self.session_generation += 1
            old.close()
            self.number_push.refresh_session()
            print("[登录] 已通过原有 CAS 登录模块恢复会话")
        else:
            self.notices.emit("login", "登录会话失效", "原登录模块暂未恢复，请检查网络或账号登录状态。")

    def qr_tick(self):
        with self.targets_lock:
            targets = list(self.targets.items())
        for rid, target in targets:
            if time.time() < target["next_fetch"]:
                continue
            with self.action_lock(rid):
                with self.state.lock:
                    if rid in self.state.handled:
                        continue
                session = self.clone_session()
                try:
                    detail = self.detail(rid, session)
                    mine = self.me(detail)
                    if mine and mine.get("rollcall_status") == SIGNED:
                        with self.state.lock:
                            receipt = self.state.pending.get(rid)
                        if receipt:
                            self.complete(rid, receipt["course"], receipt["kind"])
                        else:
                            self.state.done(rid, "already_signed")
                            self.notices.resolve(rid)
                            with self.targets_lock:
                                self.targets.pop(rid, None)
                        continue
                    if not self.is_active(detail):
                        if detail.get("status") in ENDED or self.app._end_time_passed(detail.get("end_time")):
                            self.mark_closed(rid, target["name"])
                        continue
                    if self.pending_wait(rid, session):
                        continue
                    # The cached decision includes both allowed and waiting states.
                    if time.time() - target["gate_at"] >= 5:
                        target["gate_wait"], _ = self.app.checkin_gate(
                            rid, session, time.time() - self.first_seen.get(rid, time.time()))
                        target["gate_at"] = time.time()
                    if target["gate_wait"]:
                        continue
                    if mine is None:
                        self.failure(f"qr-member:{rid}", target["name"] + " 名单信息不完整", "未找到本人，暂不提交", rid)
                        target["next_fetch"] = time.time() + 15
                        continue
                    response = session.get(f"{self.app.BASE_URL}/api/course/{target['cid']}/rollcall/{rid}/qr_code", timeout=5)
                    data = response.json() if response.status_code == 200 else {}
                    token = (data.get("data") or data.get("qr_code")) if isinstance(data, dict) else None
                    if not isinstance(token, str) or not token:
                        target["next_fetch"] = time.time() + (300 if response.status_code in (403, 404) else 30)
                        self.notices.emit(f"qr:{rid}", target["name"] + " 需要二维码内容",
                                          f"自动取码未成功（HTTP {response.status_code}）。请现场扫码，将内容粘贴到 http://127.0.0.1:8788/ 。", rid)
                        continue
                    self.submit(rid, target["name"], "二维码", session,
                                lambda: session.put(f"{self.app.BASE_URL}/api/rollcall/{rid}/answer_qr_rollcall",
                                                    json={"data": token, "deviceId": str(uuid.uuid4())}, timeout=5).status_code == 200)
                except Exception as exc:
                    target["next_fetch"] = time.time() + 15
                    self.failure(f"qr-read:{rid}", target["name"] + " 二维码处理暂不可用", type(exc).__name__, rid)
                finally:
                    self.close_session(session)

    def submit_manual(self, parsed):
        rid = parsed["rollcallId"]
        with self.action_lock(rid):
            session = self.clone_session()
            try:
                detail = self.detail(rid, session)
                mine = self.me(detail)
                if mine is None:
                    return {"ok": False, "error": "名单中找不到本人，未提交"}
                if mine.get("rollcall_status") == SIGNED:
                    self.notices.resolve(rid)
                    self.state.done(rid, "already_signed")
                    return {"ok": True, "already_signed": True}
                if not self.is_active(detail) or "qr" not in str(detail.get("type") or "").lower():
                    return {"ok": False, "error": "该二维码点名未在进行中，未提交"}
                with self.targets_lock:
                    name = self.targets.get(rid, {}).get("name", "二维码签到")
                return self.submit(rid, name, "二维码", session,
                                   lambda: session.put(f"{self.app.BASE_URL}/api/rollcall/{rid}/answer_qr_rollcall",
                                                       json={"data": parsed["data"], "deviceId": str(uuid.uuid4())}, timeout=5).status_code == 200)
            finally:
                self.close_session(session)

    def status(self):
        with self.targets_lock:
            targets = [{"rid": rid, "course": t["name"]} for rid, t in self.targets.items()]
        return {"version": VERSION, "pid": os.getpid(), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_poll": self.last_poll, "courses": len(self.courses), "queries": self.query_count,
                "qr_targets": targets, "last_error": self.last_error,
                "number_push": self.number_push.status(),
                "alerts": read_json(self.root / "checkin_alerts.json", [])}

    def write_status(self):
        atomic_json(self.root / "runtime_status.json", self.status())

    def qr_worker(self):
        while not self.stop.is_set():
            try:
                self.qr_tick()
            except Exception as exc:
                self.failure("qr-loop", "二维码循环异常", type(exc).__name__)
            self.stop.wait(1)

    def run(self):
        self.session, self.student_id = self.app.do_login()
        if not self.session or not self.student_id:
            return False
        self.api = QrApi(self)
        try:
            self.api.start()
            print(f"[二维码] 本机处理入口 http://127.0.0.1:{self.api.port}/")
        except OSError:
            self.api = None
            self.notices.emit("qr-api", "二维码处理入口未启动", "8788 端口被占用，请查看控制台。自动轮询继续运行。")
        worker = threading.Thread(target=self.qr_worker, daemon=True, name="qr-worker")
        worker.start()
        print(f"[启动] XMU 数字码提取器 {VERSION}：推送接收、原有规则与结果回查")
        self.notices.emit("started", "XMU 数字码提取器已启动", f"v{VERSION}；本机处理入口 http://127.0.0.1:8788/", level="info")
        last_courses, last_heartbeat = 0, 0
        try:
            while not self.stop.is_set():
                self.wake.clear()
                if time.time() - last_courses >= 600 or not self.courses:
                    try:
                        rows = self.app.get_courses(self.session)
                        if rows:
                            self.courses = rows
                            self.number_push.set_courses([course["id"] for course in rows])
                            self.number_push.start()
                            last_courses = time.time()
                            print(f"[课程] 已加载 {len(rows)} 门")
                        else:
                            self.failure("courses", "课程列表暂不可用", "接口未返回课程，将保留现有会话继续重试")
                    except Exception as exc:
                        self.failure("courses", "课程列表暂不可用", type(exc).__name__)
                if self.courses:
                    self.poll_once()
                if time.time() - last_heartbeat >= 300:
                    print(f"[心跳] 课程 {len(self.courses)} 门，累计查询 {self.query_count} 次，二维码待处理 {len(self.targets)} 条")
                    last_heartbeat = time.time()
                self.wake.wait(self.app.INTERVAL)
        finally:
            self.stop.set()
            self.number_push.close()
            worker.join(timeout=20)
            if self.api:
                self.api.stop()
            self.write_status()
            self.session.close()
