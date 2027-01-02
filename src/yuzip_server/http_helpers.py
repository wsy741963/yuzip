# —— 职责：HTTP/JSON 辅助：日志、JSON 序列化与响应、错误响应、请求体读取 ——

import json
import os
import sys
import time


for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


_LOG_MAX_BYTES = 10 * 1024 * 1024
_LOG_ROTATE_EVERY = 128
_LOG_CALLS = 0


def _maybe_rotate_log():
    var = os.environ.get("TRIM_PKGVAR")
    if not var:
        return
    path = os.path.join(var, "info.log")
    try:
        st = os.stat(path)
        if st.st_size < _LOG_MAX_BYTES:
            return
        out = os.fstat(sys.stdout.fileno())
        if (out.st_dev, out.st_ino) != (st.st_dev, st.st_ino):
            return
        sys.stdout.flush()
        os.replace(path, path + ".1")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.dup2(fd, sys.stdout.fileno())
        finally:
            os.close(fd)
    except (OSError, ValueError, AttributeError):
        pass


def log(msg):
    global _LOG_CALLS
    # 命令可能带原始字节，先转成可编码文本再记录。
    try:
        msg = "%s" % msg
    except Exception:
        pass
    line = "[YuZip] %s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), json_safe(msg))
    if len(line) > 8192:
        line = line[:8192] + "...(truncated)"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)
    _LOG_CALLS += 1
    if _LOG_CALLS % _LOG_ROTATE_EVERY == 0:
        _maybe_rotate_log()

def json_safe(obj):
    """递归把字符串中的原始字节转成专用区文本，保证响应能编码成 JSON。"""
    if isinstance(obj, str):
        return _yz_codec.pua_escape(obj)
    if isinstance(obj, dict):
        # 大列表里绝大多数值是不可变标量，直接复用省掉一整轮递归调用。
        return {json_safe(k): (json_safe(v) if isinstance(v, (str, dict, list, tuple)) else v)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) if isinstance(v, (str, dict, list, tuple)) else v
                for v in obj]
    return obj

def json_response(handler, code, obj):
    # 绝大多数响应不含原始字节代理字符，直接序列化并在编码失败时才递归转义。
    try:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        body = json.dumps(json_safe(obj), ensure_ascii=False).encode("utf-8")
    # 标记响应已开始写，装饰器据此避免重复写 400。
    handler._yz_responded = True
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)

def error(handler, code, message, **extra):
    payload = {"ok": False, "error": message}
    payload.update(extra)
    json_response(handler, code, payload)

class PasswordRequired(Exception):
    """压缩包需要密码时抛出，前端据此弹出密码框而不是红字错误。"""

    def __init__(self, message, encrypted=True):
        super(PasswordRequired, self).__init__(message)
        self.encrypted = encrypted

def read_json(handler):
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        handler.close_connection = True
        raise ValueError("invalid Content-Length")
    if length <= 0 or length > _yz_core.MAX_BODY:
        handler.close_connection = True
        raise ValueError("request body too large")
    raw = handler.rfile.read(length)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON object expected")
    return data

