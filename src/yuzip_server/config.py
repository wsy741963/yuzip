# -*- coding: utf-8 -*-
"""YuZip 后端公共配置：共享常量与进程级可变状态。"""

import os
import re
import threading

_CACHE_LOCK = threading.RLock()
# 同步槽位持有的墙钟截止时间（time.monotonic 秒数），跨 run7z 与密码重试共享
SLOT_TLS = threading.local()

# 魔数集中定义，避免散落各难以调参。
LOG_CHUNK = 1 << 16
LOG_TAIL = 8
LOG_BUFFER_MAX = 65536
LOG_KEEP_TAIL = 4096
ZIP_PREFIX_SCAN = 16 * 1024 * 1024
PROGRESS_RE = re.compile(rb"(\d{1,3})\s*%")  # 进度百分比正则（预编译，避免每块重编译）

APP_NAME = "com.yu.yuzip"
APPDEST = os.environ.get("TRIM_APPDEST", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WWW_DIR = os.environ.get("YUZIP_WWW", os.path.join(APPDEST, "www"))
SEVENZ = os.environ.get("YUZIP_7Z", os.path.join(APPDEST, "bin", "7zzs"))
_AES_SO = os.path.join(APPDEST, "bin", "libyuzip_aes.so")
_AES_DYLIB = os.path.join(APPDEST, "bin", "libyuzip_aes.dylib")
# 未显式指定时兼容 macOS 的 .dylib 命名；显式 YUZIP_AES_LIB 始终优先。
AES_LIB = os.environ.get("YUZIP_AES_LIB") or (
    _AES_DYLIB if not os.path.exists(_AES_SO) and os.path.exists(_AES_DYLIB) else _AES_SO)
GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/com-yu-yuzip").rstrip("/")
SOCKET_PATH = os.environ.get("SOCKET_PATH", os.path.join(APPDEST, "app.sock"))
# socket 访问模式：默认仅属主可访问，网关以其他用户运行时可用环境变量放宽。
SOCKET_MODE = int(os.environ.get("YUZIP_SOCKET_MODE", "0o600"), 8)
API_SOCKET = "/var/run/trim_open_gateway_apiscope.socket"

VOL_RE = re.compile(r"^/vol\d+(/|$)")
VOL_ROOT_RE = re.compile(r"^/vol\d+$")

# 传统编码 ZIP 家族：压缩能力表与嵌套跳过表共用，避免漂移。
ZIP_LIKE_FORMATS = ('zip', 'jar', 'whl', 'apk', 'epub', 'docx', 'xlsx', 'pptx', 'odt', 'ods', 'odp')
