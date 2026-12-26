"""
TPad Server - 笔记本端控制服务器
接收小程序的WebSocket连接，模拟键盘/鼠标/手柄操作

依赖:
    - websockets: WebSocket服务器
    - pynput: 键盘鼠标控制
"""

APP_VERSION = "V1.7.0"

import asyncio
import websockets
import socket
import json
import time
import datetime
import threading
import queue
import concurrent.futures
import os
import sys
import random
import secrets
import urllib.parse
import uuid
import subprocess
import tkinter as tk
from tkinter import ttk, font, messagebox, colorchooser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pynput import mouse, keyboard
from pynput.mouse import Button, Controller as MouseController
from pynput.keyboard import Key, Controller as KeyboardController

from i18n import t, LANGUAGES, LANG_NAMES, set_language, get_language, system_language

try:
    from ble_client import get_ble_peripheral, LOG_FILE as BLE_LOG_FILE
    BLE_AVAILABLE = True
except ImportError:
    BLE_AVAILABLE = False
    BLE_LOG_FILE = None

# 系统托盘
try:
    import pystray
    from PIL import Image, ImageDraw
    TRAY_AVAILABLE = True
except ImportError:
    TRAY_AVAILABLE = False

# 二维码生成（扫码连接）
try:
    import qrcode
    QRCODE_AVAILABLE = True
except ImportError:
    QRCODE_AVAILABLE = False

# 应用所在目录（打包后为 exe 所在目录，开发模式为脚本所在目录）
if getattr(sys, 'frozen', False):
    APP_DIR = os.path.dirname(sys.executable)
    # PyInstaller onefile 模式下 --add-data 文件解压到临时目录
    _MEI_DIR = getattr(sys, '_MEIPASS', None)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    _MEI_DIR = None

def _resource_path(filename):
    """查找资源文件路径（兼容 PyInstaller 打包和开发模式）

    优先顺序：exe 同级目录 → PyInstaller 临时解压目录 → 返回 APP_DIR 下的路径
    """
    # 1. 先查 exe/脚本 同级目录（用户手动放的或之前版本遗留的）
    p = os.path.join(APP_DIR, filename)
    if os.path.exists(p):
        return p
    # 2. 再查 PyInstaller 临时解压目录（--add-data 带进来的）
    if _MEI_DIR:
        p = os.path.join(_MEI_DIR, filename)
        if os.path.exists(p):
            return p
    # 3. 都没找到，返回 APP_DIR 下的路径（让调用方自己判断）
    return os.path.join(APP_DIR, filename)

# 变身图片保存路径（放在 exe 所在目录，避免临时目录被清理）
IMAGE_SAVE_PATH = os.path.join(APP_DIR, 'transform_image.jpg')
HTTP_PORT = 8766

# 用户配置文件（持久化保存颜色等偏好）
CONFIG_PATH = os.path.join(APP_DIR, 'server_config.json')

# 服务端软件下载目录
DOWNLOAD_DIR = os.path.join(APP_DIR, 'downloads')
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

_original_print = print

def print(*args, **kwargs):
    """控制台输出统一加 [HH:MM:SS] 时间前缀（日志文件的格式由 log() 单独处理，不受影响）"""
    _original_print(f'[{datetime.datetime.now().strftime("%H:%M:%S")}]', *args, **kwargs)

def log(msg):
    """全局日志函数，同时输出到控制台和日志文件"""
    print(msg)
    if BLE_LOG_FILE:
        try:
            line = f'[{datetime.datetime.now().strftime("%H:%M:%S")}] {msg}'
            with open(BLE_LOG_FILE, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except Exception:
            pass

# 控制器实例（全局初始化一次，避免频繁创建销毁）
mouse_controller = MouseController()
keyboard_controller = KeyboardController()

# 心跳配置（超时时间可设置，默认5分钟）
HEARTBEAT_INTERVAL = 60
IDLE_TIMEOUT_MINUTES = 5
IDLE_TIMEOUT_OPTIONS = [1, 2, 3, 5, 10, 20, 30, 60]

# 变身图片保存路径连接码配置
pair_code = ''
PAIR_CODE_LENGTH = 4

# 绑定用户列表（持久化保存）：[{name, code}]
bound_users = []

# ============ 扫码绑定（这台手机 ↔ 这台电脑） ============
# 电脑身份标识：首次运行生成并持久化，换网卡/换 IP/覆盖安装均不变
IDENTITY_PATH = ''
MACHINE_ID = ''

# 已绑定的手机设备（持久化保存）：
# [{device_id, device_name, platform, token, bound_at, last_ip, last_seen}]
bindings = []
MAX_BINDINGS = 50
allow_scan_bind = True

# server_config.json 读写锁（GUI 线程与 WebSocket 线程都会写）
CONFIG_LOCK = threading.Lock()

# 手动保存记录时的电脑端确认请求队列（WebSocket 线程 -> GUI 线程）
bind_ask_queue = queue.Queue()


def _is_hex_id(value, min_len=16, max_len=64):
    """校验十六进制标识（machine_id/device_id/token）"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if len(text) < min_len or len(text) > max_len:
        return False
    return all(c in '0123456789abcdefABCDEF' for c in text)


def _parse_kv(data):
    """解析 a=1&b=2 形式的协议载荷（自动 URL 解码）"""
    result = {}
    for pair in (data or '').split('&'):
        if '=' not in pair:
            continue
        key, value = pair.split('=', 1)
        result[key] = urllib.parse.unquote(value)
    return result


def _read_config_file():
    """读取 server_config.json，失败返回空字典"""
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                return json.load(f) or {}
    except Exception as e:
        log(f'[配置] 读取失败: {e}')
    return {}


def load_machine_id():
    """读取/生成电脑身份 machine_id（32 位 hex）"""
    global MACHINE_ID, IDENTITY_PATH
    candidates = []
    if os.environ.get('APPDATA'):
        candidates.append(os.path.join(os.environ['APPDATA'], 'BaibianController', 'identity.json'))
    candidates.append(os.path.join(APP_DIR, 'identity.json'))

    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f) or {}
            mid = (data.get('machine_id') or '').strip()
            if _is_hex_id(mid, 32, 32):
                MACHINE_ID = mid.lower()
                IDENTITY_PATH = path
                return MACHINE_ID
        except Exception as e:
            log(f'[身份] 读取 {path} 失败: {e}')

    mid = uuid.uuid4().hex
    for path in candidates:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump({'machine_id': mid, 'created_at': int(time.time()), 'schema': 1},
                          f, ensure_ascii=False, indent=2)
            MACHINE_ID = mid
            IDENTITY_PATH = path
            print(f'[身份] 已生成电脑标识: {mid[:8]}**** ({path})')
            return MACHINE_ID
        except Exception as e:
            log(f'[身份] 写入 {path} 失败: {e}')

    # 都写不进去时仍在本次运行内保持一个稳定标识（重启会变，客户端需重新绑定）
    MACHINE_ID = mid
    IDENTITY_PATH = ''
    log('[身份] 电脑标识未能持久化，本次运行内有效')
    return MACHINE_ID


def load_bindings():
    """从 server_config.json 加载已绑定设备"""
    global bindings, allow_scan_bind
    config = _read_config_file()
    raw = config.get('bindings')
    bindings = [b for b in raw if isinstance(b, dict) and b.get('token')] if isinstance(raw, list) else []
    allow_scan_bind = bool(config.get('allow_scan_bind', True))


def save_bindings():
    """仅更新 bindings / allow_scan_bind 键，保留其他设置"""
    with CONFIG_LOCK:
        config = _read_config_file()
        config['bindings'] = bindings
        config['allow_scan_bind'] = allow_scan_bind
        try:
            with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log(f'[配置] 保存绑定设备失败: {e}')


def find_binding_by_token(token):
    """按 device_token 查找绑定记录"""
    for item in bindings:
        if item.get('token') == token:
            return item
    return None


def handle_bind_request(data, client_ip):
    """在已鉴权连接上处理 BIND_REQ，返回要回给客户端的文本"""
    fields = _parse_kv(data)
    if fields.get('v') != '1':
        return 'BIND_FAIL|协议版本不支持'

    device_id = (fields.get('device') or '').strip().lower()
    if not _is_hex_id(device_id, 16, 64):
        return 'BIND_FAIL|设备标识无效'

    platform = (fields.get('platform') or '').strip()
    if platform not in ('mp', 'harmony'):
        return 'BIND_FAIL|平台标识无效'

    if not allow_scan_bind:
        return 'BIND_FAIL|电脑端已关闭扫码绑定'

    device_name = (fields.get('name') or '').strip()[:32] or '手机'
    token, error = _create_binding(device_id, device_name, platform, client_ip)
    if error:
        return f'BIND_FAIL|{error}'
    machine_name = (get_network_name() or os.environ.get('COMPUTERNAME') or '电脑')[:24]
    return (f'BIND_OK|token={token}&name={urllib.parse.quote(machine_name, safe="")}'
            f'&did={MACHINE_ID}')


def _create_binding(device_id, device_name, platform, client_ip):
    """写入/轮换一条设备绑定，返回 (token, error)"""
    now = int(time.time())
    token = secrets.token_hex(16)

    existing = None
    for item in bindings:
        if item.get('device_id') == device_id:
            existing = item
            break

    if existing is None:
        if len(bindings) >= MAX_BINDINGS:
            return '', '绑定设备已达上限，请先在电脑端清理'
        bindings.append({
            'device_id': device_id,
            'device_name': device_name,
            'platform': platform,
            'token': token,
            'bound_at': now,
            'last_ip': client_ip,
            'last_seen': now,
        })
    else:
        # 同一台手机重新绑定：轮换 token，旧 token 立即失效
        existing.update({
            'device_name': device_name,
            'platform': platform,
            'token': token,
            'last_ip': client_ip,
            'last_seen': now,
        })

    save_bindings()
    print(f'[绑定] {device_name}({platform}) 绑定成功，token={token[:8]}****')
    return token, ''


async def handle_bind_ask(data, client_ip):
    """手动保存记录时的授权确认：在电脑端弹窗，60 秒无人响应视为拒绝"""
    fields = _parse_kv(data)
    if fields.get('v') != '1':
        return 'BIND_ASK_NO|协议版本不支持'

    device_id = (fields.get('device') or '').strip().lower()
    if not _is_hex_id(device_id, 16, 64):
        return 'BIND_ASK_NO|设备标识无效'

    platform = (fields.get('platform') or '').strip()
    if platform not in ('mp', 'harmony'):
        return 'BIND_ASK_NO|平台标识无效'

    if not allow_scan_bind:
        return 'BIND_ASK_NO|电脑端已关闭扫码绑定'

    callback = (gui_callbacks or {}).get('on_bind_ask')
    if not callback:
        return 'BIND_ASK_NO|电脑端未启用确认界面'

    device_name = (fields.get('name') or '').strip()[:32] or '手机'
    future = concurrent.futures.Future()
    bind_ask_queue.put({
        'device_name': device_name,
        'platform': platform,
        'client_ip': client_ip,
        'future': future,
    })
    print(f'[绑定确认] 等待电脑端确认: {device_name}({platform})')

    allowed = False
    try:
        allowed = await asyncio.wait_for(asyncio.wrap_future(future), timeout=BIND_ASK_TIMEOUT)
    except asyncio.TimeoutError:
        allowed = False
        if not future.done():
            future.set_result(False)
        print('[绑定确认] 超时未响应，按拒绝处理')

    if not allowed:
        return 'BIND_ASK_NO|用户拒绝或等待超时'

    token, error = _create_binding(device_id, device_name, platform, client_ip)
    if error:
        return f'BIND_ASK_NO|{error}'

    machine_name = (get_network_name() or os.environ.get('COMPUTERNAME') or '电脑')[:24]
    return (f'BIND_ASK_OK|token={token}&name={urllib.parse.quote(machine_name, safe="")}'
            f'&did={MACHINE_ID}')


def handle_bind_check(data):
    """只读查询：这台手机在电脑端是否已有免码记录（不创建、不轮换令牌）"""
    fields = _parse_kv(data)
    if fields.get('v') != '1':
        return 'BIND_CHECK_NO|协议版本不支持'

    device_id = (fields.get('device') or '').strip().lower()
    if not _is_hex_id(device_id, 16, 64):
        return 'BIND_CHECK_NO|设备标识无效'

    for item in bindings:
        if item.get('device_id') == device_id:
            machine_name = (get_network_name() or os.environ.get('COMPUTERNAME') or '电脑')[:24]
            return (f'BIND_CHECK_YES|token={item.get("token", "")}'
                    f'&name={urllib.parse.quote(machine_name, safe="")}&did={MACHINE_ID}')

    return 'BIND_CHECK_NO|没有对应的绑定记录'


# 启动时加载电脑身份与已绑定设备（GUI 与无界面运行都需要）
load_machine_id()
load_bindings()

# ============ 扫码连接状态 ============
QR_TICKET_TTL = 180        # 一次性票据有效期（秒）
QR_TICKET_KEEP = 4         # 同时保留的有效票据数（当前 + 最近几次，避免换码瞬间扫到旧码失败）
SESSION_TTL = 1800         # 扫码会话有效期（秒）＝30 分钟，用于断线重连
BIND_ASK_TIMEOUT = 120     # 手动保存授权确认超时（秒），超时视为拒绝
SESSION_TTL_MINUTES = SESSION_TTL // 60   # 提示文案用，保持与会话有效期一致
QR_SCHEME = 'tpad://connect'
SERVER_SID = secrets.token_hex(4)   # 服务端实例标识（每次启动变化）

tickets = {}        # ticket -> 过期时间戳
dead_tickets = {}   # 已消费/已过期 ticket -> 时间戳（仅用于给出准确的失败提示）
sessions = {}       # session -> 过期时间戳

# 全局状态
connected_clients = 0
current_conn_is_bound = False  # 当前连接是否来自绑定用户
current_conn_code = ''         # 当前连接使用的连接码
server_running = False
server_thread = None
ws_server = None
ws_loop = None  # 保存事件循环引用
gui_callbacks = None
http_server = None
http_thread = None

# ============ 双鼠标（宝剑光标）全局状态 ============
double_mouse_enabled = False
sword_cursor_pos = (0, 0)        # 宝剑光标当前热点位置
_system_mouse_backup = None      # 点击时系统鼠标备份（用于恢复）
sword_cursor_window = None       # SwordCursorOverlay 实例


def generate_pair_code():
    """生成随机4位数字连接码（避让已绑定的连接码）"""
    global pair_code
    bound_codes = {u['code'] for u in bound_users}
    for _ in range(100):
        code = ''.join([str(random.randint(0, 9)) for _ in range(PAIR_CODE_LENGTH)])
        if code not in bound_codes:
            pair_code = code
            break
    else:
        pair_code = ''.join([str(random.randint(0, 9)) for _ in range(PAIR_CODE_LENGTH)])
    print(f'[配对] 新连接码: {pair_code}')
    if gui_callbacks and 'on_pair_code_update' in gui_callbacks:
        gui_callbacks['on_pair_code_update'](pair_code)
    return pair_code


def _gen_unique_pair_code():
    """生成一个未被「绑定用户管理」占用的 4 位连接码（用于自动填入默认信息）"""
    used = {u.get('code') for u in bound_users}
    for _ in range(100):
        code = ''.join([str(random.randint(0, 9)) for _ in range(PAIR_CODE_LENGTH)])
        if code not in used:
            return code
    return ''.join([str(random.randint(0, 9)) for _ in range(PAIR_CODE_LENGTH)])


def _prune_tickets():
    """清理过期票据，并保留最近一批用于给出准确的失败提示"""
    now = time.time()
    for token in [t for t, exp in list(tickets.items()) if exp <= now]:
        tickets.pop(token, None)
        dead_tickets[token] = now
    if len(dead_tickets) > 32:
        for token, _ in sorted(dead_tickets.items(), key=lambda kv: kv[1])[:-32]:
            dead_tickets.pop(token, None)


def new_ticket():
    """生成一次性扫码票据，返回 (token, 过期时间戳)"""
    _prune_tickets()
    token = secrets.token_hex(16)
    tickets[token] = time.time() + QR_TICKET_TTL
    # 只保留最近若干个，避免过期票据无限堆积
    if len(tickets) > QR_TICKET_KEEP:
        for t, _ in sorted(tickets.items(), key=lambda kv: kv[1])[:len(tickets) - QR_TICKET_KEEP]:
            tickets.pop(t, None)
    return token, int(tickets[token])


def new_session():
    """生成扫码会话（用于断线重连）"""
    now = time.time()
    for token in [t for t, exp in list(sessions.items()) if exp < now - 3600]:
        sessions.pop(token, None)
    token = secrets.token_hex(16)
    sessions[token] = now + SESSION_TTL
    return token


def clear_qr_state():
    """服务停止时清空票据与会话"""
    tickets.clear()
    dead_tickets.clear()
    sessions.clear()


def get_local_ips():
    """列出本机私网 IPv4 地址，默认路由地址排在最前"""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    ips = [ip for ip in ips if not ip.startswith('127.')]
    preferred = get_local_ip()
    if preferred and not preferred.startswith('127.'):
        if preferred in ips:
            ips.remove(preferred)
        ips.insert(0, preferred)
    return ips or [preferred]


def build_qr_payload(ip, port, ticket, expire_ts):
    """构造扫码载荷（v1）：tpad://connect?v=1&ip=..&port=..&tk=..&sid=..&exp=..&name=..&did=.."""
    name = (get_network_name() or os.environ.get('COMPUTERNAME') or '')[:24]
    parts = [
        'v=1',
        f'ip={urllib.parse.quote(ip)}',
        f'port={port}',
        f'tk={ticket}',
        f'sid={SERVER_SID}',
        f'exp={expire_ts}',
        f'name={urllib.parse.quote(name, safe="")}',
        f'did={MACHINE_ID}',
    ]
    return QR_SCHEME + '?' + '&'.join(parts)


def parse_multipart_file(body, boundary_str):
    """从multipart/form-data中提取文件内容"""
    boundary = ('--' + boundary_str).encode()
    parts = body.split(boundary)
    for part in parts:
        part = part.strip(b'\r\n')
        if not part or part == b'--':
            continue
        idx = part.find(b'\r\n\r\n')
        if idx == -1:
            continue
        headers_raw = part[:idx].decode('utf-8', errors='ignore')
        file_data = part[idx + 4:]
        if file_data.endswith(b'\r\n'):
            file_data = file_data[:-2]
        if 'filename=' in headers_raw:
            return file_data
    return None


class ImageUploadHandler(BaseHTTPRequestHandler):
    """处理图片上传和软件下载的HTTP请求处理器"""

    def do_GET(self):
        if self.path == '/download/list':
            # 返回可下载的服务端软件列表
            try:
                files = []
                for f in os.listdir(DOWNLOAD_DIR):
                    fp = os.path.join(DOWNLOAD_DIR, f)
                    if os.path.isfile(fp):
                        size = os.path.getsize(fp)
                        files.append({'name': f, 'size': size})
                data = json.dumps(files).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self.send_response(500)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(f'Error: {str(e)}'.encode())
        elif self.path.startswith('/download/'):
            # 下载文件
            filename = self.path[len('/download/'):]
            # 防止路径穿越
            filename = os.path.basename(filename)
            fp = os.path.join(DOWNLOAD_DIR, filename)
            if os.path.isfile(fp):
                try:
                    with open(fp, 'rb') as f:
                        file_data = f.read()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
                    self.send_header('Content-Length', str(len(file_data)))
                    self.end_headers()
                    self.wfile.write(file_data)
                except Exception as e:
                    self.send_response(500)
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    self.wfile.write(f'Error: {str(e)}'.encode())
            else:
                self.send_response(404)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(b'File not found')
        else:
            self.send_response(404)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

    def do_POST(self):
        if self.path == '/upload':
            content_type = self.headers.get('Content-Type', '')
            content_length = int(self.headers.get('Content-Length', 0))
            log(f'[上传] 收到上传请求, Content-Length={content_length}, Content-Type={content_type}')
            body = self.rfile.read(content_length)

            try:
                if 'multipart/form-data' in content_type:
                    boundary_str = content_type.split('boundary=')[1]
                    file_data = parse_multipart_file(body, boundary_str)
                else:
                    file_data = body

                if file_data:
                    with open(IMAGE_SAVE_PATH, 'wb') as f:
                        f.write(file_data)
                    log(f'[上传] 图片保存成功, 大小={len(file_data)} 字节, 路径={IMAGE_SAVE_PATH}')
                    if gui_callbacks and 'on_image_uploaded' in gui_callbacks:
                        gui_callbacks['on_image_uploaded'](len(file_data))
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/plain')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    self.wfile.write(b'OK')
                else:
                    print('[上传] 未找到文件数据')
                    self.send_response(400)
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()
                    self.wfile.write(b'No file found')
            except Exception as e:
                print('[上传] 上传异常:', e)
                self.send_response(500)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(f'Error: {str(e)}'.encode())
        else:
            self.send_response(404)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_http_server():
    """启动HTTP服务器（用于接收图片上传）"""
    global http_server
    http_server = HTTPServer(('0.0.0.0', HTTP_PORT), ImageUploadHandler)
    http_server.serve_forever()


def stop_http_server():
    """停止HTTP服务器"""
    global http_server, http_thread
    if http_server:
        http_server.shutdown()
        http_server.server_close()
        http_server = None
    if http_thread:
        http_thread = None

# 键盘按键映射
KEY_MAP = {
    'a': 'a', 'b': 'b', 'c': 'c', 'd': 'd', 'e': 'e', 'f': 'f',
    'g': 'g', 'h': 'h', 'i': 'i', 'j': 'j', 'k': 'k', 'l': 'l',
    'm': 'm', 'n': 'n', 'o': 'o', 'p': 'p', 'q': 'q', 'r': 'r',
    's': 's', 't': 't', 'u': 'u', 'v': 'v', 'w': 'w', 'x': 'x',
    'y': 'y', 'z': 'z',
    'A': 'A', 'B': 'B', 'C': 'C', 'D': 'D', 'E': 'E', 'F': 'F',
    'G': 'G', 'H': 'H', 'I': 'I', 'J': 'J', 'K': 'K', 'L': 'L',
    'M': 'M', 'N': 'N', 'O': 'O', 'P': 'P', 'Q': 'Q', 'R': 'R',
    'S': 'S', 'T': 'T', 'U': 'U', 'V': 'V', 'W': 'W', 'X': 'X',
    'Y': 'Y', 'Z': 'Z',
    '0': '0', '1': '1', '2': '2', '3': '3', '4': '4',
    '5': '5', '6': '6', '7': '7', '8': '8', '9': '9',
    '!': '!', '@': '@', '#': '#', '$': '$', '%': '%',
    '^': '^', '&': '&', '*': '*', '(':'(', ')': ')',
    '-': '-', '_': '_', '=': '=', '+': '+',
    '[': '[', ']': ']', '{': '{', '}': '}',
    ';': ';', ':': ':', "'": "'", '"': '"',
    ',': ',', '.': '.', '<': '<', '>': '>',
    '/': '/', '?': '?', '\\': '\\', '|': '|',
    '`': '`', '~': '~',
    'SPACE': Key.space,
    'ENTER': Key.enter,
    'TAB': Key.tab,
    'BACKSPACE': Key.backspace,
    'DELETE': Key.delete,
    'ESC': Key.esc,
    'ARROW_UP': Key.up,
    'ARROW_DOWN': Key.down,
    'ARROW_LEFT': Key.left,
    'ARROW_RIGHT': Key.right,
    'F1': Key.f1, 'F2': Key.f2, 'F3': Key.f3, 'F4': Key.f4,
    'F5': Key.f5, 'F6': Key.f6, 'F7': Key.f7, 'F8': Key.f8,
    'F9': Key.f9, 'F10': Key.f10, 'F11': Key.f11, 'F12': Key.f12,
    'SHIFT': Key.shift,
    'CTRL': Key.ctrl,
    'ALT': Key.alt,
    'CAPS': Key.caps_lock,
}

GAMEPAD_KEY_MAP = {
    'A': Key.enter, 'B': Key.esc, 'X': 'x', 'Y': 'y',
    'DPAD_UP': Key.up, 'DPAD_DOWN': Key.down,
    'DPAD_LEFT': Key.left, 'DPAD_RIGHT': Key.right,
    'L1': 'q', 'R1': 'e', 'L2': 'w', 'R2': 'r',
    'START': Key.enter, 'SELECT': Key.esc,
    'L3': Key.shift, 'R3': Key.ctrl,
}


def get_local_ip():
    """获取本机IP地址"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _decode_console(raw):
    """解码命令行输出（Windows 控制台可能是 GBK 或 UTF-8）"""
    for enc in ('utf-8', 'gbk', 'mbcs'):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return ''


def get_wifi_name():
    """获取当前连接的WiFi名称(SSID)，非Windows或未连接WiFi时返回None"""
    if os.name != 'nt':
        return None
    try:
        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        result = subprocess.run(
            ['netsh', 'wlan', 'show', 'interfaces'],
            capture_output=True, timeout=5,
            stdin=subprocess.DEVNULL, creationflags=creationflags
        )
        text = _decode_console(result.stdout or b'')
        for line in text.splitlines():
            line = line.strip()
            # 只取 SSID 行，排除 BSSID
            if line.startswith('SSID') and not line.startswith('BSSID'):
                ssid = line.partition(':')[2].strip()
                if ssid:
                    return ssid
    except Exception:
        pass
    return None


def get_network_profile_name():
    """获取Windows当前网络连接名称（有线时即网络配置文件名称）"""
    if os.name != 'nt':
        return None
    try:
        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        script = (
            "$p = Get-NetConnectionProfile | "
            "Where-Object { $_.IPv4Connectivity -eq 'Internet' } | Select-Object -First 1; "
            "if (-not $p) { $p = Get-NetConnectionProfile | Select-Object -First 1 }; "
            "$p.Name"
        )
        result = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
            capture_output=True, timeout=8,
            stdin=subprocess.DEVNULL, creationflags=creationflags
        )
        name = _decode_console(result.stdout or b'').strip()
        if name:
            return name
    except Exception:
        pass
    return None


def get_network_name():
    """获取当前网络名称：无线取WiFi名，有线取Windows网络配置文件名称"""
    return get_wifi_name() or get_network_profile_name()


def parse_command(message):
    """解析命令: 格式为 'TYPE|DATA'"""
    parts = message.split('|', 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    elif len(parts) == 1:
        return parts[0], ''
    return None, None


# ============ ctypes SendInput 底层鼠标控制（Windows） ============
try:
    import ctypes as _ctypes
    _user32 = _ctypes.windll.user32

    class _MOUSEINPUT(_ctypes.Structure):
        _fields_ = [
            ('dx', _ctypes.c_long), ('dy', _ctypes.c_long),
            ('mouseData', _ctypes.c_ulong), ('dwFlags', _ctypes.c_ulong),
            ('time', _ctypes.c_ulong), ('dwExtraInfo', _ctypes.c_void_p),
        ]

    class _INPUT_UNION(_ctypes.Union):
        _fields_ = [('mi', _MOUSEINPUT)]

    class _INPUT(_ctypes.Structure):
        _fields_ = [('type', _ctypes.c_ulong), ('union', _INPUT_UNION)]

    _INPUT_MOUSE = 0
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_MIDDLEDOWN = 0x0020
    _MOUSEEVENTF_MIDDLEUP = 0x0040

    def _ctypes_send_mouse(flags):
        """发送单个鼠标事件"""
        inp = _INPUT()
        inp.type = _INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(0, 0, 0, flags, 0, None)
        _user32.SendInput(1, _ctypes.byref(inp), _ctypes.sizeof(_INPUT))

    def _button_flags(button, down):
        """Button 枚举 → SendInput flags"""
        if button == Button.left:
            return _MOUSEEVENTF_LEFTDOWN if down else _MOUSEEVENTF_LEFTUP
        elif button == Button.right:
            return _MOUSEEVENTF_RIGHTDOWN if down else _MOUSEEVENTF_RIGHTUP
        elif button == Button.middle:
            return _MOUSEEVENTF_MIDDLEDOWN if down else _MOUSEEVENTF_MIDDLEUP
        return 0

    _CTYPES_OK = True
except Exception:
    _CTYPES_OK = False
    log('[警告] ctypes SendInput 初始化失败，点击可能不生效')


def _sword_press(button):
    """双鼠标模式：隐藏宝剑 → 瞬移 → press（不恢复位置）"""
    global _system_mouse_backup
    # 关键：点击前先隐藏宝剑窗口，防止它拦截 SendInput 事件
    _sword_hide_sync()
    _system_mouse_backup = mouse_controller.position
    if _CTYPES_OK:
        _user32.SetCursorPos(sword_cursor_pos[0], sword_cursor_pos[1])
        time.sleep(0.02)
        _ctypes_send_mouse(_button_flags(button, True))
    else:
        mouse_controller.position = sword_cursor_pos
        time.sleep(0.02)
        mouse_controller.press(button)


def _sword_release(button):
    """双鼠标模式：release → 恢复系统鼠标 → 恢复宝剑显示"""
    global _system_mouse_backup
    if _CTYPES_OK:
        _ctypes_send_mouse(_button_flags(button, False))
        time.sleep(0.03)
        if _system_mouse_backup:
            _user32.SetCursorPos(_system_mouse_backup[0], _system_mouse_backup[1])
            _system_mouse_backup = None
    else:
        mouse_controller.release(button)
        time.sleep(0.03)
        if _system_mouse_backup:
            mouse_controller.position = _system_mouse_backup
            _system_mouse_backup = None
    # 恢复宝剑显示
    _sword_show_sync()


def _sword_click(button, count=1):
    """双鼠标模式：隐藏宝剑 → 瞬移 → 完整 click → 恢复位置 → 恢复宝剑"""
    _sword_hide_sync()
    if _CTYPES_OK:
        backup = mouse_controller.position
        _user32.SetCursorPos(sword_cursor_pos[0], sword_cursor_pos[1])
        time.sleep(0.02)
        down_flag = _button_flags(button, True)
        up_flag = _button_flags(button, False)
        for _ in range(count):
            _ctypes_send_mouse(down_flag)
            time.sleep(0.04)
            _ctypes_send_mouse(up_flag)
            time.sleep(0.04)
        _user32.SetCursorPos(backup[0], backup[1])
    else:
        global _system_mouse_backup
        backup = mouse_controller.position
        mouse_controller.position = sword_cursor_pos
        time.sleep(0.02)
        for _ in range(count):
            mouse_controller.press(button)
            time.sleep(0.04)
            mouse_controller.release(button)
            time.sleep(0.04)
        mouse_controller.position = backup
    _sword_show_sync()


def _sword_hide_sync():
    """线程安全地隐藏宝剑窗口（切主线程 + 等待完成）"""
    if sword_cursor_window and sword_cursor_window.root:
        _done = threading.Event()
        sword_cursor_window.root.after(0, lambda: (sword_cursor_window.hide(), _done.set()))
        _done.wait(timeout=1)


def _sword_show_sync():
    """线程安全地显示宝剑窗口（切主线程 + 等待完成）"""
    if sword_cursor_window and sword_cursor_window.root:
        _done = threading.Event()
        sword_cursor_window.root.after(0, lambda: (sword_cursor_window.show(), _done.set()))
        _done.wait(timeout=1)


def handle_mouse_command(cmd_type, data):
    """处理鼠标命令（支持双鼠标宝剑光标模式）"""
    global double_mouse_enabled, sword_cursor_pos
    try:
        if double_mouse_enabled:
            log(f'[双鼠标] 收到 MOUSE 命令: {cmd_type}, sword_pos={sword_cursor_pos}, _CTYPES_OK={_CTYPES_OK}')

        # ============ 双鼠标宝剑光标模式 ============
        if double_mouse_enabled:
            if cmd_type == 'MOUSE_MOVE':
                parts = data.split(',')
                if len(parts) == 2:
                    dx, dy = int(parts[0]), int(parts[1])
                    sword_cursor_pos = (
                        sword_cursor_pos[0] + dx,
                        sword_cursor_pos[1] + dy
                    )
                    if gui_callbacks and 'on_sword_move' in gui_callbacks:
                        gui_callbacks['on_sword_move'](sword_cursor_pos)

            elif cmd_type == 'MOUSE_SCROLL':
                parts = data.split(',')
                if len(parts) == 2:
                    dx, dy = int(parts[0]), int(parts[1])
                    mouse_controller.position = sword_cursor_pos
                    mouse_controller.scroll(-dx * 2, -dy * 2)

            elif cmd_type == 'MOUSE_LEFT_DOWN':
                log(f'[双鼠标] _sword_press LEFT at {sword_cursor_pos}')
                _sword_press(Button.left)
            elif cmd_type == 'MOUSE_LEFT_UP':
                log(f'[双鼠标] _sword_release LEFT')
                _sword_release(Button.left)
            elif cmd_type == 'MOUSE_RIGHT_DOWN':
                log(f'[双鼠标] _sword_press RIGHT at {sword_cursor_pos}')
                _sword_press(Button.right)
            elif cmd_type == 'MOUSE_RIGHT_UP':
                log(f'[双鼠标] _sword_release RIGHT')
                _sword_release(Button.right)
            elif cmd_type == 'MOUSE_MIDDLE_DOWN':
                _sword_press(Button.middle)
            elif cmd_type == 'MOUSE_MIDDLE_UP':
                _sword_release(Button.middle)

        # ============ 原有模式（单鼠标） ============
        else:
            if cmd_type == 'MOUSE_MOVE':
                parts = data.split(',')
                if len(parts) == 2:
                    mouse_controller.move(int(parts[0]), int(parts[1]))

            elif cmd_type == 'MOUSE_SCROLL':
                parts = data.split(',')
                if len(parts) == 2:
                    dx, dy = int(parts[0]), int(parts[1])
                    mouse_controller.scroll(-dx * 2, -dy * 2)

            elif cmd_type == 'MOUSE_LEFT_DOWN':
                mouse_controller.press(Button.left)
            elif cmd_type == 'MOUSE_LEFT_UP':
                mouse_controller.release(Button.left)
            elif cmd_type == 'MOUSE_RIGHT_DOWN':
                mouse_controller.press(Button.right)
            elif cmd_type == 'MOUSE_RIGHT_UP':
                mouse_controller.release(Button.right)
            elif cmd_type == 'MOUSE_MIDDLE_DOWN':
                mouse_controller.press(Button.middle)
            elif cmd_type == 'MOUSE_MIDDLE_UP':
                mouse_controller.release(Button.middle)

    except Exception:
        pass


def handle_touchpad_command(cmd_type, data):
    """处理触控板命令（支持双鼠标宝剑光标模式）"""
    global double_mouse_enabled, sword_cursor_pos
    try:
        if double_mouse_enabled:
            log(f'[双鼠标] 收到 TOUCHPAD 命令: {cmd_type}, sword_pos={sword_cursor_pos}')

        if double_mouse_enabled:
            # ============ 双鼠标宝剑光标模式 ============
            if cmd_type == 'TOUCHPAD_MOVE':
                parts = data.split(',')
                if len(parts) == 2:
                    dx, dy = int(parts[0]), int(parts[1])
                    sword_cursor_pos = (
                        sword_cursor_pos[0] + dx,
                        sword_cursor_pos[1] + dy
                    )
                    if gui_callbacks and 'on_sword_move' in gui_callbacks:
                        gui_callbacks['on_sword_move'](sword_cursor_pos)

            elif cmd_type == 'TOUCHPAD_SCROLL':
                parts = data.split(',')
                if len(parts) == 2:
                    mouse_controller.position = sword_cursor_pos
                    mouse_controller.scroll(int(parts[0]), int(parts[1]))

            elif cmd_type == 'TOUCHPAD_CLICK':
                log(f'[双鼠标] TOUCHPAD_CLICK -> _sword_click at {sword_cursor_pos}')
                _sword_click(Button.left, 1)

            elif cmd_type == 'TOUCHPAD_DOUBLE_CLICK':
                log(f'[双鼠标] TOUCHPAD_DOUBLE_CLICK -> _sword_click x2')
                _sword_click(Button.left, 2)

            elif cmd_type == 'TOUCHPAD_RIGHT_DOWN':
                log(f'[双鼠标] TOUCHPAD_RIGHT_DOWN -> _sword_press RIGHT')
                _sword_press(Button.right)

            elif cmd_type == 'TOUCHPAD_RIGHT_UP':
                log(f'[双鼠标] TOUCHPAD_RIGHT_UP -> _sword_release RIGHT')
                _sword_release(Button.right)

        else:
            # ============ 原有模式（单鼠标） ============
            if cmd_type == 'TOUCHPAD_MOVE':
                parts = data.split(',')
                if len(parts) == 2:
                    mouse_controller.move(int(parts[0]), int(parts[1]))

            elif cmd_type == 'TOUCHPAD_SCROLL':
                parts = data.split(',')
                if len(parts) == 2:
                    mouse_controller.scroll(int(parts[0]), int(parts[1]))

            elif cmd_type == 'TOUCHPAD_CLICK':
                mouse_controller.click(Button.left, 1)
            elif cmd_type == 'TOUCHPAD_DOUBLE_CLICK':
                mouse_controller.click(Button.left, 2)
            elif cmd_type == 'TOUCHPAD_RIGHT_DOWN':
                mouse_controller.press(Button.right)
            elif cmd_type == 'TOUCHPAD_RIGHT_UP':
                mouse_controller.release(Button.right)

    except Exception:
        pass


def handle_keyboard_command(cmd_type, data):
    """处理键盘命令"""
    try:
        key = KEY_MAP.get(data, data)
        if cmd_type == 'KEY_PRESS':
            keyboard_controller.press(key)
            keyboard_controller.release(key)
        elif cmd_type == 'KEY_DOWN':
            keyboard_controller.press(key)
        elif cmd_type == 'KEY_UP':
            keyboard_controller.release(key)
    except Exception:
        pass


def handle_shutdown_command(cmd_type, data):
    """处理远程关机命令
    data: 'now' 立即关机, 'delay:<秒数>' 延时关机
    使用 Windows shutdown 命令，延时关机可用 'shutdown /a' 取消
    """
    try:
        if data == 'now':
            os.system('shutdown /s /t 0 /f')
            print('[SHUTDOWN] 收到立即关机命令，正在关机...')
        elif data.startswith('delay:'):
            seconds = int(data.split(':')[1])
            if seconds < 0:
                seconds = 0
            os.system(f'shutdown /s /t {seconds} /f')
            print(f'[SHUTDOWN] 收到延时关机命令，{seconds} 秒后关机')
    except Exception as e:
        print(f'[SHUTDOWN] 关机命令执行失败: {e}')


def handle_reboot_command(cmd_type, data):
    """处理远程重启命令
    data: 'now' 立即重启, 'delay:<秒数>' 延时重启
    使用 Windows shutdown 命令，延时重启可用 'shutdown /a' 取消
    """
    try:
        if data == 'now':
            os.system('shutdown /r /t 0 /f')
            print('[REBOOT] 收到立即重启命令，正在重启...')
        elif data.startswith('delay:'):
            seconds = int(data.split(':')[1])
            if seconds < 0:
                seconds = 0
            os.system(f'shutdown /r /t {seconds} /f')
            print(f'[REBOOT] 收到延时重启命令，{seconds} 秒后重启')
    except Exception as e:
        print(f'[REBOOT] 重启命令执行失败: {e}')


def handle_gamepad_command(cmd_type, data):
    """处理游戏手柄命令"""
    try:
        if cmd_type == 'GAMEPAD_DOWN':
            key = GAMEPAD_KEY_MAP.get(data, data)
            keyboard_controller.press(key)
        elif cmd_type == 'GAMEPAD_UP':
            key = GAMEPAD_KEY_MAP.get(data, data)
            keyboard_controller.release(key)
        elif cmd_type == 'GAMEPAD_LEFT_STICK':
            parts = data.split(',')
            if len(parts) == 2:
                dx = int(parts[0]) * 0.5
                dy = int(parts[1]) * 0.5
                if abs(dx) > 2 or abs(dy) > 2:
                    mouse_controller.move(dx, dy)
        elif cmd_type == 'GAMEPAD_RIGHT_STICK':
            parts = data.split(',')
            if len(parts) == 2:
                dy = int(parts[1]) * 0.2
                if abs(dy) > 2:
                    mouse_controller.scroll(0, dy)
    except Exception:
        pass


async def heartbeat(websocket, last_msg_time):
    """心跳检测任务"""
    try:
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            current_time = time.time()
            timeout_seconds = IDLE_TIMEOUT_MINUTES * 60
            if current_time - last_msg_time[0] > timeout_seconds:
                await websocket.close()
                break
            try:
                await websocket.ping()
            except Exception:
                break
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


async def handle_connection(websocket):
    """处理WebSocket连接"""
    global connected_clients, pair_code, current_conn_is_bound, current_conn_code
    client_addr = websocket.remote_address
    client_ip = client_addr[0] if client_addr else '未知'
    is_bound = False
    received_code = ''
    auth_kind = ''  # bound: 绑定码 / pair: 动态码 / ticket: 扫码票据 / session: 扫码会话 / device: 已绑定设备令牌

    # 连接码验证：等待客户端发送配对码
    try:
        # 设置5秒超时等待配对码
        auth_message = await asyncio.wait_for(websocket.recv(), timeout=5)
        
        if not auth_message.startswith('PAIR|'):
            await websocket.send('AUTH_FAIL|连接码格式错误')
            await websocket.close()
            return
        
        received_code = auth_message[5:]  # 去掉 'PAIR|' 前缀
        now = time.time()

        # 校验顺序：1.扫码会话（断线重连） 2.扫码票据 3.已绑定设备令牌 4.绑定用户码（固定） 5.动态连接码（一次性）
        if received_code in sessions and sessions[received_code] > now:
            auth_kind = 'session'
        elif received_code in tickets and tickets[received_code] > now:
            auth_kind = 'ticket'
        elif received_code.startswith('dt_') and find_binding_by_token(received_code[3:]):
            auth_kind = 'device'
        elif any(u['code'] == received_code for u in bound_users):
            auth_kind = 'bound'
        elif received_code == pair_code:
            auth_kind = 'pair'
        else:
            # 区分失败原因，便于客户端给出准确提示
            if received_code.startswith('dt_'):
                reason = '绑定已失效，请重新扫码绑定'
            elif received_code in dead_tickets or received_code in tickets:
                reason = '二维码已过期或已失效，请刷新服务端二维码'
                if connected_clients >= 1:
                    # 已消费/过期的旧码 + 已有设备连接：直接点明占用原因
                    reason = '二维码已失效，且已有设备连接，请先断开当前设备后刷新二维码'
            elif received_code in sessions:
                reason = f'会话已失效（有效期 {SESSION_TTL_MINUTES} 分钟），请重新扫码'
            else:
                reason = '连接码错误，电脑端未保存该连接码'
            await websocket.send(f'AUTH_FAIL|{reason}')
            print(f'[配对] 客户端 {client_ip} 鉴权失败: {reason}')
            await websocket.close()
            return

        # 仅允许1台设备；已连满时不消费票据，用户断开后仍可扫同一张码
        if connected_clients >= 1:
            await websocket.send('AUTH_FAIL|已有设备连接，请稍后再试')
            await websocket.close()
            print(f'[配对] 客户端 {client_ip} 被拒绝：已有设备连接')
            # 有人扫了旧二维码：在服务端给出明确提示（不静默失败）
            if auth_kind == 'ticket' and gui_callbacks and 'on_qr_busy' in gui_callbacks:
                try:
                    gui_callbacks['on_qr_busy'](client_ip)
                except Exception as exc:
                    print(f'[扫码] 提示扫码被拒失败: {exc}')
            return

        # 鉴权通过：票据单次消费、会话续期、动态码轮换
        if auth_kind == 'ticket':
            tickets.pop(received_code, None)
            dead_tickets[received_code] = now
            session_token = new_session()
            is_bound = True   # 扫码连接不提供"绑定当前连接"入口
            print(f'[扫码] 票据已消费: {received_code[:8]}**** (客户端 {client_ip})')
            print(f'[配对] 客户端 {client_ip} 通过扫码配对成功')
        elif auth_kind == 'session':
            sessions[received_code] = now + SESSION_TTL
            session_token = received_code
            is_bound = True
            print(f'[配对] 客户端 {client_ip} 通过扫码会话重连成功')
        elif auth_kind == 'device':
            # 已绑定设备：用长效 device_token 免码直连
            binding = find_binding_by_token(received_code[3:])
            if binding:
                binding['last_ip'] = client_ip
                binding['last_seen'] = int(now)
                save_bindings()
            session_token = new_session()
            is_bound = True
            print(f'[配对] 客户端 {client_ip} 通过已绑定设备令牌连接成功')
        elif auth_kind == 'bound':
            session_token = new_session()
            is_bound = True
            print(f'[配对] 客户端 {client_ip} 通过绑定码配对成功')
        else:
            session_token = new_session()
            # 动态码连接成功后刷新（防止重复使用）
            generate_pair_code()
            print(f'[配对] 客户端 {client_ip} 配对成功')

        auth_ok = f'AUTH_OK|配对成功|session={session_token}'
        if auth_kind == 'device':
            auth_ok += '|bnd=1'
        await websocket.send(auth_ok)

        # 扫码连接成功：票据已消费，自动关闭二维码弹窗（弹窗/托盘唤起共用同一实例）
        if auth_kind == 'ticket' and gui_callbacks and 'on_scan_connected' in gui_callbacks:
            try:
                gui_callbacks['on_scan_connected']()
            except Exception as exc:
                print(f'[扫码] 关闭二维码弹窗失败: {exc}')

    except asyncio.TimeoutError:
        await websocket.send('AUTH_FAIL|配对超时')
        await websocket.close()
        print(f'[配对] 客户端 {client_ip} 配对超时')
        return
    except websockets.exceptions.ConnectionClosed:
        print(f'[配对] 客户端 {client_ip} 连接中断')
        return

    connected_clients += 1
    current_conn_is_bound = is_bound
    # 扫码/会话连接不展示一次性凭据，避免被误当作可绑定的连接码
    current_conn_code = received_code if auth_kind in ('bound', 'pair') else ''

    if gui_callbacks:
        gui_callbacks['on_client_connect'](client_ip, connected_clients, is_bound, current_conn_code)

    last_msg_time = [time.time()]
    heartbeat_task = None

    try:
        heartbeat_task = asyncio.create_task(heartbeat(websocket, last_msg_time))

        async for message in websocket:
            last_msg_time[0] = time.time()

            if message == 'PING':
                await websocket.send('PONG')
                continue

            cmd_type, data = parse_command(message)
            if cmd_type is None:
                continue

            if cmd_type.startswith('MOUSE_'):
                handle_mouse_command(cmd_type, data)
            elif cmd_type.startswith('TOUCHPAD_'):
                handle_touchpad_command(cmd_type, data)
            elif cmd_type.startswith('KEY_'):
                handle_keyboard_command(cmd_type, data)
            elif cmd_type.startswith('GAMEPAD_'):
                handle_gamepad_command(cmd_type, data)
            elif cmd_type == 'TRANSFORM_SHOW':
                log(f'[变身] 收到TRANSFORM_SHOW指令')
                log(f'[变身] gui_callbacks: {gui_callbacks}')
                log(f'[变身] on_show_transform_image in gui_callbacks: {gui_callbacks and "on_show_transform_image" in gui_callbacks}')
                if gui_callbacks and 'on_show_transform_image' in gui_callbacks:
                    log('[变身] 调用on_show_transform_image回调')
                    gui_callbacks['on_show_transform_image']()
                else:
                    log('[变身] gui_callbacks为空或缺少on_show_transform_image回调')
            elif cmd_type == 'SHUTDOWN':
                handle_shutdown_command(cmd_type, data)
            elif cmd_type == 'REBOOT':
                handle_reboot_command(cmd_type, data)
            elif cmd_type == 'BIND_REQ':
                # 绑定请求：仅在已鉴权的同一条连接上处理，回复 BIND_OK/BIND_FAIL
                try:
                    reply = handle_bind_request(data, client_ip)
                    await websocket.send(reply)
                except Exception as exc:
                    log(f'[绑定] 处理失败: {exc}')
                    try:
                        await websocket.send('BIND_FAIL|绑定处理失败')
                    except Exception:
                        break
                continue
            elif cmd_type == 'BIND_CHECK':
                # 只读查询：手机端「仅本机」记录连接成功后确认电脑端是否已有免码记录
                try:
                    await websocket.send(handle_bind_check(data))
                except Exception as exc:
                    log(f'[绑定查询] 处理失败: {exc}')
                    try:
                        await websocket.send('BIND_CHECK_NO|查询失败')
                    except Exception:
                        break
                continue
            elif cmd_type == 'BIND_ASK':
                # 手动保存记录：需要在电脑端弹窗确认，60 秒超时视为拒绝
                try:
                    reply = await handle_bind_ask(data, client_ip)
                    await websocket.send(reply)
                except Exception as exc:
                    log(f'[绑定确认] 处理失败: {exc}')
                    try:
                        await websocket.send('BIND_ASK_NO|绑定确认处理失败')
                    except Exception:
                        break
                continue

            try:
                await websocket.send(f"OK|{cmd_type}")
            except Exception:
                break

    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception:
        pass
    finally:
        if heartbeat_task:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        connected_clients -= 1
        if connected_clients == 0:
            current_conn_is_bound = False
            current_conn_code = ''
        if gui_callbacks:
            gui_callbacks['on_client_disconnect'](connected_clients)


async def run_server(ip, port):
    """启动WebSocket服务器"""
    global ws_server, ws_loop
    ws_loop = asyncio.get_running_loop()
    ws_server = await websockets.serve(
        handle_connection, ip, port,
        ping_interval=HEARTBEAT_INTERVAL,
        ping_timeout=IDLE_TIMEOUT_MINUTES * 60
    )
    await ws_server.wait_closed()


def server_thread_func(ip, port):
    """服务器线程函数"""
    global server_running, ws_server, ws_loop
    try:
        asyncio.run(run_server(ip, port))
    except Exception:
        pass
    finally:
        server_running = False
        ws_server = None
        ws_loop = None
        if gui_callbacks:
            gui_callbacks['on_server_stopped']()


class SwordCursorOverlay:
    """宝剑光标悬浮窗口（双鼠标模式的"分裂鼠标"视觉层）"""

    TRANSPARENT_COLOR = 'magenta'  # 用品红色做透明色标记（Windows 特有）
    SWORD_TIP_SEARCH_CORNERS = ['top', 'right', 'bottom', 'left']  # 扫描顺序

    def __init__(self, root, line_color=(0, 0, 0)):
        self.root = root
        self.window = None
        self.canvas = None
        self.photo = None  # 保持 ImageTk 引用，防止 GC
        self.sword_img = None  # PIL Image
        self.tip_offset = (0, 0)  # 剑尖相对于图片左上的像素偏移
        self.img_w = 0
        self.img_h = 0
        self.line_color = line_color  # 线条颜色 (R, G, B)
        self._build()

    def _load_and_prepare(self):
        """加载宝剑图片 → 白色转透明 → 旋转 +45° → 缩放 → 找剑尖"""
        import math
        # 用 _resource_path 查找（兼容 PyInstaller 打包和开发模式）
        sword_path = _resource_path('宝剑1.jpg')
        if not os.path.exists(sword_path):
            sword_path = _resource_path('宝剑1.png')
        if not os.path.exists(sword_path):
            raise FileNotFoundError(t('宝剑图片不存在: 请将 宝剑1.jpg 放入 exe 同级目录'))

        try:
            from PIL import Image
        except ImportError:
            raise ImportError(t('Pillow 未安装，请 pip install Pillow'))

        # 加载并转 RGBA
        img = Image.open(sword_path).convert('RGBA')

        # 白色/近白色 → 完全透明 (alpha=0)
        # 线条 → 指定颜色 (alpha=255)
        # 不用 magenta 做像素颜色！ImageTk 会直接用 RGBA alpha 通道控制透明
        lc = self.line_color
        datas = img.getdata()
        new_data = []
        for item in datas:
            if item[0] > 240 and item[1] > 240 and item[2] > 240:
                new_data.append((0, 0, 0, 0))      # 完全透明
            else:
                new_data.append((lc[0], lc[1], lc[2], 255))  # 指定颜色
        img.putdata(new_data)

        # 旋转 +45°（PIL rotate 是逆时针，+45° = 逆时针 45°）
        try:
            resample = Image.Resampling.BICUBIC
        except AttributeError:
            resample = Image.BICUBIC
        rotated = img.rotate(45, expand=True, resample=resample)

        # ⚠️ 关键：旋转+缩放后 BICUBIC 插值会产生半透明混合色，
        # 这些混合色不是纯 magenta，transparentcolor 不会把它们变透明，
        # 就会在屏幕上显示成玫红色/灰色的毛刺。必须做后处理清理。
        rotated = self._cleanup_pixels(rotated)

        # 缩放到合理大小（旋转后可能太大）
        target_height = 120  # 宝剑在屏幕上显示约 120px 高
        ratio = target_height / rotated.height
        new_size = (int(rotated.width * ratio), int(rotated.height * ratio))
        rotated = rotated.resize(new_size, resample)

        # 缩放后可能又有插值问题，再清理一次
        rotated = self._cleanup_pixels(rotated)

        # 扫描四个角落，找到剑尖（第一个非透明像素）
        self.tip_offset = self._find_tip_pixel(rotated)

        self.sword_img = rotated
        self.img_w, self.img_h = rotated.size
        log(f'[宝剑光标] 图片加载完成: {self.img_w}x{self.img_h}, 剑尖偏移: {self.tip_offset}')

    def _cleanup_pixels(self, img):
        """清理旋转/缩放后 BICUBIC 插值产生的半透明混合像素

        用 RGBA alpha 通道控制透明，不依赖 transparentcolor。
        alpha < 30 → 完全透明 (0,0,0,0)  — 阈值 30，保护细线条不被冲淡
        alpha >= 30 → 指定线条颜色 + alpha=255
        """
        lc = self.line_color
        pixels = img.load()
        w, h = img.size
        for y in range(h):
            for x in range(w):
                r, g, b, a = pixels[x, y]
                if a < 30:
                    pixels[x, y] = (0, 0, 0, 0)           # 完全透明
                else:
                    pixels[x, y] = (lc[0], lc[1], lc[2], 255)  # 指定颜色
        return img

    def _find_tip_pixel(self, img):
        """从四个角落往里扫描，找到第一个非透明像素作为剑尖

        原始剑是竖直向上，旋转 +45° 后剑尖会在某个角附近。
        依次扫描 top→right→bottom→left 四个方向。
        """
        pixels = img.load()
        w, h = img.size
        found_points = []

        # 从顶部往下扫
        for y in range(h):
            for x in range(w):
                if pixels[x, y][3] > 128:
                    found_points.append((x, y, 'top'))
                    break
            if found_points:
                break

        # 从右边往左扫
        if not found_points:
            for x in range(w - 1, -1, -1):
                for y in range(h):
                    if pixels[x, y][3] > 128:
                        found_points.append((x, y, 'right'))
                        break
                if found_points:
                    break

        # 从底部往上扫
        if not found_points:
            for y in range(h - 1, -1, -1):
                for x in range(w):
                    if pixels[x, y][3] > 128:
                        found_points.append((x, y, 'bottom'))
                        break
                if found_points:
                    break

        # 从左边往右扫
        if not found_points:
            for x in range(w):
                for y in range(h):
                    if pixels[x, y][3] > 128:
                        found_points.append((x, y, 'left'))
                        break
                if found_points:
                    break

        if found_points:
            return (found_points[0][0], found_points[0][1])
        return (0, 0)  # fallback

    def _build(self):
        """创建透明 Toplevel 窗口并绘制宝剑"""
        from PIL import ImageTk

        self._load_and_prepare()

        self.window = tk.Toplevel(self.root)
        self.window.title('SwordCursor')
        self.window.overrideredirect(True)       # 去掉标题栏
        self.window.attributes('-topmost', True)  # 始终置顶
        # Windows 特有：设置透明色（用 Canvas + PhotoImage 的 mask 也能实现，但 transparentcolor 最简单）
        try:
            self.window.attributes('-transparentcolor', self.TRANSPARENT_COLOR)
        except tk.TclError:
            pass  # 非 Windows 平台可能不支持

        # 窗口尺寸 = 宝剑图片尺寸
        self.window.geometry(f'{self.img_w}x{self.img_h}+-10000+-10000')  # 初始移出屏幕

        self.canvas = tk.Canvas(
            self.window,
            width=self.img_w, height=self.img_h,
            bg=self.TRANSPARENT_COLOR,
            highlightthickness=0, bd=0
        )
        self.canvas.pack()

        # 绘制宝剑图片（ImageTk.PhotoImage 必须持有引用）
        self.photo = ImageTk.PhotoImage(self.sword_img)
        self.canvas.create_image(0, 0, anchor='nw', image=self.photo)

        # ⚠️ 关键：给窗口加 WS_EX_TRANSPARENT，让鼠标事件穿透到下面的窗口
        # 否则 SetCursorPos+SendInput 的点击会被这个透明窗口拦截！
        try:
            import ctypes as _ct
            hwnd = self.window.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080  # 也加上，让它不出现在任务栏/Alt+Tab
            ex_style = _ct.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            _ct.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE,
                ex_style | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
            )
            log(f'[宝剑光标] 已设置点击穿透 (WS_EX_TRANSPARENT+WS_EX_TOOLWINDOW), HWND={hwnd}, style={hex(ex_style | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)}')
        except Exception as _e:
            log(f'[宝剑光标] 设置点击穿透失败: {_e}')

        self.window.withdraw()  # 初始隐藏

    def move_to(self, x, y):
        """把剑尖热点移到屏幕坐标 (x, y)"""
        if not self.window:
            return
        # 窗口左上 = 目标 - 剑尖偏移
        win_x = x - self.tip_offset[0]
        win_y = y - self.tip_offset[1]
        self.window.geometry(f'+{win_x}+{win_y}')
        self.window.deiconify()  # 确保显示

    def hide(self):
        """点击前临时隐藏（防止窗口拦截 SendInput 点击）"""
        if self.window:
            try:
                self.window.withdraw()
            except Exception:
                pass

    def show(self):
        """点击后恢复显示"""
        if self.window:
            try:
                self.window.deiconify()
            except Exception:
                pass

    def destroy(self):
        """销毁宝剑窗口"""
        if self.window:
            try:
                self.window.destroy()
            except Exception:
                pass
            self.window = None
            self.canvas = None
            self.photo = None
            self.sword_img = None

    def reload_color(self, line_color):
        """切换线条颜色：重新加载图片 → 重绘 Canvas（不重建窗口）"""
        from PIL import ImageTk
        self.line_color = line_color
        self._load_and_prepare()  # 用新颜色重新处理图片
        if self.canvas and self.window:
            # 重绘 Canvas
            self.canvas.delete('all')
            self.photo = ImageTk.PhotoImage(self.sword_img)
            self.canvas.create_image(0, 0, anchor='nw', image=self.photo)
            # 如果宝剑当前是显示状态，还需要重新定位窗口（尺寸可能变了）
            if self.window.state() != 'withdrawn':
                self.window.geometry(f'{self.img_w}x{self.img_h}')


class UserManagerWindow:
    """绑定用户管理窗口：列表可点击填充，保存按名称判断新增/覆盖"""

    def __init__(self, master, save_callback, prefill_code='', prefill_name='', on_saved=None):
        self.save_callback = save_callback
        self.on_saved = on_saved
        self.window = tk.Toplevel(master)
        self.window.title(t("绑定用户管理"))
        self.window.geometry("380x480")
        self.window.resizable(False, False)
        self.window.configure(bg='#f0f0f0')
        self.window.transient(master)
        self.window.grab_set()

        self._build_ui()
        # 预填名称/连接码（"保存当前连接" 或 手机免码连接自动确认）
        if prefill_name:
            self.name_entry.insert(0, prefill_name)
        if prefill_code:
            self.code_entry.insert(0, prefill_code)
            self.name_entry.focus_set()
        self._refresh_list()

    def _build_ui(self):
        # 列表区
        list_frame = tk.Frame(self.window, bg='#f0f0f0')
        list_frame.pack(fill='both', expand=True, padx=15, pady=(15, 5))

        tk.Label(list_frame, text=t("已绑定用户"), font=('微软雅黑', 11, 'bold'),
                 fg='#2c3e50', bg='#f0f0f0').pack(anchor='w')

        # 表头
        header = tk.Frame(list_frame, bg='#ecf0f1')
        header.pack(fill='x', pady=(6, 0))
        tk.Label(header, text=t("名称"), font=('微软雅黑', 9, 'bold'), fg='#7f8c8d',
                 bg='#ecf0f1', width=14, anchor='w').pack(side='left', padx=(8, 0))
        tk.Label(header, text=t("连接码"), font=('微软雅黑', 9, 'bold'), fg='#7f8c8d',
                 bg='#ecf0f1', width=8, anchor='w').pack(side='left')
        tk.Label(header, text=t("操作"), font=('微软雅黑', 9, 'bold'), fg='#7f8c8d',
                 bg='#ecf0f1', width=6, anchor='center').pack(side='right', padx=(0, 8))

        # 可滚动列表
        list_container = tk.Frame(list_frame, bg='white')
        list_container.pack(fill='both', expand=True, pady=(4, 0))

        self.list_canvas = tk.Canvas(list_container, bg='white', highlightthickness=0, height=180)
        list_scrollbar = ttk.Scrollbar(list_container, orient='vertical', command=self.list_canvas.yview)
        self.list_inner = tk.Frame(self.list_canvas, bg='white')

        self.list_inner.bind(
            '<Configure>',
            lambda e: self.list_canvas.configure(scrollregion=self.list_canvas.bbox('all'))
        )
        self.list_canvas.create_window((0, 0), window=self.list_inner, anchor='nw')
        self.list_canvas.configure(yscrollcommand=list_scrollbar.set)

        self.list_canvas.pack(side='left', fill='both', expand=True)
        list_scrollbar.pack(side='right', fill='y')

        # 表单区
        form_frame = tk.Frame(self.window, bg='#f0f0f0')
        form_frame.pack(fill='x', padx=15, pady=(10, 5))

        tk.Label(form_frame, text=t("用户信息"), font=('微软雅黑', 11, 'bold'),
                 fg='#2c3e50', bg='#f0f0f0').pack(anchor='w')

        name_row = tk.Frame(form_frame, bg='#f0f0f0')
        name_row.pack(fill='x', pady=(8, 4))
        tk.Label(name_row, text=t("名称："), font=('微软雅黑', 10), fg='#7f8c8d',
                 bg='#f0f0f0', width=7, anchor='w').pack(side='left')
        self.name_entry = tk.Entry(name_row, font=('微软雅黑', 11), width=24)
        self.name_entry.pack(side='left', fill='x', expand=True)

        code_row = tk.Frame(form_frame, bg='#f0f0f0')
        code_row.pack(fill='x', pady=4)
        tk.Label(code_row, text=t("连接码："), font=('微软雅黑', 10), fg='#7f8c8d',
                 bg='#f0f0f0', width=7, anchor='w').pack(side='left')
        self.code_entry = tk.Entry(code_row, font=('Consolas', 13, 'bold'), width=8)
        self.code_entry.pack(side='left')
        self.gen_btn = tk.Button(
            code_row, text=t("🎲 随机"), font=('微软雅黑', 9),
            fg='#3498db', bg='white', relief='flat', cursor='hand2',
            command=self._gen_random_code
        )
        self.gen_btn.pack(side='left', padx=(6, 0))

        # 按钮区
        btn_frame = tk.Frame(self.window, bg='#f0f0f0')
        btn_frame.pack(fill='x', padx=15, pady=(5, 15))

        self.new_btn = tk.Button(
            btn_frame, text=t("新建"), font=('微软雅黑', 10),
            fg='#7f8c8d', bg='white', relief='solid', bd=1, cursor='hand2',
            command=self._clear_form
        )
        self.new_btn.pack(side='left', ipadx=15)

        self.save_btn = tk.Button(
            btn_frame, text=t("保存"), font=('微软雅黑', 10, 'bold'),
            fg='white', bg='#27ae60', relief='flat', cursor='hand2',
            command=self._save
        )
        self.save_btn.pack(side='right', ipadx=20)

    def _gen_random_code(self):
        """生成不重复的4位随机连接码"""
        global bound_users
        existing = {u['code'] for u in bound_users}
        for _ in range(100):
            code = ''.join([str(random.randint(0, 9)) for _ in range(PAIR_CODE_LENGTH)])
            if code not in existing:
                self.code_entry.delete(0, tk.END)
                self.code_entry.insert(0, code)
                return
        self.code_entry.delete(0, tk.END)
        self.code_entry.insert(0, '0000')

    def _clear_form(self):
        """清空表单"""
        self.name_entry.delete(0, tk.END)
        self.code_entry.delete(0, tk.END)

    def _fill_form(self, name, code):
        """点击列表项时填充表单"""
        self.name_entry.delete(0, tk.END)
        self.name_entry.insert(0, name)
        self.code_entry.delete(0, tk.END)
        self.code_entry.insert(0, code)

    def _refresh_list(self):
        """刷新用户列表"""
        global bound_users
        for w in self.list_inner.winfo_children():
            w.destroy()

        if not bound_users:
            tk.Label(self.list_inner, text=t("暂无绑定用户"), font=('微软雅黑', 10),
                     fg='#bdc3c7', bg='white').pack(pady=20)
            return

        for idx, user in enumerate(bound_users):
            row = tk.Frame(self.list_inner, bg='white')
            row.pack(fill='x', padx=4, pady=2)
            row.bind('<Button-1>', lambda e, n=user['name'], c=user['code']: self._fill_form(n, c))

            name_lbl = tk.Label(row, text=user['name'], font=('微软雅黑', 10),
                                fg='#2c3e50', bg='white', width=14, anchor='w', cursor='hand2')
            name_lbl.pack(side='left', padx=(4, 0))
            name_lbl.bind('<Button-1>', lambda e, n=user['name'], c=user['code']: self._fill_form(n, c))

            code_lbl = tk.Label(row, text=user['code'], font=('Consolas', 12, 'bold'),
                                fg='#e74c3c', bg='white', width=8, anchor='w', cursor='hand2')
            code_lbl.pack(side='left')
            code_lbl.bind('<Button-1>', lambda e, n=user['name'], c=user['code']: self._fill_form(n, c))

            del_btn = tk.Button(
                row, text=t("删除"), font=('微软雅黑', 9),
                fg='#e74c3c', bg='white', relief='flat', cursor='hand2',
                command=lambda i=idx: self._delete_user(i)
            )
            del_btn.pack(side='right', padx=(0, 4))

    def _delete_user(self, index):
        """删除指定用户"""
        global bound_users
        if messagebox.askyesno(t("确认删除"), t("确定删除用户「{name}」吗？", name=bound_users[index]['name'])):
            del bound_users[index]
            self._refresh_list()
            self.save_callback()

    def _save(self):
        """保存：名称不存在则新增并提示成功；存在则确认覆盖，选是覆盖并关闭"""
        global bound_users
        name = self.name_entry.get().strip()
        code = self.code_entry.get().strip()

        if not name:
            messagebox.showwarning(t("提示"), t("请输入名称"), parent=self.window)
            return
        if not code or len(code) != 4 or not code.isdigit():
            messagebox.showwarning(t("提示"), t("连接码需为4位数字"), parent=self.window)
            return

        # 检查连接码是否与其他用户重复
        for u in bound_users:
            if u['code'] == code and u['name'] != name:
                messagebox.showwarning(t("提示"), t("连接码 {code} 已被用户「{user}」使用，请更换", code=code, user=u['name']),
                                       parent=self.window)
                return

        # 按名称查重
        existing_idx = None
        for i, u in enumerate(bound_users):
            if u['name'] == name:
                existing_idx = i
                break

        is_overwrite = existing_idx is not None
        if is_overwrite:
            # 选「否」留在当前窗口，不改动已有记录
            if not messagebox.askyesno(t("确认覆盖"), t("用户「{name}」已存在，是否覆盖其连接码？", name=name),
                                       parent=self.window):
                return
            bound_users[existing_idx]['code'] = code
        else:
            bound_users.append({'name': name, 'code': code})

        self._refresh_list()
        self.save_callback()

        if self.on_saved:
            try:
                self.on_saved(name, code)
            except Exception as e:
                log(f'[绑定用户管理] 保存回调失败: {e}')

        # 新建记录：确认提示后关闭；覆盖：直接关闭
        if not is_overwrite and self.on_saved is None:
            messagebox.showinfo(t("保存成功"), t("用户「{name}」已保存。", name=name), parent=self.window)

        try:
            self.window.destroy()
        except Exception:
            pass


class BindingsWindow:
    """已绑定设备管理窗口：查看/删除扫码绑定的手机，控制是否允许扫码绑定"""

    def __init__(self, master):
        self.window = tk.Toplevel(master)
        self.window.title(t("已绑定设备"))
        self.window.geometry("420x460")
        self.window.resizable(False, False)
        self.window.configure(bg='#f0f0f0')
        self.window.transient(master)
        self.window.grab_set()

        self._build_ui()
        self._refresh_list()

    def _build_ui(self):
        list_frame = tk.Frame(self.window, bg='#f0f0f0')
        list_frame.pack(fill='both', expand=True, padx=15, pady=(15, 5))

        tk.Label(list_frame, text=t("已绑定设备（扫码绑定）"), font=('微软雅黑', 11, 'bold'),
                 fg='#2c3e50', bg='#f0f0f0').pack(anchor='w')
        tk.Label(list_frame, text=t("删除后该手机需要重新扫码绑定，无法再用绑定免码连接"),
                 font=('微软雅黑', 9), fg='#95a5a6', bg='#f0f0f0').pack(anchor='w', pady=(2, 4))

        header = tk.Frame(list_frame, bg='#ecf0f1')
        header.pack(fill='x', pady=(4, 0))
        tk.Label(header, text=t("设备"), font=('微软雅黑', 9, 'bold'), fg='#7f8c8d',
                 bg='#ecf0f1', width=16, anchor='w').pack(side='left', padx=(8, 0))
        tk.Label(header, text=t("平台"), font=('微软雅黑', 9, 'bold'), fg='#7f8c8d',
                 bg='#ecf0f1', width=8, anchor='w').pack(side='left')
        tk.Label(header, text=t("操作"), font=('微软雅黑', 9, 'bold'), fg='#7f8c8d',
                 bg='#ecf0f1', width=6, anchor='center').pack(side='right', padx=(0, 8))

        list_container = tk.Frame(list_frame, bg='white')
        list_container.pack(fill='both', expand=True, pady=(4, 0))

        self.list_canvas = tk.Canvas(list_container, bg='white', highlightthickness=0)
        list_scrollbar = ttk.Scrollbar(list_container, orient='vertical', command=self.list_canvas.yview)
        self.list_inner = tk.Frame(self.list_canvas, bg='white')
        self.list_inner.bind(
            '<Configure>',
            lambda e: self.list_canvas.configure(scrollregion=self.list_canvas.bbox('all'))
        )
        self.list_canvas.create_window((0, 0), window=self.list_inner, anchor='nw')
        self.list_canvas.configure(yscrollcommand=list_scrollbar.set)
        self.list_canvas.pack(side='left', fill='both', expand=True)
        list_scrollbar.pack(side='right', fill='y')

        bottom = tk.Frame(self.window, bg='#f0f0f0')
        bottom.pack(fill='x', padx=15, pady=(8, 12))

        self.allow_var = tk.BooleanVar(value=allow_scan_bind)
        tk.Checkbutton(
            bottom, text=t("允许扫码绑定新设备"), variable=self.allow_var,
            font=('微软雅黑', 10), fg='#2c3e50', bg='#f0f0f0',
            activebackground='#f0f0f0', selectcolor='white',
            command=self._toggle_allow
        ).pack(side='left')

        tk.Button(
            bottom, text=t("关闭"), font=('微软雅黑', 10),
            fg='#7f8c8d', bg='#ecf0f1', relief='flat', cursor='hand2',
            command=self.window.destroy
        ).pack(side='right', ipadx=12, padx=(8, 0))

    def _toggle_allow(self):
        global allow_scan_bind
        allow_scan_bind = bool(self.allow_var.get())
        save_bindings()
        log(f'[绑定] 扫码绑定已{t("开启") if allow_scan_bind else t("关闭")}')

    def _refresh_list(self):
        for widget in self.list_inner.winfo_children():
            widget.destroy()

        if not bindings:
            tk.Label(self.list_inner, text=t("暂无已绑定设备"), font=('微软雅黑', 10),
                     fg='#bdc3c7', bg='white').pack(pady=20)
            return

        platform_names = {'mp': t('小程序'), 'harmony': t('鸿蒙')}
        for idx, item in enumerate(bindings):
            row = tk.Frame(self.list_inner, bg='white')
            row.pack(fill='x', padx=4, pady=2)

            name = item.get('device_name') or t('手机')
            seen = item.get('last_seen') or 0
            try:
                seen_text = datetime.datetime.fromtimestamp(seen).strftime('%m-%d %H:%M') if seen else t('未连接')
            except Exception:
                seen_text = t('未知')
            label = f"{name[:10]}  {seen_text}"
            tk.Label(row, text=label, font=('微软雅黑', 10),
                     fg='#2c3e50', bg='white', width=16, anchor='w').pack(side='left', padx=(4, 0))

            tk.Label(row, text=platform_names.get(item.get('platform'), item.get('platform') or '-'),
                     font=('微软雅黑', 9), fg='#7f8c8d', bg='white', width=8, anchor='w').pack(side='left')

            tk.Button(
                row, text=t("删除"), font=('微软雅黑', 9),
                fg='#e74c3c', bg='white', relief='flat', cursor='hand2',
                command=lambda i=idx: self._delete_binding(i)
            ).pack(side='right', padx=(0, 4))

    def _delete_binding(self, index):
        item = bindings[index]
        name = item.get('device_name') or t('该设备')
        if messagebox.askyesno(t("确认删除"), t("确定解除「{name}」的绑定吗？\n解除后该手机需要重新扫码绑定。", name=name)):
            del bindings[index]
            save_bindings()
            self._refresh_list()
            log(f'[绑定] 已解除绑定: {name}')


class QrConnectWindow:
    """扫码连接二维码窗口（独立弹窗，不影响主窗口布局）"""

    def __init__(self, master):
        self.window = tk.Toplevel(master)
        self.window.title(t("扫码连接"))
        self.window.geometry("380x560")
        self.window.resizable(False, False)
        self.window.configure(bg='white')
        self.window.transient(master)
        self.window.protocol("WM_DELETE_WINDOW", self.close)

        self.photo = None
        self.expire_ts = 0
        self.timer_id = None
        self.busy_until = 0.0

        self._build_ui()
        self._refresh_qr()

    def _build_ui(self):
        tk.Label(self.window, text=t("📱 扫码连接"), font=('微软雅黑', 16, 'bold'),
                 fg='#2c3e50', bg='white').pack(pady=(14, 2))
        tk.Label(self.window, text=t("手机与电脑连接同一 WiFi，打开小程序或鸿蒙应用「扫一扫」"),
                 font=('微软雅黑', 9), fg='#7f8c8d', bg='white', wraplength=330).pack(pady=(0, 6))

        self.qr_label = tk.Label(self.window, bg='white')
        self.qr_label.pack(pady=4)

        addr_row = tk.Frame(self.window, bg='white')
        addr_row.pack(fill='x', padx=30, pady=(8, 0))
        tk.Label(addr_row, text=t("连接地址"), font=('微软雅黑', 10), fg='#95a5a6', bg='white').pack(side='left')
        self.addr_var = tk.StringVar()
        self.addr_cb = ttk.Combobox(addr_row, textvariable=self.addr_var, state='readonly',
                                    width=18, font=('Consolas', 10))
        self.addr_cb.pack(side='right')
        self.addr_cb.bind('<<ComboboxSelected>>', lambda e: self._refresh_qr())

        self.countdown_label = tk.Label(self.window, text="", font=('微软雅黑', 10),
                                        fg='#e67e22', bg='white')
        self.countdown_label.pack(pady=(10, 0))

        self.fallback_label = tk.Label(self.window, text="", font=('Consolas', 10),
                                       fg='#2c3e50', bg='#f7f7f7')
        self.fallback_label.pack(fill='x', padx=30, pady=(6, 0), ipady=4)

        btn_row = tk.Frame(self.window, bg='white')
        btn_row.pack(pady=12)
        tk.Button(btn_row, text=t("🔄 刷新二维码"), font=('微软雅黑', 10), fg='white', bg='#3498db',
                  relief='flat', cursor='hand2', command=self._refresh_qr
                  ).pack(side='left', padx=6, ipadx=8)
        tk.Button(btn_row, text=t("关闭"), font=('微软雅黑', 10), fg='#7f8c8d', bg='#ecf0f1',
                  relief='flat', cursor='hand2', command=self.close
                  ).pack(side='left', padx=6, ipadx=12)

        tk.Label(self.window, text=t("有效期 3 分钟，仅可使用一次；断线会自动重连"),
                 font=('微软雅黑', 9), fg='#bdc3c7', bg='white'
                 ).pack(side='bottom', pady=(0, 12))

    def _reload_addresses(self):
        addrs = get_local_ips()
        self.addr_cb['values'] = addrs
        if self.addr_var.get() not in addrs:
            self.addr_var.set(addrs[0])

    def _refresh_qr(self):
        """生成新票据并重绘二维码"""
        from PIL import Image, ImageTk

        self._reload_addresses()
        ip = self.addr_var.get() or get_local_ip()

        if not server_running:
            self.photo = None
            self.qr_label.config(image='', text=t("服务未启动\n请先在主窗口启动 WiFi 服务"),
                                 font=('微软雅黑', 11), fg='#e74c3c', compound='top')
            self.countdown_label.config(text='')
            self.fallback_label.config(text='')
            self._schedule(1000)
            return

        if not QRCODE_AVAILABLE:
            self.photo = None
            self.qr_label.config(image='', text=t("缺少 qrcode 库\n请执行 pip install qrcode"),
                                 font=('微软雅黑', 11), fg='#e74c3c', compound='top')
            self.countdown_label.config(text='')
            self.fallback_label.config(text='')
            return

        # 1 对 1 策略：已有设备连接时不再生成可扫二维码，避免"能扫但必然失败"
        if connected_clients > 0:
            self.photo = None
            self.expire_ts = 0
            self.qr_label.config(image='', text=t("已有设备连接\n请先在主窗口断开当前设备"),
                                 font=('微软雅黑', 11), fg='#e74c3c', compound='top')
            self.fallback_label.config(text='')
            self.show_busy(t('已有设备连接，无法生成二维码'))
            return

        token, expire_ts = new_ticket()
        self.expire_ts = expire_ts
        payload = build_qr_payload(ip, 8765, token, expire_ts)
        try:
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=10, border=2)
            qr.add_data(payload)
            qr.make(fit=True)
            img = qr.make_image(fill_color='#2c3e50', back_color='white')
            if hasattr(img, 'get_image'):
                img = img.get_image()
            img = img.convert('RGB').resize((230, 230), getattr(Image, 'Resampling', Image).NEAREST)
            self.photo = ImageTk.PhotoImage(img)
            self.qr_label.config(image=self.photo, text='')
        except Exception as e:
            log(f'[二维码] 生成失败: {e}')
            self.photo = None
            self.qr_label.config(image='', text=t("二维码生成失败\n{err}", err=e),
                                 font=('微软雅黑', 10), fg='#e74c3c', compound='top')

        # 纯文本备用信息：扫码失败时可直接手动输入
        self.fallback_label.config(text=t("{ip}:8765    连接码 {code}", ip=ip, code=pair_code))
        self._tick()

    def _tick(self):
        if not self.window.winfo_exists():
            return
        if self.expire_ts <= 0:
            # 未生成有效二维码（如已有设备连接），不做倒计时
            self._schedule(1000)
            return
        remain = int(self.expire_ts - time.time())
        if remain <= 20:
            # 临近过期自动换新码，保证用户随时扫到的都是有效二维码
            self._refresh_qr()
            return
        if time.time() < self.busy_until:
            # 短暂保留"已有设备连接"等提示，避免被倒计时立刻覆盖
            self._schedule(1000)
            return
        self.countdown_label.config(
            text=t("二维码剩余有效时间 {mm}:{ss}", mm="%02d" % (remain // 60), ss="%02d" % (remain % 60)),
            fg='#e67e22')
        self._schedule(1000)

    def show_busy(self, message):
        """在倒计时位置显示临时提示（约 6 秒）"""
        self.busy_until = time.time() + 6
        try:
            self.countdown_label.config(text=message, fg='#e74c3c')
        except Exception:
            pass

    def _schedule(self, ms):
        if self.timer_id:
            try:
                self.window.after_cancel(self.timer_id)
            except Exception:
                pass
        self.timer_id = self.window.after(ms, self._tick)

    def close(self):
        if self.timer_id:
            try:
                self.window.after_cancel(self.timer_id)
            except Exception:
                pass
            self.timer_id = None
        try:
            self.window.destroy()
        except Exception:
            pass


class TPadServerGUI:
    """TPad Server GUI界面"""

    def __init__(self):
        # 先确定界面语言（配置文件优先，其次系统语言），再创建窗口
        init_language()
        self.root = tk.Tk()
        self.root.title(t("百变控制器 服务端"))
        self.root.geometry("500x780")
        self.root.resizable(False, False)
        self.root.configure(bg='#f0f0f0')

        # 窗口居中
        self.root.update_idletasks()
        x = (self.root.winfo_screenwidth() - 500) // 2
        y = (self.root.winfo_screenheight() - 750) // 2
        self.root.geometry(f"500x750+{x}+{y}")

        # 关闭窗口时清理
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        # 设置全局回调
        global gui_callbacks
        gui_callbacks = {
            'on_client_connect': self.on_client_connect,
            'on_client_disconnect': self.on_client_disconnect,
            'on_server_stopped': self.on_server_stopped,
            'on_show_transform_image': self.on_show_transform_image,
            'on_image_uploaded': self.on_image_uploaded,
            'on_pair_code_update': self.on_pair_code_update,
            'on_sword_move': self.on_sword_move,
            'on_scan_connected': self.on_scan_connected,
            'on_qr_busy': self.on_qr_busy,
            'on_bind_ask': self.on_bind_ask
        }

        self.ble_peripheral = None
        self.ble_advertising = False
        self.tray_icon = None  # 系统托盘图标
        self.qr_window = None  # 扫码连接弹窗
        self.qr_entry_enabled = True  # 「显示连接二维码」入口当前是否可用

        self.build_ui()

        # 手动保存记录时的电脑端确认：轮询跨线程队列，避免阻塞主界面
        self.root.after(300, self._poll_bind_asks)

        # 加载用户配置（颜色等偏好）
        self._load_config()

        # 初始化蓝牙
        if BLE_AVAILABLE:
            try:
                self.ble_peripheral = get_ble_peripheral()
                self.ble_peripheral.on_data_received = self._on_ble_data_received
                self.ble_peripheral.on_connection_change = self._on_ble_connection_change
                self._write_ble_log('[Server] 蓝牙模块初始化成功')
            except Exception as e:
                self._write_ble_log(f'[Server] 蓝牙初始化失败: {e}')
                self.ble_peripheral = None
        else:
            self._write_ble_log('[Server] 蓝牙模块不可用 (BLE_AVAILABLE=False)')

        # 自动启动服务
        self.root.after(100, self.start_server)

        # BLE 心跳检测：每 10 秒检查一次，超过 20 秒没收到数据则认为断开
        self._last_ble_data_time = 0
        self._ble_heartbeat_running = False
        self._start_ble_heartbeat()

    def build_ui(self):
        """构建界面"""
        # 标题区域
        title_frame = tk.Frame(self.root, bg='#2c3e50', height=70)
        title_frame.pack(fill='x')
        title_frame.pack_propagate(False)

        title_left = tk.Frame(title_frame, bg='#2c3e50')
        title_left.pack(side='left', padx=(20, 0), pady=(12, 0))

        tk.Label(
            title_left, text=t("百变控制器"),
            font=('微软雅黑', 22, 'bold'),
            fg='white', bg='#2c3e50'
        ).pack()

        tk.Label(
            title_left, text=t("手机远程控制服务端"),
            font=('微软雅黑', 10),
            fg='#95a5a6', bg='#2c3e50'
        ).pack()

        tk.Label(
            title_frame, text=APP_VERSION,
            font=('微软雅黑', 10), fg='#95a5a6', bg='#2c3e50'
        ).pack(side='right', padx=(0, 20), pady=(12, 0))

        # 语言切换（选择后立即生效并记住）
        self.lang_var = tk.StringVar(value=LANG_NAMES.get(get_language(), '中文'))
        self.lang_cb = ttk.Combobox(
            title_frame, textvariable=self.lang_var,
            values=[name for _code, name in LANGUAGES],
            state='readonly', width=11, font=('微软雅黑', 9)
        )
        self.lang_cb.pack(side='right', padx=(0, 8), pady=(12, 0))
        self.lang_cb.bind('<<ComboboxSelected>>', self._on_language_change)

        # 状态指示灯
        self.status_frame = tk.Frame(self.root, bg='#f0f0f0')
        self.status_frame.pack(fill='x', padx=30, pady=(12, 6))

        self.status_dot = tk.Canvas(self.status_frame, width=16, height=16, bg='#f0f0f0', highlightthickness=0)
        self.status_dot.pack(side='left')
        self.status_dot.create_oval(2, 2, 14, 14, fill='#e74c3c', outline='', tags='dot')

        self.status_label = tk.Label(
            self.status_frame, text=t("  服务未启动"),
            font=('微软雅黑', 13), fg='#7f8c8d', bg='#f0f0f0'
        )
        self.status_label.pack(side='left')

        # 开机自启动勾选框
        self.auto_start_var = tk.BooleanVar(value=self._check_auto_start())
        self.auto_start_cb = tk.Checkbutton(
            self.status_frame, text=t("开机自启"), variable=self.auto_start_var,
            font=('微软雅黑', 10), fg='#7f8c8d', bg='#f0f0f0',
            activebackground='#f0f0f0', activeforeground='#7f8c8d',
            selectcolor='white', command=self._toggle_auto_start
        )
        self.auto_start_cb.pack(side='right')

        # 最小化到托盘按钮
        self.tray_btn = tk.Button(
            self.status_frame, text=t("🔽 后台运行"),
            font=('微软雅黑', 9), fg='#3498db', bg='#f0f0f0',
            relief='flat', cursor='hand2', command=self.minimize_to_tray
        )
        self.tray_btn.pack(side='right', padx=(0, 10))

        # 信息卡片
        info_frame = tk.Frame(self.root, bg='white', relief='solid', bd=1)
        info_frame.pack(fill='x', padx=30, pady=6)

        # 当前网络
        wifi_row = tk.Frame(info_frame, bg='white')
        wifi_row.pack(fill='x', padx=20, pady=(10, 5))
        tk.Label(wifi_row, text=t("当前网络"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.wifi_label = tk.Label(wifi_row, text=t("获取中..."), font=('Consolas', 13, 'bold'), fg='#2c3e50', bg='white')
        self.wifi_label.pack(side='right')

        # IP地址
        ip_row = tk.Frame(info_frame, bg='white')
        ip_row.pack(fill='x', padx=20, pady=5)
        tk.Label(ip_row, text=t("IP 地址"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.ip_label = tk.Label(ip_row, text=t("获取中..."), font=('Consolas', 15, 'bold'), fg='#2c3e50', bg='white')
        self.ip_label.pack(side='right')

        # 端口
        port_row = tk.Frame(info_frame, bg='white')
        port_row.pack(fill='x', padx=20, pady=5)
        tk.Label(port_row, text=t("端口"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.port_label = tk.Label(port_row, text="8765", font=('Consolas', 15, 'bold'), fg='#2c3e50', bg='white')
        self.port_label.pack(side='right')

        # 连接码
        pair_row = tk.Frame(info_frame, bg='white')
        pair_row.pack(fill='x', padx=20, pady=5)
        tk.Label(pair_row, text=t("连接码"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.pair_code_label = tk.Label(pair_row, text="----", font=('Consolas', 24, 'bold'), fg='#e74c3c', bg='white')
        self.pair_code_label.pack(side='right')
        
        # 刷新连接码 + 管理用户 按钮
        refresh_row = tk.Frame(info_frame, bg='white')
        refresh_row.pack(fill='x', padx=20, pady=(0, 5))
        tk.Label(refresh_row, text="", font=('微软雅黑', 10), bg='white', width=8).pack(side='left')
        self.manage_users_btn = tk.Button(
            refresh_row, text=t("👥 管理用户"),
            font=('微软雅黑', 9), fg='#9b59b6', bg='white',
            relief='flat', cursor='hand2', command=self.open_user_manager
        )
        self.manage_users_btn.pack(side='right', padx=(0, 8))
        self.save_conn_btn = tk.Button(
            refresh_row, text=t("💾 保存当前连接"),
            font=('微软雅黑', 9), fg='#27ae60', bg='white',
            relief='flat', cursor='hand2', command=self.save_current_connection
        )
        # 初始隐藏，仅在非绑定用户连接时显示
        self.refresh_btn = tk.Button(
            refresh_row, text=t("🔄 刷新连接码"),
            font=('微软雅黑', 9), fg='#3498db', bg='white',
            relief='flat', cursor='hand2', command=self.refresh_pair_code
        )
        self.refresh_btn.pack(side='right')

        # 扫码连接入口（独立弹窗，避免主窗口按钮溢出）
        qr_row = tk.Frame(info_frame, bg='white')
        qr_row.pack(fill='x', padx=20, pady=(2, 8))
        self.qr_btn = tk.Button(
            qr_row, text=t("📱 显示连接二维码（扫码连接）"),
            font=('微软雅黑', 10, 'bold'), fg='white', bg='#3498db',
            relief='flat', cursor='hand2', command=self.open_qr_window
        )
        self.qr_btn.pack(side='left', fill='x', expand=True, ipady=3)
        self.bindings_btn = tk.Button(
            qr_row, text=t("🔗 已绑定设备"),
            font=('微软雅黑', 9), fg='#9b59b6', bg='white',
            relief='flat', cursor='hand2', command=self.open_bindings_manager
        )
        self.bindings_btn.pack(side='right', padx=(8, 0))

        # 分割线
        tk.Frame(info_frame, bg='#ecf0f1', height=1).pack(fill='x', padx=20, pady=3)

        # 连接状态
        conn_row = tk.Frame(info_frame, bg='white')
        conn_row.pack(fill='x', padx=20, pady=(3, 5))
        tk.Label(conn_row, text=t("已连接"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.conn_label = tk.Label(conn_row, text=t("0 台设备"), font=('微软雅黑', 13, 'bold'), fg='#bdc3c7', bg='white')
        self.conn_label.pack(side='right')

        # 分割线
        tk.Frame(info_frame, bg='#ecf0f1', height=1).pack(fill='x', padx=20, pady=3)

        # 超时设置
        timeout_row = tk.Frame(info_frame, bg='white')
        timeout_row.pack(fill='x', padx=20, pady=(3, 5))
        tk.Label(timeout_row, text=t("超时时间"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.timeout_var = tk.StringVar(value=str(IDLE_TIMEOUT_MINUTES) + t('分钟'))
        self.timeout_combobox = ttk.Combobox(
            timeout_row, textvariable=self.timeout_var,
            values=[str(m) + t('分钟') for m in IDLE_TIMEOUT_OPTIONS],
            state='readonly', width=12, font=('微软雅黑', 11)
        )
        self.timeout_combobox.pack(side='right')
        self.timeout_combobox.bind('<<ComboboxSelected>>', self.on_timeout_change)

        # 分割线
        tk.Frame(info_frame, bg='#ecf0f1', height=1).pack(fill='x', padx=20, pady=3)

        # 变身图片状态
        image_row = tk.Frame(info_frame, bg='white')
        image_row.pack(fill='x', padx=20, pady=(3, 5))
        tk.Label(image_row, text=t("变身图片"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.image_status_label = tk.Label(image_row, text=t("等待上传"), font=('微软雅黑', 12), fg='#bdc3c7', bg='white')
        self.image_status_label.pack(side='right')

        # 分割线
        tk.Frame(info_frame, bg='#ecf0f1', height=1).pack(fill='x', padx=20, pady=3)

        # 双鼠标（宝剑光标）
        sword_row = tk.Frame(info_frame, bg='white')
        sword_row.pack(fill='x', padx=20, pady=(3, 5))
        tk.Label(sword_row, text=t("双鼠标"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')

        # 宝剑颜色下拉框 + 自选按钮
        SWORD_COLORS = [
            ('黑色', (0, 0, 0)),
            ('白色', (255, 255, 255)),
            ('红色', (231, 76, 60)),
            ('蓝色', (52, 152, 219)),
            ('绿色', (46, 204, 113)),
            ('金色', (241, 196, 15)),
            ('紫色', (155, 89, 182)),
        ]
        self._sword_color_map = dict(SWORD_COLORS)  # {'黑色': (0,0,0), ...}
        self._sword_color_key = '红色'  # 当前颜色内部键（与界面语言无关）
        self._sword_custom_color = None  # 自选颜色缓存
        # 默认红色，启动时会从配置文件覆盖
        self.sword_color_var = tk.StringVar(value=t('红色'))
        self._sword_color_rgb = (231, 76, 60)  # 当前实际使用的颜色 RGB（默认红色）
        self.sword_color_cb = ttk.Combobox(
            sword_row, textvariable=self.sword_color_var,
            values=[t(k) for k, _ in SWORD_COLORS] + [t('自选...')],
            width=7, state='readonly',
            font=('微软雅黑', 9),
        )
        self.sword_color_cb.pack(side='left', padx=(0, 4))
        self.sword_color_cb.bind('<<ComboboxSelected>>', self._on_sword_color_change)

        # 色块按钮：点击打开颜色选择器，同时显示当前颜色
        self.sword_color_btn = tk.Button(
            sword_row, text='', width=4, height=1,
            relief='solid', bd=1, cursor='hand2',
            bg=self._rgb_to_hex(self._sword_color_rgb),
            command=self._pick_custom_color,
        )
        self.sword_color_btn.pack(side='left', padx=(0, 10))

        self.double_mouse_var = tk.BooleanVar(value=False)
        self.double_mouse_cb = tk.Checkbutton(
            sword_row, text=t("启用宝剑光标"), variable=self.double_mouse_var,
            font=('微软雅黑', 11), fg='#3498db', bg='white',
            activebackground='white', activeforeground='#3498db',
            selectcolor='white', command=self.toggle_double_mouse,
            cursor='hand2'
        )
        self.double_mouse_cb.pack(side='right')

        # 分割线
        tk.Frame(info_frame, bg='#ecf0f1', height=1).pack(fill='x', padx=20, pady=3)

        # WiFi服务
        wifi_row = tk.Frame(info_frame, bg='white')
        wifi_row.pack(fill='x', padx=20, pady=(3, 5))
        tk.Label(wifi_row, text="📶 WiFi", font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.wifi_status_label = tk.Label(wifi_row, text=t("未启动"), font=('微软雅黑', 12), fg='#bdc3c7', bg='white')
        self.wifi_status_label.pack(side='left')
        self.wifi_toggle_btn = tk.Button(
            wifi_row, text=t("启动服务"),
            font=('微软雅黑', 9), fg='#27ae60', bg='white',
            relief='flat', cursor='hand2', command=self.toggle_wifi_server
        )
        self.wifi_toggle_btn.pack(side='right')

        # 蓝牙服务
        ble_row = tk.Frame(info_frame, bg='white')
        ble_row.pack(fill='x', padx=20, pady=(3, 10))
        tk.Label(ble_row, text=t("蓝牙"), font=('微软雅黑', 10), fg='#95a5a6', bg='white', width=8, anchor='w').pack(side='left')
        self.ble_status_label = tk.Label(ble_row, text=t("未开启"), font=('微软雅黑', 12), fg='#bdc3c7', bg='white')
        self.ble_status_label.pack(side='left')
        self.ble_advertise_btn = tk.Button(
            ble_row, text=t("开启广播"),
            font=('微软雅黑', 9), fg='#3498db', bg='white',
            relief='flat', cursor='hand2', command=self.toggle_ble_advertise
        )
        self.ble_advertise_btn.pack(side='right')

        # 提示信息（可滚动）
        tip_outer = tk.Frame(self.root, bg='#f0f0f0')
        tip_outer.pack(fill='both', expand=True, padx=30, pady=6)

        tk.Label(
            tip_outer, text=t("使用说明"),
            font=('微软雅黑', 11, 'bold'), fg='#2c3e50', bg='#f0f0f0'
        ).pack(anchor='w', pady=(0, 5))

        # Canvas + Scrollbar 实现可滚动
        tip_canvas = tk.Canvas(tip_outer, bg='#f0f0f0', highlightthickness=0, height=120)
        tip_scrollbar = ttk.Scrollbar(tip_outer, orient='vertical', command=tip_canvas.yview)
        tip_inner = tk.Frame(tip_canvas, bg='#f0f0f0')

        tip_inner.bind(
            '<Configure>',
            lambda e: tip_canvas.configure(scrollregion=tip_canvas.bbox('all'))
        )
        tip_canvas.create_window((0, 0), window=tip_inner, anchor='nw')
        tip_canvas.configure(yscrollcommand=tip_scrollbar.set)

        tip_canvas.pack(side='left', fill='both', expand=True)
        tip_scrollbar.pack(side='right', fill='y')

        # 鼠标滚轮绑定（Windows）
        def _on_mousewheel(event):
            tip_canvas.yview_scroll(int(-1 * (event.delta / 120)), 'units')
        tip_canvas.bind('<Enter>', lambda e: tip_canvas.bind_all('<MouseWheel>', _on_mousewheel))
        tip_canvas.bind('<Leave>', lambda e: tip_canvas.unbind_all('<MouseWheel>'))

        tips = [
            t("1. WiFi模式：手机和电脑连同一个 WiFi（电脑用网线时，接同一台路由器也可以）"),
            t("2. 点击 📶WiFi 右侧的\"启动服务\"按钮开启服务"),
            t("3. 在小程序中输入上方IP地址和连接码连接"),
            t("4. 蓝牙模式：点击蓝牙右侧的\"开启广播\"按钮"),
            t("5. 在小程序蓝牙页面搜索并连接您的电脑"),
            t("6. 如控制无效，请以管理员身份运行"),
            t("7. 设备连接超时无通信将自动断开（可设置）"),
            t("8. 双鼠标模式：勾选后手机控制宝剑光标，物理鼠标正常使用"),
            t("9. 双鼠标点击时系统鼠标会暂时瞬移到宝剑位置执行点击"),
        ]
        for tip in tips:
            tk.Label(
                tip_inner, text=tip, wraplength=395, justify='left',
                font=('微软雅黑', 10), fg='#7f8c8d', bg='#f0f0f0', anchor='w'
            ).pack(anchor='w', pady=1)

        # 底部间距
        tk.Frame(self.root, bg='#f0f0f0', height=10).pack(fill='x')

        # 首次进入即读取当前网络名称
        self._refresh_network_label()

    def _refresh_network_label(self):
        """后台读取当前网络名称并更新界面（查询较慢，避免阻塞主线程）"""
        def worker():
            name = get_network_name() or t("未联网")
            if len(name) > 24:
                name = name[:23] + '…'
            self.root.after(0, lambda: self.wifi_label.config(text=name))
        threading.Thread(target=worker, daemon=True).start()

    def _check_auto_start(self):
        """检查是否已设置开机自启动"""
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0, winreg.KEY_READ
            )
            winreg.QueryValueEx(key, "TPadServer")
            winreg.CloseKey(key)
            return True
        except (FileNotFoundError, OSError):
            return False
        except Exception:
            return False

    def _toggle_auto_start(self):
        """切换开机自启动"""
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            if self.auto_start_var.get():
                exe_path = sys.executable if getattr(sys, 'frozen', False) else os.path.abspath(__file__)
                key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path)
                winreg.SetValueEx(key, "TPadServer", 0, winreg.REG_SZ, f'"{exe_path}"')
                winreg.CloseKey(key)
            else:
                try:
                    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE)
                    winreg.DeleteValue(key, "TPadServer")
                    winreg.CloseKey(key)
                except FileNotFoundError:
                    pass
        except Exception as e:
            messagebox.showerror(t("错误"), t("设置开机自启动失败:\n{err}", err=e))
            self.auto_start_var.set(not self.auto_start_var.get())

    def toggle_wifi_server(self):
        """切换WiFi服务"""
        global server_running
        if server_running:
            self.stop_server()
        else:
            self.start_server()

    def start_server(self):
        """启动服务"""
        global server_running, server_thread, http_thread

        if server_running:
            return

        ip = get_local_ip()
        port = 8765

        self._refresh_network_label()
        self.ip_label.config(text=ip)
        server_running = True
        
        # 生成连接码
        generate_pair_code()
        
        # 监听所有网卡，便于多网卡/虚拟网卡环境下手机可达
        server_thread = threading.Thread(target=server_thread_func, args=('0.0.0.0', port), daemon=True)
        server_thread.start()

        # 启动HTTP服务器（用于图片上传）
        http_thread = threading.Thread(target=start_http_server, daemon=True)
        http_thread.start()

        # 更新UI
        self.status_dot.itemconfig('dot', fill='#27ae60')
        self.status_label.config(text=t("  服务运行中"), fg='#27ae60')
        self.conn_label.config(text=t("0 台设备"), fg='#bdc3c7')
        self.pair_code_label.config(text=pair_code, fg='#e74c3c')
        self.refresh_btn.config(state='normal')
        self.wifi_status_label.config(text=t("运行中"), fg='#27ae60')
        self.wifi_toggle_btn.config(text=t("停止服务"), fg='#e74c3c')
        # 服务重新启动时没有已连接设备，恢复扫码入口
        self.qr_entry_enabled = True
        self._set_qr_entry_enabled(True)

    def stop_server(self):
        """停止服务"""
        global server_running, ws_server, ws_loop

        if not server_running:
            return

        server_running = False

        # 通过事件循环安全地关闭WebSocket服务器
        if ws_server and ws_loop:
            try:
                ws_loop.call_soon_threadsafe(ws_server.close)
            except Exception:
                pass

        # 停止HTTP服务器
        stop_http_server()

        # 清理扫码状态并关闭二维码弹窗
        clear_qr_state()
        if self.qr_window:
            try:
                self.qr_window.close()
            except Exception:
                pass
            self.qr_window = None

        # 更新UI
        self.status_dot.itemconfig('dot', fill='#e74c3c')
        self.status_label.config(text=t("  服务已停止"), fg='#e74c3c')
        self.conn_label.config(text=t("0 台设备"), fg='#bdc3c7')
        self.pair_code_label.config(text="----")
        self.refresh_btn.config(state='disabled')
        self.wifi_status_label.config(text=t("未启动"), fg='#bdc3c7')
        self.wifi_toggle_btn.config(text=t("启动服务"), fg='#27ae60')
        # 服务已停止：没有连接中的设备，恢复扫码入口
        self._set_qr_entry_enabled(True)

    def on_client_connect(self, client_ip, count, is_bound, code):
        """客户端连接回调（子线程调用）"""
        self.root.after(0, lambda: self._update_client_connect(client_ip, count, is_bound, code))

    def _update_client_connect(self, client_ip, count, is_bound, code):
        """更新客户端连接UI"""
        self.conn_label.config(text=t("{count} 台设备", count=count), fg='#27ae60')
        self.pair_code_label.config(text="••••", fg='#bdc3c7')
        self.refresh_btn.config(state='disabled')
        # 1 对 1 策略：已有设备连接时禁用「显示连接二维码」入口，并关闭已打开的二维码窗口
        self._set_qr_entry_enabled(False)
        self._close_qr_window()
        # 非绑定用户连接时显示"保存当前连接"按钮
        if not is_bound:
            self.save_conn_btn.pack(side='right', padx=(0, 8))
        else:
            self.save_conn_btn.pack_forget()

    def on_client_disconnect(self, count):
        """客户端断开回调（子线程调用）"""
        self.root.after(0, lambda: self._update_client_disconnect(count))

    def _update_client_disconnect(self, count):
        """更新客户端断开UI"""
        self.save_conn_btn.pack_forget()
        if count > 0:
            self.conn_label.config(text=t("{count} 台设备", count=count), fg='#27ae60')
        else:
            self.conn_label.config(text=t("0 台设备"), fg='#bdc3c7')
            self.pair_code_label.config(text=pair_code, fg='#e74c3c')
            self.refresh_btn.config(state='normal')
            # 设备全部断开：恢复「显示连接二维码」入口
            self._set_qr_entry_enabled(True)

    def on_server_stopped(self):
        """服务停止回调（子线程调用）"""
        self.root.after(0, self._update_server_stopped)

    def _update_server_stopped(self):
        """更新服务停止UI"""
        global server_running
        server_running = False
        self.status_dot.itemconfig('dot', fill='#e74c3c')
        self.status_label.config(text=t("  服务已停止"), fg='#e74c3c')
        self.conn_label.config(text=t("0 台设备"), fg='#bdc3c7')
        self.client_list_label.config(text=t("无"), fg='#bdc3c7')
        self.wifi_status_label.config(text=t("未启动"), fg='#bdc3c7')
        self.wifi_toggle_btn.config(text=t("启动服务"), fg='#27ae60')
        # 服务已停止，没有连接中的设备，恢复扫码入口
        self._set_qr_entry_enabled(True)

    def on_timeout_change(self, event):
        """超时时间变更处理"""
        global IDLE_TIMEOUT_MINUTES
        selected = self.timeout_var.get()
        IDLE_TIMEOUT_MINUTES = int(selected.replace(t('分钟'), ''))
        print(f'[设置] 超时时间已改为 {IDLE_TIMEOUT_MINUTES} 分钟')

    def on_show_transform_image(self):
        """显示变身图片（子线程调用）"""
        print('[变身] 收到显示变身图片命令')
        self.root.after(0, self._show_transform_image)

    def refresh_pair_code(self):
        """手动刷新连接码"""
        generate_pair_code()

    def open_user_manager(self, prefill_code=''):
        """打开绑定用户管理窗口，prefill_code 为预填的连接码"""
        UserManagerWindow(self.root, self._save_config, prefill_code=prefill_code)

    def open_bindings_manager(self):
        """打开已绑定设备管理窗口（扫码绑定的手机）"""
        BindingsWindow(self.root)

    def open_qr_window(self):
        """打开扫码连接二维码窗口（已打开则复用）"""
        # 1 对 1 策略：已连接时不生成二维码，避免"能扫但必然失败"
        if connected_clients > 0:
            self._close_qr_window()
            messagebox.showinfo(t('提示'), t('已有设备连接。\n请先在主窗口断开当前设备，再显示连接二维码。'))
            print('[扫码] 拒绝打开二维码窗口：已有设备连接')
            return
        if self.qr_window and self.qr_window.window.winfo_exists():
            self.qr_window.window.deiconify()
            self.qr_window.window.lift()
            self.qr_window._refresh_qr()
            return
        self.qr_window = QrConnectWindow(self.root)

    def _set_qr_entry_enabled(self, enabled):
        """同步「显示连接二维码」按钮与托盘菜单项可用状态"""
        self.qr_entry_enabled = enabled
        try:
            if enabled:
                self.qr_btn.config(state='normal', bg='#3498db', fg='white',
                                   disabledforeground='#95a5a6', cursor='hand2',
                                   text=t("📱 显示连接二维码（扫码连接）"))
            else:
                self.qr_btn.config(state='disabled', bg='#d5dbdb', fg='white',
                                   disabledforeground='#7f8c8d', cursor='arrow',
                                   text=t("📱 显示连接二维码（设备已连接）"))
        except Exception:
            pass
        # 托盘菜单项 enabled 为动态判断，状态变化后刷新显示
        if self.tray_icon is not None:
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass
        print(f'[扫码] 二维码入口已' + ('恢复可用' if enabled else '禁用（设备已连接）'))

    def _qr_entry_is_enabled(self):
        """供托盘菜单动态判断：已连接时不可用"""
        return connected_clients == 0

    def _close_qr_window(self):
        """静默关闭二维码窗口（已关闭则忽略）"""
        if not self.qr_window:
            return
        try:
            self.qr_window.close()
        except Exception:
            pass
        self.qr_window = None

    def on_qr_busy(self, client_ip):
        """扫码被拒（已有设备连接）回调（子线程调用）：给出明确提示"""
        def _notify():
            msg = t('已有设备连接，拒绝来自 {ip} 的扫码请求。请先断开当前设备。', ip=client_ip)
            print('[扫码] ' + msg)
            if self.qr_window and self.qr_window.window.winfo_exists():
                self.qr_window.show_busy(t('已有设备连接，扫码被拒绝'))
            else:
                messagebox.showwarning(t('扫码被拒绝'), msg)
        try:
            self.root.after(0, _notify)
        except Exception:
            pass

    def on_scan_connected(self):
        """扫码连接成功回调（子线程调用）：关闭二维码弹窗，避免留下失效二维码"""
        def _close():
            if self.qr_window:
                try:
                    self.qr_window.close()
                except Exception:
                    pass
                self.qr_window = None
                print('[扫码] 已自动关闭二维码弹窗')

        try:
            self.root.after(0, _close)
        except Exception as exc:
            print(f'[扫码] 关闭二维码弹窗失败: {exc}')

    def save_current_connection(self):
        """保存当前连接：打开用户管理窗口并预填当前连接码"""
        global current_conn_code
        if current_conn_code:
            self.open_user_manager(prefill_code=current_conn_code)
        else:
            messagebox.showinfo(t('提示'), t('当前无连接信息可保存'))

    def on_bind_ask(self):
        """由 WebSocket 线程调用：仅作为 GUI 可用标记，实际弹窗由队列轮询处理"""
        return True

    def _poll_bind_asks(self):
        """在主线程轮询确认请求队列，逐个弹出非模态确认框"""
        try:
            while True:
                req = bind_ask_queue.get_nowait()
                future = req.get('future')
                if future is not None and future.done():
                    # 已超时/已断线，不再弹过期确认框
                    continue
                self._show_bind_ask_dialog(req)
        except queue.Empty:
            pass
        except Exception as e:
            log(f'[绑定确认] 弹窗失败: {e}')
        try:
            self.root.after(300, self._poll_bind_asks)
        except Exception:
            pass

    def _show_bind_ask_dialog(self, req):
        """非模态确认框：选「是」后在「绑定用户管理」保存才真正生效"""
        # 若主窗口最小化到托盘，先恢复，避免确认框跟着隐藏
        try:
            if self.root.state() in ('withdrawn', 'iconic'):
                self.root.deiconify()
                self.root.lift()
        except Exception:
            pass

        device_name = req.get('device_name') or t('手机')
        platform = {'mp': t('微信小程序'), 'harmony': t('鸿蒙')}.get(
            req.get('platform'), req.get('platform') or t('手机'))
        future = req.get('future')

        win = tk.Toplevel(self.root)
        win.title(t('保存为免码连接'))
        win.resizable(False, False)
        win.configure(bg='white')
        win.transient(self.root)
        win.attributes('-topmost', True)
        win.after(1500, lambda: win.attributes('-topmost', False))

        width, height = 420, 230
        self.root.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2
        win.geometry(f'{width}x{height}+{x}+{y}')

        tk.Label(win, text=t("是否保存为免码连接？"),
                 font=('微软雅黑', 11, 'bold'), bg='white', fg='#2c3e50').pack(pady=(22, 6))
        tk.Label(win, text=f"{device_name} · {platform} · {req.get('client_ip', '')}",
                 font=('微软雅黑', 9), bg='white', fg='#7f8c8d').pack(pady=(0, 8))
        tk.Label(win, text=t('选「是」后需在「绑定用户管理」中点保存才生效；120 秒未操作视为拒绝。'),
                 font=('微软雅黑', 9), bg='white', fg='#95a5a6').pack(pady=(0, 16))

        row = tk.Frame(win, bg='white')
        row.pack()

        state = {'done': False, 'timer': None}

        def finish(allowed):
            if state['done']:
                return
            state['done'] = True
            if state['timer']:
                try:
                    win.after_cancel(state['timer'])
                except Exception:
                    pass
                state['timer'] = None
            if future is not None and not future.done():
                future.set_result(allowed)
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass
            log(f'[绑定确认] {t("允许") if allowed else t("拒绝")} {device_name}({platform})')

        def accept():
            """选是：关闭确认框，打开绑定用户管理并预填默认信息，保存后回发确认"""
            if state['done']:
                return
            if state['timer']:
                try:
                    win.after_cancel(state['timer'])
                except Exception:
                    pass
                state['timer'] = None
            try:
                win.destroy()
            except Exception:
                pass

            try:
                manager = UserManagerWindow(
                    self.root, self._save_config,
                    prefill_name=device_name,
                    prefill_code=_gen_unique_pair_code(),
                    on_saved=lambda name, code: finish(True),
                )
            except Exception as e:
                log(f'[绑定确认] 打开绑定用户管理失败: {e}')
                finish(False)
                return

            def on_manager_close():
                try:
                    manager.window.destroy()
                except Exception:
                    pass
                finish(False)

            manager.window.protocol('WM_DELETE_WINDOW', on_manager_close)
            log(f'[绑定确认] 已打开绑定用户管理，等待保存: {device_name}({platform})')

        tk.Button(row, text=t('否'), font=('微软雅黑', 10), fg='#7f8c8d', bg='#ecf0f1',
                  relief='flat', cursor='hand2', command=lambda: finish(False)
                  ).pack(side='left', padx=8, ipadx=20, ipady=2)
        tk.Button(row, text=t('是'), font=('微软雅黑', 10, 'bold'), fg='white', bg='#27ae60',
                  relief='flat', cursor='hand2', command=accept
                  ).pack(side='left', padx=8, ipadx=20, ipady=2)

        state['timer'] = win.after(BIND_ASK_TIMEOUT * 1000, lambda: finish(False))
        win.protocol('WM_DELETE_WINDOW', lambda: finish(False))
        win.lift()

    def on_pair_code_update(self, code):
        """连接码更新回调（子线程调用）"""
        self.root.after(0, lambda: self._update_pair_code(code))

    def _update_pair_code(self, code):
        """更新连接码显示"""
        if connected_clients > 0:
            self.pair_code_label.config(text="••••", fg='#bdc3c7')
        else:
            self.pair_code_label.config(text=code, fg='#e74c3c')

    def on_image_uploaded(self, file_size):
        """图片上传成功回调（子线程调用）"""
        self.root.after(0, lambda: self._update_image_status(file_size))

    def _update_image_status(self, file_size):
        """更新图片上传状态显示"""
        size_kb = file_size / 1024
        self.image_status_label.config(
            text=t("已上传 ({size} KB)", size="%.1f" % size_kb),
            fg='#27ae60'
        )

    # ============ 双鼠标宝剑光标 ============

    def toggle_double_mouse(self):
        """切换双鼠标开关"""
        global double_mouse_enabled, sword_cursor_pos, sword_cursor_window
        enabled = self.double_mouse_var.get()

        if enabled:
            # 启用：创建宝剑窗口，初始位置 = 当前系统鼠标位置
            try:
                color_name = self.sword_color_var.get()
                if color_name == t('自选...') and self._sword_custom_color:
                    color_rgb = self._sword_custom_color
                else:
                    color_rgb = self._sword_color_map.get(color_name, (0, 0, 0))
                sword_cursor_window = SwordCursorOverlay(self.root, line_color=color_rgb)
                self._apply_sword_color(color_rgb, color_name if color_name != t('自选...') else None)
                double_mouse_enabled = True
                # 初始宝剑位置设为当前系统鼠标位置
                sword_cursor_pos = (mouse_controller.position[0], mouse_controller.position[1])
                sword_cursor_window.move_to(*sword_cursor_pos)
                log(f'[双鼠标] 宝剑光标已启用 (颜色: {color_name})')
            except Exception as e:
                log(f'[双鼠标] 启用失败: {e}')
                self.double_mouse_var.set(False)
                sword_cursor_window = None
                double_mouse_enabled = False
                messagebox.showerror(t('错误'), t('宝剑光标启用失败:\n{err}', err=e))
        else:
            # 关闭：销毁宝剑窗口
            double_mouse_enabled = False
            if sword_cursor_window:
                sword_cursor_window.destroy()
                sword_cursor_window = None
            log('[双鼠标] 宝剑光标已关闭')

    @staticmethod
    def _rgb_to_hex(rgb):
        """(R,G,B) → '#RRGGBB'"""
        return '#{:02x}{:02x}{:02x}'.format(rgb[0], rgb[1], rgb[2])

    def _apply_sword_color(self, color_rgb, color_name=None):
        """统一入口：应用颜色到宝剑 + 更新色块按钮 + 持久化保存"""
        global sword_cursor_window
        if color_name:
            self._sword_color_key = color_name
        self._sword_color_rgb = color_rgb
        # 更新色块按钮
        hex_color = self._rgb_to_hex(color_rgb)
        self.sword_color_btn.config(bg=hex_color)
        # 更新宝剑
        if sword_cursor_window:
            sword_cursor_window.reload_color(color_rgb)
            name_info = color_name or hex_color
            log(f'[双鼠标] 宝剑颜色切换为: {name_info}')
        # 持久化保存
        self._save_config()

    def _save_config(self):
        """保存用户偏好到 server_config.json"""
        try:
            global bound_users
            with CONFIG_LOCK:
                config = {}
                if os.path.exists(CONFIG_PATH):
                    with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                        config = json.load(f)
                # 保存宝剑颜色（存中文键，与界面语言无关）
                color_name = self._sword_color_key
                config['sword_color'] = {
                    'name': color_name,              # 如 '红色' 或 '自选'
                    'rgb': list(self._sword_color_rgb),  # [R, G, B] 数组
                    'custom_rgb': list(self._sword_custom_color) if self._sword_custom_color else None,
                }
                # 保存界面语言
                config['lang'] = get_language()
                # 保存绑定用户
                config['bound_users'] = bound_users
                # 保留扫码绑定设备与开关（由 WebSocket 线程维护）
                config['bindings'] = bindings
                config['allow_scan_bind'] = allow_scan_bind
                with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
                    json.dump(config, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log(f'[配置] 保存失败: {e}')

    def _load_config(self):
        """从 server_config.json 加载用户偏好（启动时调用）"""
        try:
            global bound_users
            if not os.path.exists(CONFIG_PATH):
                return
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                config = json.load(f)
            sc = config.get('sword_color', {})
            color_name = sc.get('name', '红色')
            color_rgb = tuple(sc.get('rgb', [231, 76, 60]))

            # 如果有自选颜色缓存
            custom = sc.get('custom_rgb')
            if custom:
                self._sword_custom_color = tuple(custom)

            # 更新 UI（配置里存的是中文键，显示时再翻译）
            self._sword_color_key = color_name
            self.sword_color_var.set(t(color_name))
            self._sword_color_rgb = color_rgb
            self.sword_color_btn.config(bg=self._rgb_to_hex(color_rgb))

            # 加载绑定用户
            bound_users = config.get('bound_users', [])
        except Exception as e:
            log(f'[配置] 加载失败: {e}')

    def _color_key_of(self, display_name):
        """下拉框显示名 -> 内部中文键"""
        for key in self._sword_color_map:
            if t(key) == display_name:
                return key
        return display_name

    def _on_language_change(self, event=None):
        """标题栏切换语言：立即生效、写入配置并重建界面"""
        selected = self.lang_var.get()
        code = None
        for lang_code, native in LANGUAGES:
            if native == selected:
                code = lang_code
                break
        if not code or code == get_language():
            return
        set_language(code)
        self._save_config()
        # 托盘菜单文字是动态取值，这里只需刷新标题与菜单
        if self.tray_icon is not None:
            try:
                self.tray_icon.title = t('百变控制器服务端')
                self.tray_icon.update_menu()
            except Exception:
                pass
        # 二维码窗口内文案是静态的，切换语言后关闭，下次打开即为新语言
        self._close_qr_window()
        self._rebuild_ui()
        log(f'[语言] 已切换为 {code}')

    def _rebuild_ui(self):
        """重建界面并恢复运行状态（切换语言时使用）"""
        snapshot = {
            'double_mouse': self.double_mouse_var.get(),
            'color_rgb': self._sword_color_rgb,
            'color_key': self._sword_color_key,
            'conn_text': self.conn_label.cget('text'),
            'image_text': self.image_status_label.cget('text'),
            'ip_text': self.ip_label.cget('text'),
            'wifi_text': self.wifi_label.cget('text'),
            'qr_enabled': self.qr_entry_enabled,
        }
        try:
            for child in list(self.root.winfo_children()):
                child.destroy()
        except Exception:
            pass
        self.root.title(t("百变控制器 服务端"))
        self.build_ui()
        self._refresh_network_label()

        # 恢复网络与 IP 显示（重建后这两项会回到「获取中...」）
        ip_text = snapshot['ip_text']
        if server_running and (not ip_text or ip_text == t('获取中...')):
            ip_text = get_local_ip()
        self.ip_label.config(text=ip_text)
        if snapshot['wifi_text']:
            self.wifi_label.config(text=snapshot['wifi_text'])

        # 恢复颜色、双鼠标、变身图片等状态
        self.double_mouse_var.set(snapshot['double_mouse'])
        self._sword_color_rgb = snapshot['color_rgb']
        self._sword_color_key = snapshot['color_key']
        if snapshot['color_key'] == '自选':
            self.sword_color_var.set(t('自选...'))
        else:
            self.sword_color_var.set(t(snapshot['color_key']))
        self.sword_color_btn.config(bg=self._rgb_to_hex(snapshot['color_rgb']))
        if snapshot['image_text']:
            self.image_status_label.config(text=snapshot['image_text'])
        self._set_qr_entry_enabled(snapshot['qr_enabled'])

        # 恢复服务运行状态
        if server_running:
            self.status_dot.itemconfig('dot', fill='#27ae60')
            self.status_label.config(text=t("  服务运行中"), fg='#27ae60')
            self.conn_label.config(text=snapshot['conn_text'], fg='#27ae60')
            self.pair_code_label.config(text=pair_code, fg='#e74c3c')
            self.refresh_btn.config(state='normal')
            self.wifi_status_label.config(text=t("运行中"), fg='#27ae60')
            self.wifi_toggle_btn.config(text=t("停止服务"), fg='#e74c3c')

    def _on_sword_color_change(self, event=None):
        """颜色下拉框切换回调"""
        color_name = self.sword_color_var.get()
        if color_name == t('自选...'):
            self._pick_custom_color()
            return
        color_key = self._color_key_of(color_name)
        color_rgb = self._sword_color_map.get(color_key, (0, 0, 0))
        self._apply_sword_color(color_rgb, color_key)

    def _pick_custom_color(self):
        """打开系统颜色选择器，自选颜色"""
        # colorchooser 返回 ((R,G,B), '#RRGGBB') 或 (None, None)
        result = colorchooser.askcolor(
            color=self._rgb_to_hex(self._sword_color_rgb),
            title=t('选择宝剑颜色')
        )
        if result and result[0]:
            color_rgb = (int(result[0][0]), int(result[0][1]), int(result[0][2]))
            self._sword_custom_color = color_rgb
            # 下拉框显示"自选..."
            self.sword_color_var.set(t('自选...'))
            self._apply_sword_color(color_rgb, '自选')

    def on_sword_move(self, pos):
        """宝剑移动回调（子线程调用，需切到主线程）"""
        self.root.after(0, lambda: self._move_sword(pos))

    def _move_sword(self, pos):
        """主线程移动宝剑窗口"""
        global sword_cursor_window
        if sword_cursor_window:
            sword_cursor_window.move_to(pos[0], pos[1])

    def _show_transform_image(self):
        """在主线程显示变身图片（闪现效果）"""
        log(f'[变身] 检查图片路径: {IMAGE_SAVE_PATH}')
        log(f'[变身] 图片是否存在: {os.path.exists(IMAGE_SAVE_PATH)}')
        if not os.path.exists(IMAGE_SAVE_PATH):
            log('[变身] 图片不存在，取消显示')
            return

        try:
            from PIL import Image, ImageTk
            log('[变身] Pillow 导入成功')
        except ImportError:
            log('[变身] Pillow 未安装')
            return

        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        log(f'[变身] 屏幕尺寸: {screen_w}x{screen_h}')

        top = tk.Toplevel(self.root)
        top.configure(bg='white')
        top.attributes('-topmost', True)
        top.geometry(f"{screen_w}x{screen_h}+0+0")
        top.overrideredirect(True)

        canvas = tk.Canvas(top, width=screen_w, height=screen_h, bg='white', highlightthickness=0)
        canvas.pack(fill='both', expand=True)

        # 预加载图片
        try:
            img = Image.open(IMAGE_SAVE_PATH)
            log(f'[变身] 图片打开成功, 尺寸: {img.size}, 模式: {img.mode}')
            try:
                resample = Image.Resampling.LANCZOS
            except AttributeError:
                resample = Image.LANCZOS
            if img.mode not in ('RGB', 'RGBA'):
                img = img.convert('RGB')
            # 等比缩放到屏幕大小
            img_w, img_h = img.size
            ratio = min(screen_w / img_w, screen_h / img_h) * 0.85
            new_w = int(img_w * ratio)
            new_h = int(img_h * ratio)
            img = img.resize((new_w, new_h), resample)
            photo = ImageTk.PhotoImage(img)
            canvas._photo = photo
            log(f'[变身] 图片缩放后: {new_w}x{new_h}')
        except Exception as e:
            log(f'[变身] 图片加载异常: {e}')
            top.destroy()
            return

        # 白色闪光200ms，然后显示图片
        def show_image():
            try:
                canvas.config(bg='black')
                canvas.create_image(screen_w // 2, screen_h // 2, image=photo, anchor='center')
                log('[变身] 图片显示成功')
            except Exception as e:
                log(f'[变身] 图片绘制异常: {e}')

        top.after(200, show_image)

        # 点击关闭
        def close_top(event):
            top.destroy()
        canvas.bind('<Button-1>', close_top)
        top.bind('<Button-1>', close_top)

        # 3秒后自动关闭
        top.after(3000, top.destroy)

    def _write_ble_log(self, msg):
        if not BLE_LOG_FILE:
            return
        try:
            import datetime
            line = f'[{datetime.datetime.now().strftime("%H:%M:%S")}] {msg}'
            with open(BLE_LOG_FILE, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except Exception:
            pass

    def open_ble_log(self):
        if BLE_LOG_FILE and os.path.exists(BLE_LOG_FILE):
            os.startfile(BLE_LOG_FILE)
        else:
            messagebox.showinfo(t('提示'), t('日志文件不存在\n路径: {path}', path=BLE_LOG_FILE))

    def toggle_ble_advertise(self):
        """切换蓝牙广播"""
        if not self.ble_peripheral or not BLE_AVAILABLE:
            tk.messagebox.showinfo(t('提示'), t('蓝牙功能不可用'))
            return
        
        if self.ble_peripheral.is_connected():
            self._ble_disconnect()
            return
        
        if self.ble_advertising:
            self._ble_stop_advertising()
        else:
            self._ble_start_advertising()

    def _ble_start_advertising(self):
        """开始蓝牙广播"""
        def start_thread():
            try:
                success = self.ble_peripheral.start()
                if success:
                    import time
                    time.sleep(0.5)
                    if self.ble_peripheral.is_advertising():
                        self.root.after(0, self._ble_advertising_started)
                    else:
                        self.root.after(0, self._ble_advertising_failed)
                else:
                    self.root.after(0, self._ble_advertising_failed)
            except Exception as e:
                print(f'[BLE] 启动广播异常: {e}')
                self.root.after(0, self._ble_advertising_failed)

        self.ble_status_label.config(text=t('启动中...'), fg='#f39c12')
        self.ble_advertise_btn.config(text=t('启动中...'), state='disabled')
        threading.Thread(target=start_thread, daemon=True).start()

    def _ble_advertising_started(self):
        self.ble_advertising = True
        self.ble_status_label.config(text=t('等待连接...'), fg='#f39c12')
        self.ble_advertise_btn.config(text=t('停止广播'), state='normal')
        print('[BLE] 蓝牙广播已启动')

    def _ble_advertising_failed(self):
        self.ble_advertising = False
        self.ble_status_label.config(text=t('启动失败'), fg='#e74c3c')
        self.ble_advertise_btn.config(text=t('开启广播'), state='normal')
        tk.messagebox.showerror(t('错误'), t('蓝牙广播启动失败，请检查：\n1. 蓝牙已开启\n2. 以管理员身份运行程序\n3. 蓝牙适配器支持 Peripheral 模式'))

    def _ble_stop_advertising(self):
        """停止蓝牙广播"""
        if self.ble_peripheral:
            self.ble_peripheral.stop()
        self.ble_advertising = False
        self.ble_status_label.config(text=t('未开启'), fg='#bdc3c7')
        self.ble_advertise_btn.config(text=t('开启广播'), state='normal')
        print('[BLE] 蓝牙广播已停止')

    def _on_ble_connection_change(self, connected):
        """蓝牙连接状态变化回调"""
        self.root.after(0, lambda: self._ble_update_connection_status(connected))

    def _ble_update_connection_status(self, connected):
        if connected:
            self.ble_advertising = False
            self.ble_status_label.config(text=t('已连接'), fg='#27ae60')
            self.ble_advertise_btn.config(text=t('断开'), state='normal')
            print('[BLE] 蓝牙已连接')
        else:
            self.ble_status_label.config(text=t('已断开'), fg='#e74c3c')
            self.ble_advertise_btn.config(text=t('开启广播'), state='normal')
            self.ble_advertising = False
            print('[BLE] 蓝牙已断开')

    def _ble_disconnect(self):
        if self.ble_peripheral:
            self.ble_peripheral.stop()
        self.ble_advertising = False
        self.ble_status_label.config(text=t('未开启'), fg='#bdc3c7')
        self.ble_advertise_btn.config(text=t('开启广播'), state='normal')

    def _start_ble_heartbeat(self):
        """启动 BLE 心跳检测定时器"""
        if self._ble_heartbeat_running:
            return
        self._ble_heartbeat_running = True
        self._ble_heartbeat_tick()

    def _ble_heartbeat_tick(self):
        """心跳检测：每 10 秒检查一次 BLE 连接状态"""
        if not self._ble_heartbeat_running:
            return
        try:
            if self.ble_peripheral and self.ble_peripheral.connected:
                # 已连接状态：检查最后数据时间
                if self._last_ble_data_time > 0:
                    idle = time.time() - self._last_ble_data_time
                    if idle > 20:
                        # 超过 20 秒没收到数据，可能已断开
                        print(f'[BLE] 心跳超时 {idle:.0f}s，判定连接断开')
                        self._write_ble_log(f'[心跳] 超时 {idle:.0f}s，判定断开')
                        # 标记为断开并重新广播
                        self.ble_peripheral.connected = False
                        self._ble_update_connection_status(False)
                        # 立即重新开启广播，不延迟
                        self._auto_restart_advertising()
        except Exception as e:
            print(f'[BLE] 心跳检测异常: {e}')
        # 10 秒后再检查
        self.root.after(10000, self._ble_heartbeat_tick)

    def _auto_restart_advertising(self):
        """断开后自动重新开启广播"""
        if self.ble_peripheral and not self.ble_peripheral.connected and not self.ble_advertising:
            print('[BLE] 自动重新开启广播')
            self._write_ble_log('[心跳] 自动重新广播')
            self._ble_start_advertising()

    def _on_ble_data_received(self, text, raw_data):
        """处理蓝牙收到的数据"""
        # 更新最后收到数据的时间（用于心跳检测）
        self._last_ble_data_time = time.time()
        lines = text.strip().split('\n')
        for line in lines:
            line = line.strip()
            if not line:
                continue
            cmd_type, data = parse_command(line)
            if not cmd_type:
                continue

            if cmd_type.startswith('MOUSE_'):
                handle_mouse_command(cmd_type, data)
            elif cmd_type.startswith('TOUCHPAD_'):
                handle_touchpad_command(cmd_type, data)
            elif cmd_type.startswith('KEY_'):
                handle_keyboard_command(cmd_type, data)
            elif cmd_type.startswith('GAMEPAD_'):
                handle_gamepad_command(cmd_type, data)
            elif cmd_type == 'SHUTDOWN':
                handle_shutdown_command(cmd_type, data)
            elif cmd_type == 'REBOOT':
                handle_reboot_command(cmd_type, data)

    def _create_tray_image(self):
        """生成托盘图标（紫色背景+白色B字）"""
        img = Image.new('RGB', (64, 64), color=(44, 62, 80))
        draw = ImageDraw.Draw(img)
        draw.rectangle([8, 8, 56, 56], fill=(155, 89, 182))
        draw.text((22, 14), 'B', fill='white')
        return img

    def minimize_to_tray(self):
        """最小化到系统托盘"""
        if not TRAY_AVAILABLE:
            messagebox.showinfo(t('提示'), t('系统托盘功能不可用（缺少 pystray 库）'))
            return
        if self.tray_icon is not None:
            return
        try:
            # 菜单文字用 lambda 动态取当前语言，切换语言后无需重建托盘图标
            menu = pystray.Menu(
                pystray.MenuItem(lambda item: t('显示主窗口'), self._tray_restore, default=True),
                pystray.MenuItem(lambda item: t('显示连接二维码'), self._tray_show_qr,
                                 enabled=lambda item: self._qr_entry_is_enabled()),
                pystray.MenuItem(lambda item: t('退出程序'), self._tray_quit)
            )
            self.tray_icon = pystray.Icon(
                'baibian_controller',
                self._create_tray_image(),
                t('百变控制器服务端'),
                menu
            )
            # pystray.run() 会阻塞，放到子线程
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
            self.root.withdraw()  # 隐藏主窗口
        except Exception as e:
            log(f'[托盘] 启动失败: {e}')
            messagebox.showerror(t('错误'), t('最小化到托盘失败:\n{err}', err=e))
            self.tray_icon = None

    def _tray_restore(self, icon=None, item=None):
        """从托盘恢复主窗口"""
        self.root.after(0, self.restore_from_tray)

    def _tray_show_qr(self, icon=None, item=None):
        """从托盘打开扫码连接窗口（已连接时兜底提示）"""
        def action():
            self.restore_from_tray()
            if connected_clients > 0:
                # 托盘菜单项已置灰，这里兜底处理点击与连接状态变化的竞态
                messagebox.showinfo(t('提示'), t('已有设备连接。\n请先在主窗口断开当前设备，再显示连接二维码。'))
                print('[扫码] 托盘请求被拒绝：已有设备连接')
                return
            self.open_qr_window()
        self.root.after(0, action)

    def restore_from_tray(self):
        """恢复主窗口并停止托盘图标"""
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _tray_quit(self, icon=None, item=None):
        """从托盘菜单退出程序"""
        self.root.after(0, self._quit_from_tray)

    def _quit_from_tray(self):
        """执行退出（由托盘菜单触发）"""
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.on_close()

    def on_close(self):
        """关闭窗口"""
        # 停止托盘图标
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        # 先销毁宝剑光标窗口
        global sword_cursor_window, double_mouse_enabled
        double_mouse_enabled = False
        if sword_cursor_window:
            try:
                sword_cursor_window.destroy()
            except Exception:
                pass
            sword_cursor_window = None

        if self.ble_peripheral:
            try:
                self.ble_peripheral.stop()
            except Exception:
                pass
        self.stop_server()
        self.root.destroy()

    def run(self):
        """运行GUI"""
        self.root.mainloop()


def init_language():
    """启动时确定界面语言：优先配置文件，其次跟随系统语言"""
    code = system_language()
    try:
        config = _read_config_file() or {}
        saved = config.get('lang')
        if saved:
            code = saved
    except Exception:
        pass
    set_language(code)


if __name__ == "__main__":
    app = TPadServerGUI()
    app.run()
