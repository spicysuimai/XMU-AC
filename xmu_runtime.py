"""Local runtime support. QR text decoding is adapted from tronclass-autosigner (MIT).

See THIRD_PARTY_NOTICES.md. No login credentials or QR payloads are stored here.
"""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from urllib.parse import unquote

VERSION = "1.3.0"
LOCK = threading.RLock()


def atomic_json(path, value):
    path = Path(path)
    with LOCK:
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        # Brief Windows readers may omit FILE_SHARE_DELETE. Keep the old complete
        # file until replacement succeeds; only sharing/permission failures retry.
        try:
            for attempt in range(6):
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.05 * 2 ** attempt)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class LogStream:
    def __init__(self, logger, console=None):
        self.logger, self.console = logger, console
        self.local = threading.local()

    def write(self, value):
        if self.console:
            self.console.write(value)
        text = getattr(self.local, "pending", "") + value
        lines = text.split("\n")
        self.local.pending = lines.pop()
        for line in lines:
            if line.strip():
                self.logger.info(line.rstrip("\r"))
        return len(value)

    def flush(self):
        if self.console:
            self.console.flush()

    def isatty(self):
        return False


def configure_logging(root):
    if isinstance(sys.stdout, LogStream):
        return
    logger = logging.getLogger("xmu-ac")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(Path(root) / "checkin.log", maxBytes=5 * 1024 * 1024,
                                  backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    console = sys.stdout if sys.stdout.isatty() else None
    sys.stdout = LogStream(logger, console)
    sys.stderr = LogStream(logger, sys.stderr if sys.stderr.isatty() else None)


@contextmanager
def worker_guard(root):
    """The venv launcher has a parent process; record the actual worker PID."""
    root = Path(root)
    lock = open(root / "worker.lock", "a+b")
    lock.seek(0, 2)
    if lock.tell() == 0:
        lock.write(b"0")
        lock.flush()
    lock.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise RuntimeError("已有 XMU 数字码提取器工作进程，拒绝重复启动")
    pid_path = root / "auto_checkin.pid"
    pid_path.write_text(str(os.getpid()), encoding="ascii")
    try:
        yield
    finally:
        if pid_path.exists() and pid_path.read_text(encoding="ascii").strip() == str(os.getpid()):
            pid_path.unlink()
        lock.close()


def parse_qr_payload(text):
    """Decode JSON, TronClass compact text and URL/deep-link wrappers, never invent data."""
    if not isinstance(text, str) or len(text) > 65536:
        return None
    candidates = [text.strip()]
    for key in ("_wg_p", "p", "_p"):
        candidates.extend(unquote(m.group(1)) for m in re.finditer(r"[?&]" + key + r"=([^&]+)", text))
    fields = ["courseId", "activityId", "activityType", "data", "rollcallId", "groupSetId",
              "accessCode", "action", "enableGroupRollcall", "createUser", "joinCourse"]
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = {}
            for part in raw.split("!"):
                if "~" not in part:
                    continue
                key, value = part.split("~", 1)
                try:
                    index = int(key, 36)
                    name = fields[index] if 0 <= index < len(fields) else key
                except ValueError:
                    name = key
                if value.startswith(chr(16)):
                    try:
                        value = str(int(value[1:], 36))
                    except ValueError:
                        continue
                else:
                    value = value.replace(chr(31), "~").replace(chr(30), "!")
                obj[name] = value
        if isinstance(obj, dict):
            rid, data = obj.get("rollcallId"), obj.get("data")
            if (isinstance(rid, (int, str)) and not isinstance(rid, bool)
                    and re.fullmatch(r"[0-9]+", str(rid))
                    and isinstance(data, str) and 0 < len(data) <= 16384):
                return {"rollcallId": str(rid), "data": data}
    return None


class State:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "checkin_state.json"
        self.lock = threading.RLock()
        saved = read_json(self.path, {})
        self.handled = saved.get("handled", {}) if isinstance(saved, dict) else {}
        self.pending = saved.get("pending", {}) if isinstance(saved, dict) else {}

    def save(self):
        with self.lock:
            self.handled = dict(sorted(self.handled.items(), key=lambda x: x[1]["at"])[-2000:])
            atomic_json(self.path, {"version": 1, "handled": self.handled, "pending": self.pending})

    def done(self, rid, reason):
        with self.lock:
            self.handled[str(rid)] = {"reason": reason, "at": time.time()}
            self.pending.pop(str(rid), None)
            self.save()

    def confirmed(self, rid, course, kind):
        """Only called after the platform confirms our own roster entry."""
        with self.lock, LOCK:
            records_path = self.root / "checkin_record.json"
            records = json.loads(records_path.read_text(encoding="utf-8")) if records_path.exists() else []
            if not isinstance(records, list):
                raise ValueError("签到记录格式异常，保留原文件")
            if not any(str(row.get("rollcall_id")) == str(rid) for row in records if isinstance(row, dict)):
                records.append({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "type": kind,
                                "course": course, "detail": "平台名单已确认", "rollcall_id": str(rid)})
                atomic_json(records_path, records[-200:])
            self.done(rid, "confirmed")


class Notices:
    def __init__(self, root, desktop=True):
        self.path = Path(root) / "checkin_alerts.json"
        self.lock = threading.RLock()
        self.desktop = desktop and os.name == "nt"
        self.last_desktop = 0

    def emit(self, key, title, message, rid=None, level="warning"):
        with self.lock:
            items = read_json(self.path, [])
            if not isinstance(items, list):
                items = []
            prior = next((row for row in items if row.get("key") == key and not row.get("resolved")), None)
            if prior and time.time() - prior.get("at", 0) < 1800:
                return
            if prior:
                items.remove(prior)
            items.append({"key": key, "title": title, "message": message, "rollcall_id": str(rid or ""),
                          "level": level, "at": time.time(), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "resolved": level == "info"})
            atomic_json(self.path, items[-100:])
            show_desktop = self.desktop and time.time() - self.last_desktop >= 15
            if show_desktop:
                self.last_desktop = time.time()
        print(f"[提醒] {title}: {message}")
        if show_desktop:
            # Passing text on stdin avoids shell interpolation and keeps credentials out of argv.
            script = ("$j=[Console]::In.ReadToEnd()|ConvertFrom-Json;"
                      "Add-Type -AssemblyName System.Windows.Forms;"
                      "$n=New-Object System.Windows.Forms.NotifyIcon;"
                      "$n.Icon=[System.Drawing.SystemIcons]::Information;$n.Visible=$true;"
                      "$n.ShowBalloonTip(10000,[string]$j.title,[string]$j.message,"
                      "[System.Windows.Forms.ToolTipIcon]::Info);Start-Sleep -Seconds 12;$n.Dispose()")
            try:
                import base64
                proc = subprocess.Popen(["powershell.exe", "-NoProfile", "-EncodedCommand",
                                         base64.b64encode(script.encode("utf-16-le")).decode()],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                proc.stdin.write(json.dumps({"title": title, "message": message}, ensure_ascii=True).encode())
                proc.stdin.close()
            except OSError:
                print("[提醒] 桌面通知不可用；待处理事项已保存在控制台")

    def resolve(self, rid):
        with self.lock:
            items = read_json(self.path, [])
            for row in items:
                if row.get("rollcall_id") == str(rid):
                    row["resolved"] = True
            atomic_json(self.path, items)


class QrApi:
    """Loopback only, authenticated POST, no external notification service."""
    def __init__(self, service, port=8788):
        self.service, self.port = service, port
        self.token = secrets.token_urlsafe(32)
        self.server = None

    def start(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, content, html=False):
                body = content.encode() if html else json.dumps(content, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.headers.get("Host") not in (f"127.0.0.1:{api.port}", f"localhost:{api.port}"):
                    self.reply(403, {"error": "invalid_host"})
                elif self.path == "/":
                    self.reply(200, QR_PAGE.replace("__TOKEN__", api.token), html=True)
                elif self.path == "/health":
                    self.reply(200, {"version": VERSION, "pid": os.getpid(), "read_only": True})
                elif self.path == "/status" and self.headers.get("X-XMU-Token") == api.token:
                    self.reply(200, api.service.status())
                else:
                    self.reply(404, {"error": "not_found"})

            def do_POST(self):
                if self.headers.get("X-XMU-Token") != api.token:
                    self.reply(403, {"error": "需要从本机二维码处理页面提交"})
                    return
                if self.path != "/qr":
                    self.reply(404, {"error": "not_found"})
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536:
                        raise ValueError("内容大小无效")
                    data = json.loads(self.rfile.read(size).decode("utf-8"))
                    parsed = parse_qr_payload(data.get("payload", "")) if isinstance(data, dict) else None
                    if not parsed:
                        raise ValueError("无法识别二维码内容，请粘贴扫码得到的完整链接或内容")
                    result = api.service.submit_manual(parsed)
                    self.reply(200 if result.get("ok") else 202 if result.get("pending") else 400, result)
                except (ValueError, TypeError, UnicodeError) as exc:
                    self.reply(400, {"ok": False, "error": str(exc)})
                except Exception:
                    self.reply(503, {"ok": False, "error": "请求暂未完成，请检查控制台并重试"})

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True, name="qr-local-api").start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


QR_PAGE = r'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>XMU 数字码提取器 · 本机处理</title><style>body{font:16px system-ui;max-width:720px;margin:40px auto;padding:20px;background:#f5f3ed;color:#242d32}textarea{box-sizing:border-box;width:100%;height:150px;padding:12px}button{padding:10px 20px;margin:12px 0}pre{white-space:pre-wrap}#status{padding:16px;background:white;border-radius:12px}</style>
<h1>二维码签到</h1><p>粘贴现场扫码得到的完整链接、JSON 或二维码文字。动态二维码可能很快过期，请及时提交。</p>
<textarea id="payload" placeholder="粘贴扫码内容"></textarea><br><button id="send">提交并核对签到结果</button><pre id="result" role="status"></pre>
<h2>待处理提醒</h2><div id="status">正在读取…</div><script>
const token='__TOKEN__', headers={'Content-Type':'application/json','X-XMU-Token':token};
document.getElementById('send').onclick=async()=>{let b=document.getElementById('send');b.disabled=true;try{let r=await fetch('/qr',{method:'POST',headers,body:JSON.stringify({payload:document.getElementById('payload').value})});let d=await r.json();document.getElementById('result').textContent=d.ok?'平台已确认签到成功':d.pending?'已提交，正在等待平台确认，请留意下方状态':d.error||'未能确认成功';if(d.ok)document.getElementById('payload').value='';}catch(e){document.getElementById('result').textContent='服务暂不可用，请查看控制台';}finally{b.disabled=false;refresh();}};
async function refresh(){try{let d=await(await fetch('/status',{headers})).json();document.getElementById('status').textContent=(d.alerts||[]).filter(a=>!a.resolved).map(a=>a.time+' '+a.title+'：'+a.message).join('\n')||'暂无待处理提醒；成功结果会写入签到记录。';}catch(e){document.getElementById('status').textContent='无法连接签到服务';}}refresh();setInterval(refresh,5000);
</script></html>'''
