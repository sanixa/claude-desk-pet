# 多来源桌宠悬浮窗（基于 claude-desk-pet 的 pet.pyw，MIT）
# 每个 agent 把自己的状态写进 <运行目录>/sessions/*.json：
#   {"state": "...", "text": "...", "project": "...", "ts": 1700000000000, "sound": "done", "source": "cursor"}
# source 省略时按文件名前缀判断（cursor-*.json / opencode-*.json），都对不上就当 claude。
# 同时有多个来源在跑时：刚进入“要你看一下”的状态优先上镜，否则显示最近有动作的那个，气泡前面标来源。
# 用法：pythonw pet-multi.pyw <运行目录>
import ctypes
import ctypes.wintypes as wt
import glob
import http.server
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import winsound

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
SOUNDS = os.path.join(os.path.dirname(HERE), 'sounds')
RUN_DIR = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.expanduser('~'), '.claude', 'desk-pet')
SESSIONS = os.path.join(RUN_DIR, 'sessions')
SETTINGS = os.path.join(RUN_DIR, 'settings.json')
OFF_FLAG = os.path.join(RUN_DIR, 'off')   # 手动退出的记号：排程工作看到它就不叫了

# 只允许开一个桌宠：占住 47321。这是官方桌宠用的同一个端口，占住它，插件自己那只就起不来。
LOCK_PORT = 47321


def kill_legacy_pet():
    """官方桌宠已经在跑的话把它收掉：只认命令行里有 pet.pyw、又不是本程序的 python 进程。"""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe'\" | "
          "Where-Object { $_.CommandLine -like '*pet.pyw*' -and $_.CommandLine -notlike '*pet-multi*' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }")
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                             capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout
        return bool(out.strip())
    except Exception:
        return False


def take_lock():
    for first_try in (True, False):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(('127.0.0.1', LOCK_PORT))
            return s
        except OSError:
            s.close()
            if first_try and kill_legacy_pet():
                time.sleep(1.5)
                continue
            sys.exit(0)  # 已经有一只多来源桌宠在跑了


_lock = take_lock()

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

# 状态 → 立绘
SPRITES = {
    'thinking': 'smile-closed',
    'tool': 'typing',
    'reading': 'notes',
    'waiting': 'knock',
    'celebrate': 'confetti',
    'idle': 'smile',
    'error': 'panic',
    'aborted': 'guilty',
    'stone': 'stone',
}
SIZES = {'小': 140, '中': 190, '大': 250}  # 角色高度（100% 缩放下的像素）
IDLE_AFTER = 10 * 60  # 等你回复超过 10 分钟就开始发呆
ORANGE = (232, 116, 59, 255)   # 气泡描边
CREAM = (255, 250, 243, 255)   # 气泡底色
INK = (58, 42, 26, 255)        # 气泡文字
ANIMATED = {'thinking', 'tool', 'reading'}  # 这些状态下，台词末尾的“…”会变成跳动的点点点
DOTS = '...'
SS = 4  # 气泡先按 4 倍大小画再缩小，圆角和尾巴的边缘更平滑
HOP = 14  # 换状态时跳起的高度
BOB = 3   # 平时上下晃动的最大幅度
GAP = 4   # 跳到最高时，头顶和气泡尖之间至少留这么多

# ---------- 多来源 ----------
SOURCE_LABEL = {'claude': 'Claude', 'cursor': 'Cursor', 'opencode': 'opencode'}
SOURCE_PROC = {'claude': 'claude.exe', 'cursor': 'cursor.exe'}
HOST_PROCS = ('claude.exe', 'cursor.exe')          # 这些都没在跑，桌宠就自己退出
ATTENTION = {'waiting', 'celebrate', 'error', 'aborted', 'stone'}  # “要你看一下”的状态
STICKY = 12        # 某个来源刚进入上面这些状态，先把镜头给它这么多秒
LIVE_TTL = 30 * 60  # 超过这么久没更新的来源，不再参与显示
SOUND_GAP = 1.2    # 两次提示音之间至少隔这么久，几个来源同时收工不会叠三声

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32


# ---------- 分层窗口（逐像素透明） ----------
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG), ('biPlanes', wt.WORD),
                ('biBitCount', wt.WORD), ('biCompression', wt.DWORD), ('biSizeImage', wt.DWORD),
                ('biXPelsPerMeter', wt.LONG), ('biYPelsPerMeter', wt.LONG), ('biClrUsed', wt.DWORD),
                ('biClrImportant', wt.DWORD)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [('BlendOp', ctypes.c_ubyte), ('BlendFlags', ctypes.c_ubyte),
                ('SourceConstantAlpha', ctypes.c_ubyte), ('AlphaFormat', ctypes.c_ubyte)]


GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
ULW_ALPHA = 2
GA_ROOT = 2
HWND_TOPMOST = -1
GW_HWNDNEXT = 2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010   # 抢回最上层不要顺手偷走焦点

# 64 位 Python 下句柄是指针大小，必须声明类型，否则会被截断成 32 位
user32.GetDC.restype = wt.HDC
user32.GetDC.argtypes = [wt.HWND]
user32.GetAncestor.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.SetWindowPos.restype = wt.BOOL
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.GetTopWindow.restype = wt.HWND
user32.GetTopWindow.argtypes = [wt.HWND]
user32.GetWindow.restype = wt.HWND
user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
user32.GetWindowLongW.restype = wt.LONG
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowLongW.restype = wt.LONG
user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, wt.LONG]
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
                                       ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION),
                                       wt.DWORD]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE,
                                   wt.DWORD]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]


class Layered:
    """用 UpdateLayeredWindow 把一张 RGBA 图贴到窗口上：每个像素有自己的透明度，边缘不会有锯齿和毛边，
    完全透明的地方鼠标还能直接点穿。"""

    def __init__(self, widget):
        self.widget = widget
        self.screen = user32.GetDC(None)
        self.dc = gdi32.CreateCompatibleDC(self.screen)
        self.bits = ctypes.c_void_p()
        self.bmp = self.old = None
        self.size = (0, 0)

    def hwnd(self):
        # Tk 的顶层窗口是 winfo_id() 那个子窗口的外层；每次现取，防止 Tk 重建外层窗口后失效
        return user32.GetAncestor(self.widget.winfo_id(), GA_ROOT)

    def show(self, im):
        hwnd = self.hwnd()
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if not ex & WS_EX_LAYERED:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
        w, h = im.size
        if (w, h) != self.size:
            if self.bmp:
                gdi32.SelectObject(self.dc, self.old)
                gdi32.DeleteObject(self.bmp)
            bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)  # 高度取负 = 从上往下存
            self.bmp = gdi32.CreateDIBSection(self.screen, ctypes.byref(bmi), 0, ctypes.byref(self.bits), None, 0)
            self.old = gdi32.SelectObject(self.dc, self.bmp)
            self.size = (w, h)
        data = im.tobytes('raw', 'BGRa')  # Windows 要的是 BGRA 顺序、颜色预乘透明度
        ctypes.memmove(self.bits.value, data, len(data))
        user32.UpdateLayeredWindow(hwnd, self.screen, None, ctypes.byref(wt.SIZE(w, h)), self.dc,
                                   ctypes.byref(wt.POINT(0, 0)), 0, ctypes.byref(BLENDFUNCTION(0, 0, 255, 1)),
                                   ULW_ALPHA)


# ---------- 显示器 ----------
class MONITORINFO(ctypes.Structure):
    _fields_ = [('cbSize', wt.DWORD), ('rcMonitor', wt.RECT), ('rcWork', wt.RECT), ('dwFlags', wt.DWORD)]


user32.MonitorFromPoint.restype = wt.HMONITOR
user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
user32.GetMonitorInfoW.restype = wt.BOOL
user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(MONITORINFO)]


def monitor_at(x, y):
    """返回 (x, y) 所在显示器（不在任何显示器上就取最近的那个）的 (整个屏幕, 去掉任务栏的工作区)，
    都是 (左, 上, 右, 下)。"""
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    mon = user32.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)  # MONITOR_DEFAULTTONEAREST
    if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
        m, w = info.rcMonitor, info.rcWork
        return (m.left, m.top, m.right, m.bottom), (w.left, w.top, w.right, w.bottom)
    full = (0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
    return full, full


# ---------- Claude 窗口 ----------
def process_name(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ''
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wt.DWORD(520)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ''
    finally:
        kernel32.CloseHandle(h)


def window_pid(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_title(hwnd):
    buf = ctypes.create_unicode_buffer(120)
    user32.GetWindowTextW(hwnd, buf, 120)
    return buf.value


def buried_under(hwnd):
    """从 z 序最上面往下走到自己，回报第一个压在上面的「普通窗」（非 topmost）。

    只认普通窗是刻意的：别人家的 topmost 窗压在上面是合理的（工作列的弹出、输入法、
    会议工具列），抢过去反而会盖住人家；真正的毛病是「明明是 topmost，却被一般窗压住」，
    或者旗标整个不见了。最小化的窗也跳过 —— 它还算 visible，但不会盖到任何东西。
    """
    me = os.getpid()
    first = None
    h = user32.GetTopWindow(None)
    for _ in range(60):
        if not h:
            break
        if h == hwnd:
            return None      # 走到自己都没遇到普通窗：没被埋
        if first is None and user32.IsWindowVisible(h) and not user32.IsIconic(h) \
                and user32.GetWindowTextLengthW(h) > 0 \
                and not user32.GetWindowLongW(h, GWL_EXSTYLE) & WS_EX_TOPMOST \
                and window_pid(h) != me:
            first = h
        h = user32.GetWindow(h, GW_HWNDNEXT)
    if first is None:
        return None
    return '%s（%s）' % (window_title(first) or '没有标题', process_name(window_pid(first)) or '?')


def agent_is_foreground():
    hwnd = user32.GetForegroundWindow()
    return bool(hwnd) and process_name(window_pid(hwnd)) in HOST_PROCS


def find_agent_window(procs):
    found = []
    PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0 \
                and process_name(window_pid(hwnd)) in procs:
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(PROC(cb), 0)
    return found[0] if found else None


def host_running():
    try:
        out = subprocess.run(['tasklist', '/NH', '/FO', 'CSV'], capture_output=True,
                             text=True, timeout=10, creationflags=0x08000000).stdout.lower()
        return any(name in out for name in HOST_PROCS)
    except Exception:
        return True


# ---------- 设置和状态文件 ----------
def load_settings():
    try:
        with open(SETTINGS, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(s):
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(SETTINGS, 'w', encoding='utf-8') as f:
            json.dump(s, f, ensure_ascii=False)
    except Exception:
        pass


def source_of(path, data):
    src = data.get('source')
    if isinstance(src, str) and src.strip():
        return src.strip().lower()
    name = os.path.basename(path)
    for known in SOURCE_LABEL:
        if name.startswith(known + '-'):
            return known
    return 'claude'  # 官方 mod 写的文件名就是会话 id，没有前缀


def read_all():
    """读所有来源的状态文件，按修改时间从旧到新排；顺手清掉两天前的旧文件。
    每项是 (修改时间, 来源, 内容, 文件路径)。"""
    out, now = [], time.time()
    for t in glob.glob(os.path.join(SESSIONS, '*.tmp')):
        try:
            if now - os.path.getmtime(t) > 3600:
                os.remove(t)   # 写一半被砍掉留下的暂存档，别一直堆着
        except OSError:
            pass
    for p in glob.glob(os.path.join(SESSIONS, '*.json')):
        try:
            mtime = os.path.getmtime(p)
            if now - mtime > 2 * 86400:
                os.remove(p)
                continue
            with open(p, 'rb') as f:
                raw = f.read()        # 一次读完就关掉：开着的时间越短，写那边越不会撞到
            data = json.loads(raw.decode('utf-8', 'replace'))
            if not isinstance(data, dict):
                continue
            out.append((mtime, source_of(p, data), data, p))
        except Exception:
            continue  # 正在被写的半截文件，下一轮再读
    out.sort(key=lambda r: r[0])
    return out


# ---------- 远端来源收集器 ----------
# 远端机器（Cursor Remote-SSH、opencode）没法直接写 Windows 的文件，所以这里开一个只听 127.0.0.1
# 的小 HTTP 服务；ssh 的 RemoteForward 把远端的 127.0.0.1:47322 接到这个端口，远端 POST 一包 JSON
# 就变成 sessions/<来源>-<id>.json。顺便把安装脚本和适配器本体也挂在同一个端口上，远端一行 curl 就装好。
# 端口可以换（共用的远端机器上 47322 可能被别人占着）：DESK_PET_PORT 或第二个命令行参数。
# 改了的话 ssh_config 的 RemoteForward 也要跟着改；发给远端的脚本里的 __PORT__ 会换成这个值。
def _collect_port():
    raw = os.environ.get('DESK_PET_PORT') or (sys.argv[2] if len(sys.argv) > 2 else '')
    try:
        return int(raw)
    except ValueError:
        return 47322


COLLECT_PORT = _collect_port()
MAX_BODY = 16 * 1024
COLLECT_LOG = os.path.join(RUN_DIR, 'collector.log')   # 来源的状态流水
EVENT_LOG = os.path.join(RUN_DIR, 'events.log')        # 稀有事件：跟流水分开，才冲不掉
STANDALONE = os.path.dirname(HERE)
SERVE_FILES = {
    '/install': (os.path.join(STANDALONE, 'remote', 'install.sh'), 'text/x-shellscript'),
    '/fix': (os.path.join(STANDALONE, 'remote', 'fix-tunnel.sh'), 'text/x-shellscript'),
    '/opencode-pet.js': (os.path.join(STANDALONE, 'remote', 'opencode-pet.js'), 'text/javascript'),
    '/install-opencode': (os.path.join(STANDALONE, 'remote', 'install-opencode.sh'), 'text/x-shellscript'),
    # /claude-watch.py 和 /install-claude-ssh 下架了（2026-11-27 量到那只 mod 在 SSH 工作阶段
    # 不写状态，装了也没东西可读）。不认识的路径一律 404，所以远端连装都装不起来。
    '/cursor-pet.py': (os.path.join(STANDALONE, 'adapters', 'cursor-pet.py'), 'text/x-python'),
}


_log_lock = threading.Lock()   # 收集器那条线和桌宠这条线都会写
_flow = {'last': '', 'dup': 0}   # 流水：上一行是什么、后面连续重复了几次
_events = {}                     # 事件：kind → (上次写出去的时间, 省下来的次数)


def _rotate(path):
    """超过 200KB 就轮替，留一代（.old）。

    不要 remove：真正要查的事很稀少，整个删掉就什么都不剩 —— tunnel.log 同一个教训（2026-12-07）。
    """
    if os.path.exists(path) and os.path.getsize(path) > 200000:
        os.replace(path, path + '.old')


def _write(path, lines):
    os.makedirs(RUN_DIR, exist_ok=True)
    _rotate(path)
    now = time.strftime('%m-%d %H:%M:%S')
    with open(path, 'a', encoding='utf-8') as f:
        for line in lines:
            f.write('%s  %s\n' % (now, line))


def clog(line):
    """来源的状态流水。连续重复的不重复写。

    2026-12-10 量到的：80% 的行跟上一行逐字相同（光一行「在读 573456.txt」就 1430 次），
    11KB/分钟，200KB 上限 18 分钟冲掉一轮 —— 一天发生一次的事根本等不到你来看。
    所以同一行连着来只记一次，等内容变了再补一句重复了几次，信息不会掉。
    稀有的事件不走这里，走 elog 写 events.log：这边被刷成什么样都冲不到那边。
    """
    try:
        with _log_lock:
            if line == _flow['last']:
                _flow['dup'] += 1
                return
            pending = _flow['dup']
            _flow['last'], _flow['dup'] = line, 0
            _write(COLLECT_LOG, (['（上面那行又重复了 %d 次）' % pending] if pending else []) + [line])
    except Exception:
        pass


def clog_flush():
    """把攒着的重复次数写出去。

    不然来源一安静下来，最后那一串重复要等到下一笔状态进来才会被记 —— 行程先结束的话
    就谁也看不到了。桌宠那边每 30 秒叫一次（watch_hosts）。
    """
    try:
        with _log_lock:
            if _flow['dup']:
                _write(COLLECT_LOG, ['（上面那行又重复了 %d 次）' % _flow['dup']])
                _flow['dup'] = 0
    except Exception:
        pass


def elog(line, kind=None, gap=60):
    """稀有事件写自己的档：收集器起来了、拒掉一笔、桌宠掉出最上层这类。

    跟流水分开是重点 —— 流水会被来源刷爆（见 clog），事件档一天也写不了几行，
    所以要查的时候它还在。给了 kind 的话，同一种在 gap 秒内只记一行，省下来的次数
    下次一起报：像「拒掉一笔」这种撞档错误会一阵一阵来，一次一行照样会把档刷掉。
    """
    try:
        with _log_lock:
            extra = ''
            if kind:
                at, n = _events.get(kind, (0.0, 0))
                now = time.time()
                if now - at < gap:
                    _events[kind] = (at, n + 1)
                    return
                if n:
                    extra = '（上次之后同一种又 %d 次）' % n
                _events[kind] = (now, 0)
            _write(EVENT_LOG, [line + extra])
    except Exception:
        pass


def clean(value, limit):
    s = '' if value is None else str(value)
    s = ''.join(ch for ch in s if ch >= ' ')  # 控制字符会把气泡画坏
    return s.strip()[:limit]


_write_lock = threading.Lock()   # 收集器是多线程的，同一个会话别两条线一起写


def _save(path, record):
    """把状态落地。撞档就短暫重试，回传试了几次。

    Windows 上 os.replace 盖不过「别的行程正开着的档」：桌宠每秒都在读 sessions/*.json，
    Python 的 open 没给 FILE_SHARE_DELETE，所以刚好撞上就是 WinError 5；防毒扫到那个档
    也会变 WinError 32。读的那一下只有几毫秒，所以等一下再试就过了 —— 2026-12-10 实测
    13 分钟内撞了 9 次，每次都是这样掉掉的。
    .tmp 带上线程 id：不然两条线同时进来会写同一个暂存档（那是 Errno 13 的来源）。
    """
    tmp = '%s.%d.tmp' % (path, threading.get_ident())
    last = None
    with _write_lock:
        for n in range(1, 7):          # 最多 6 次，等 0.02~0.12 秒，总共不到半秒
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(record, f, ensure_ascii=False)
                os.replace(tmp, path)
                return n
            except OSError as err:
                last = err
                time.sleep(0.02 * n)
        try:
            os.remove(tmp)             # 别留一地 .tmp
        except OSError:
            pass
    raise last


def _drop(path):
    """清掉状态档，一样会撞档（桌宠正在读），所以也要重试。"""
    for n in range(1, 7):
        try:
            os.remove(path)
            return n
        except FileNotFoundError:
            return n                   # 本来就没有，算清掉了
        except OSError:
            time.sleep(0.02 * n)
    return 0                           # 清不掉：留给两天后的自动清理


def accept(payload):
    """把收到的 JSON 落成状态文件，回一句给日志看的话；格式不对就抛 ValueError。
    对面是远端机器，所有字段都当不可信：来源要在白名单里、id 过滤成安全文件名、文字截短。"""
    if not isinstance(payload, dict):
        raise ValueError('不是 JSON 物件')
    source = clean(payload.get('source'), 20).lower()
    if source not in SOURCE_LABEL:
        raise ValueError('不认识的 source=%r' % source)
    sid = re.sub(r'[^A-Za-z0-9._-]', '_', clean(payload.get('id'), 60)) or 'default'
    path = os.path.join(SESSIONS, '%s-%s.json' % (source, sid))
    os.makedirs(SESSIONS, exist_ok=True)
    if payload.get('gone'):
        if not _drop(path):
            elog('清不掉 %s（一直被占着）' % os.path.basename(path), kind='清不掉状态档')
        return '%s-%s 结束，清掉状态' % (source, sid)
    state = clean(payload.get('state'), 20)
    if state not in SPRITES:
        state = 'waiting'
    record = {
        'source': source,
        'state': state,
        'text': clean(payload.get('text'), 120) or '在干活…',
        'project': clean(payload.get('project'), 40),
        'ts': int(time.time() * 1000),   # 用本机时间：远端时钟跑掉也不会排错顺序
        'sound': payload.get('sound') if payload.get('sound') in ('done', 'error') else None,
        'remote': True,
    }
    tries = _save(path, record)   # 写不进去会抛 OSError，do_POST 那边回 503
    if tries > 1:
        elog('状态档撞档，第 %d 次才写进去（%s）' % (tries, os.path.basename(path)),
             kind='状态档撞档', gap=300)
    return '%s-%s → %s / %s' % (source, sid, state, record['text'])


class Collector(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def reply(self, code, body, ctype='application/json'):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype + '; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        served = SERVE_FILES.get(self.path.split('?')[0])
        if served:
            try:
                with open(served[0], 'rb') as f:
                    body = f.read().replace(b'\r\n', b'\n')   # 远端是 Linux，别带 CRLF
                self.reply(200, body.replace(b'__PORT__', str(COLLECT_PORT).encode()), served[1])
                return
            except OSError as err:
                elog('给不出 %s：%s' % (self.path, err), kind='给不出档案')
                self.reply(404, {'ok': False})
                return
        if self.path.split('?')[0] not in ('/', ''):
            # 不认识的路径一定要 404：回 200 的话，远端 `curl … | sh` 会把这段 JSON 当指令跑
            self.reply(404, {'ok': False, 'error': 'no such file'})
            return
        self.reply(200, {'ok': True, 'pet': 'alive'})   # 远端拿这个确认隧道通了

    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length') or 0)
            if not 0 < size <= MAX_BODY:
                self.close_connection = True   # 没读 body，这条连接不能再用
                raise ValueError('body 长度 %s 不合规' % size)
            note = accept(json.loads(self.rfile.read(size).decode('utf-8', 'replace')))
        except OSError as err:
            # 这是我们自己写不进去，不是对面送错 —— 回 400 会让远端以为是它的错，查错方向就歪了
            elog('状态档写不进去（重试完还是不行）：%s' % err, kind='状态档写不进去')
            self.reply(503, {'ok': False, 'error': 'cannot write state'})
            return
        except Exception as err:
            elog('拒掉一笔：%s' % err, kind='拒掉一笔')
            self.reply(400, {'ok': False, 'error': str(err)})
            return
        clog(note)
        self.reply(200, {'ok': True})

    def log_message(self, *a):
        pass    # pythonw 没有 stderr，默认的访问日志会炸


def start_collector():
    try:
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', COLLECT_PORT), Collector)
    except OSError as err:
        elog('收集器起不来（%d 被占用？）：%s' % (COLLECT_PORT, err))
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    elog('收集器在 127.0.0.1:%d 等远端来报' % COLLECT_PORT)
    return srv


# ---------- 画图 ----------
def prepare(path, height):
    """缩放立绘。先换成预乘透明度再缩放，半透明的发丝边缘不会混进透明像素里的杂色。"""
    im = Image.open(path).convert('RGBA')
    w = round(im.width * height / im.height)
    return im.convert('RGBa').resize((w, height), Image.LANCZOS).convert('RGBA')


def load_font(px):
    fonts = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')
    for name, index in (('msyh.ttc', 1), ('msyh.ttc', 0), ('msyh.ttf', 0), ('simhei.ttf', 0)):
        try:
            return ImageFont.truetype(os.path.join(fonts, name), px, index=index)
        except OSError:
            continue
    try:
        return ImageFont.load_default(px)
    except TypeError:  # Pillow 10.1 以前不支持指定大小
        return ImageFont.load_default()


def fit_text(text, max_w, measure):
    """文字太长就从中间省略，保留开头（“在改”）和结尾（扩展名）。"""
    if measure(text) <= max_w:
        return text
    head, tail = len(text) // 2, len(text) - len(text) // 2
    while head + tail > 1:
        if head >= tail:
            head -= 1
        else:
            tail -= 1
        cut = text[:head] + '…' + text[len(text) - tail:]
        if measure(cut) <= max_w:
            return cut
    return '…'


class Pet:
    def __init__(self):
        self.settings = load_settings()
        self.root = tk.Tk()
        self.root.title('Claude 桌宠')
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)
        self.scale = self.root.winfo_fpixels('1i') / 96

        # 画面全部由 Layered 贴上去，这个画布只用来接收鼠标事件
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bd=0)
        self.canvas.pack()
        self.font = ('Microsoft YaHei UI', 10)  # 右键菜单用

        self.state, self.text, self.project = 'waiting', '我来啦～', ''
        self.source = ''
        self.state_since = time.time()
        self.live = []            # 这一轮读到的所有在线来源
        self.seen = {}            # 状态文件 → 上次处理过的修改时间
        self.shown_key = None     # 现在显示的是哪个文件的哪一版
        self.primary = None       # 镜头给谁（状态文件路径）
        self.sticky_path = None   # 刚喊过你的那个来源
        self.sticky_until = 0
        self.last_sound = 0
        self.first_scan = True    # 刚启动时不重播旧提示音
        self.hop_at = time.time()
        self.hidden = False
        self.dormant = False      # 没有 agent 在跑：退场，但行程留着等它们回来
        self.was_buried = False   # 上一轮有没有被压住（只在「刚被压住」那一刻记日志）
        self.drag = None
        self.last_alive = time.time()
        self.last_frame = None

        self.build()
        self.place_window()
        self.make_menu()
        self.root.update_idletasks()
        self.layer = Layered(self.root)

        self.canvas.bind('<ButtonPress-1>', self.on_press)
        self.canvas.bind('<B1-Motion>', self.on_drag)
        self.canvas.bind('<ButtonRelease-1>', self.on_release)
        self.canvas.bind('<Double-Button-1>', self.on_double)
        self.canvas.bind('<Button-3>', lambda e: self.menu.tk_popup(e.x_root, e.y_root))

        self.poll()
        self.animate()
        self.watch_focus()
        self.watch_hosts()
        self.watch_top()

    # ---------- 布局 ----------
    def build(self):
        s = self.scale
        h = round(SIZES.get(self.settings.get('size', '中'), 190) * s)
        self.sprites = {state: prepare(os.path.join(HERE, 'sprites', name + '.png'), h)
                        for state, name in SPRITES.items()}
        self.char_h = h
        self.char_w = max(im.width for im in self.sprites.values())
        self.W = max(self.char_w, round(190 * s))
        # 气泡在最上面，下面给跳跃和晃动留够空间，角色怎么动都碰不到气泡，也不会出窗口底边
        self.bubble_bottom = round(38 * s)
        self.tail_tip = self.bubble_bottom + round(10 * s)
        self.rest_y = self.tail_tip + round((GAP + HOP + BOB) * s)  # 静止时立绘顶边的位置
        self.H = self.rest_y + h + round(BOB * s)
        self.pfont = load_font(round(10 * 96 / 72 * s))  # 10 磅
        self.canvas.config(width=self.W, height=self.H)
        self.draw_bubble()

    def draw_bubble(self):
        """按当前台词排好气泡：算出文字和气泡的位置，画好不带文字的气泡底图。"""
        s, measure = self.scale, self.pfont.getlength
        pad = round(10 * s)
        max_w = self.W - 2 * pad - 4
        state = self.effective_state()
        text, self.dots_base = self.display_text(), None
        if state in ANIMATED and (text.endswith('…') or text == '思考中'):
            # 末尾的省略号换成一跳一跳的点点点；文字左对齐，按三个点的宽度留好位置，点数变化时文字不会左右晃
            self.dots_base = fit_text(text.rstrip('…'), max_w - measure(DOTS), measure)
            text = self.dots_base + DOTS
        else:
            text = fit_text(text, max_w, measure)
        text_w = measure(text)
        self.bubble_state = state
        self.bubble_text = text
        self.text_x = self.W / 2 - text_w / 2
        x0 = max(1, math.floor(self.text_x) - pad)
        x1 = min(self.W - 2, math.ceil(self.text_x + text_w) + pad)
        self.bubble_bg = self.bubble_image(x0, x1)
        self.bubble_cache = {}

    def bubble_image(self, x0, x1):
        s = self.scale
        y0, y1, tip = 2, self.bubble_bottom, self.tail_tip
        lw = max(2, round(2 * s))
        r = round(12 * s)
        cx, half = self.W / 2, 6 * s
        big = Image.new('RGBA', (self.W * SS, (tip + 2) * SS), (0, 0, 0, 0))
        d = ImageDraw.Draw(big)

        def k(*pts):
            return [(x * SS, y * SS) for x, y in pts]

        # 尾巴是个倒三角：先画橙色的外轮廓，再在里面画一个往里缩了一圈描边宽度的奶油色三角
        slope = half / (tip - y1)                              # 尾巴斜边每往下 1 像素，往里收多少
        inner_tip = tip - lw * math.hypot(1, slope) / slope    # 三角往里缩 lw 后，尖端上移的距离
        top = y1 - lw                                          # 内三角的上边藏进气泡里，和底色连成一片
        d.rounded_rectangle(k((x0, y0), (x1, y1)), radius=r * SS, fill=ORANGE)
        d.polygon(k((cx - half - lw * slope, y1 - lw), (cx + half + lw * slope, y1 - lw), (cx, tip)), fill=ORANGE)
        d.rounded_rectangle(k((x0 + lw, y0 + lw), (x1 - lw, y1 - lw)), radius=(r - lw) * SS, fill=CREAM)
        d.polygon(k((cx - (inner_tip - top) * slope, top), (cx + (inner_tip - top) * slope, top), (cx, inner_tip)),
                  fill=CREAM)
        return big.convert('RGBa').resize((self.W, tip + 2), Image.BOX).convert('RGBA')

    def bubble_with(self, text):
        im = self.bubble_cache.get(text)
        if im is None:
            im = self.bubble_bg.copy()
            ImageDraw.Draw(im).text((self.text_x, round(20 * self.scale)), text, font=self.pfont, fill=INK,
                                    anchor='lm')
            self.bubble_cache[text] = im
        return im

    def render(self, state, y, text):
        key = (state, y, text, id(self.bubble_bg))
        if key == self.last_frame:
            return
        self.last_frame = key
        frame = Image.new('RGBA', (self.W, self.H), (0, 0, 0, 0))
        sprite = self.sprites[state]
        frame.alpha_composite(sprite, (self.W // 2 - sprite.width // 2, max(0, y)))
        frame.alpha_composite(self.bubble_with(text), (0, 0))
        self.layer.show(frame)

    def display_text(self):
        text = '在发呆～ zZ' if self.effective_state() == 'idle' else self.text
        return self.prefix() + text

    def prefix(self):
        """同时有好几个来源在跑的时候，气泡前面标一下现在说话的是谁。"""
        if len(self.live) < 2 or not self.source:
            return ''
        label = SOURCE_LABEL.get(self.source, self.source)
        if self.project and sum(1 for r in self.live if r[1] == self.source) > 1:
            label = '%s/%s' % (label, self.project)  # 同一个来源开了好几个会话，再标上项目
        return label + ' · '

    def effective_state(self):
        if self.state == 'waiting' and time.time() - self.state_since > IDLE_AFTER:
            return 'idle'
        return self.state

    def place_window(self, x=None, y=None):
        if x is None:
            x, y = self.settings.get('x'), self.settings.get('y')
        if not isinstance(x, int) or not isinstance(y, int):
            # 第一次打开：主显示器（坐标原点所在的那块）工作区的右下角
            _, (left, top, right, bottom) = monitor_at(0, 0)
            x, y = right - self.W - round(40 * self.scale), bottom - self.H
        # 拉回到窗口中心所在（或最近）的那块显示器里，副屏拔掉之后也不会跑到看不见的地方
        (left, top, right, bottom), _ = monitor_at(x + self.W // 2, y + self.H // 2)
        x = min(max(left, x), right - self.W)
        y = min(max(top, y), bottom - self.H)
        self.root.geometry(f'{self.W}x{self.H}+{x}+{y}')

    def quit_pet(self):
        """手动退出：留个记号再关。

        排程工作每 10 分钟会叫一次 start-pet.cmd，没有这个记号的话「退出」只是隐藏十分钟。
        自己再跑一次 start-pet.cmd（不带 auto）就会清掉记号。
        看守和它的 ssh 一起收 —— 说要退出却留着一条连到公司机器的 ssh，那才奇怪。
        """
        try:
            with open(OFF_FLAG, 'w', encoding='utf-8') as f:
                f.write(time.strftime('%Y-%m-%d %H:%M:%S'))
        except OSError:
            pass
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe' "
              "or Name='ssh.exe'\" | Where-Object { $_.CommandLine -like '*tunnel.pyw*' -or "
              "($_.Name -eq 'ssh.exe' -and $_.CommandLine -like '*desk-pet-*') } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
        try:
            subprocess.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True,
                           timeout=20, creationflags=0x08000000)
        except Exception:
            pass
        self.root.destroy()

    def make_menu(self):
        self.menu = tk.Menu(self.root, tearoff=0, font=self.font)
        size_menu = tk.Menu(self.menu, tearoff=0, font=self.font)
        self.size_var = tk.StringVar(value=self.settings.get('size', '中'))
        for name in SIZES:
            size_menu.add_radiobutton(label=name, variable=self.size_var, value=name, command=self.resize)
        self.menu.add_cascade(label='大小', menu=size_menu)
        src_menu = tk.Menu(self.menu, tearoff=0, font=self.font)
        self.filter_var = tk.StringVar(value=self.settings.get('sourceFilter', '全部'))
        for value in ('全部',) + tuple(SOURCE_LABEL):
            src_menu.add_radiobutton(label=SOURCE_LABEL.get(value, value), variable=self.filter_var,
                                     value=value, command=self.set_filter)
        self.menu.add_cascade(label='只看来源', menu=src_menu)
        self.hide_var = tk.BooleanVar(value=self.settings.get('hideOnFocus', False))
        self.menu.add_checkbutton(label='切到 Claude / Cursor 时自动隐藏', variable=self.hide_var,
                                  command=self.toggle_hide)
        self.sound_var = tk.BooleanVar(value=self.settings.get('sound', True))
        self.menu.add_checkbutton(label='提示音', variable=self.sound_var, command=self.toggle_sound)
        # 状态栏语言：插件那边读 settings.json 的 lang，下一次刷新状态栏时生效
        lang_menu = tk.Menu(self.menu, tearoff=0, font=self.font)
        self.lang_var = tk.StringVar(value=self.settings.get('lang', 'auto'))
        for value, label in (('auto', '跟随系统 / Auto'), ('zh', '中文'), ('en', 'English')):
            lang_menu.add_radiobutton(label=label, variable=self.lang_var, value=value, command=self.set_lang)
        self.menu.add_cascade(label='状态栏语言 / Language', menu=lang_menu)
        self.menu.add_separator()
        self.menu.add_command(label='退出桌宠', command=self.quit_pet)

    def resize(self):
        self.settings['size'] = self.size_var.get()
        save_settings(self.settings)
        bottom_x = self.root.winfo_x() + self.W // 2
        bottom_y = self.root.winfo_y() + self.H
        self.build()
        self.place_window(bottom_x - self.W // 2, bottom_y - self.H)  # 脚底位置不变，变大后超出屏幕就挪回来

    def toggle_hide(self):
        self.settings['hideOnFocus'] = self.hide_var.get()
        save_settings(self.settings)

    def set_filter(self):
        self.settings['sourceFilter'] = self.filter_var.get()
        save_settings(self.settings)
        self.seen.clear()          # 重新认一遍，马上切到选中的来源
        self.shown_key = None
        self.sticky_until = 0

    def toggle_sound(self):
        self.settings['sound'] = self.sound_var.get()
        save_settings(self.settings)

    def set_lang(self):
        self.settings['lang'] = self.lang_var.get()
        save_settings(self.settings)

    # ---------- 鼠标 ----------
    def on_press(self, e):
        self.drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def on_drag(self, e):
        if self.drag:
            self.root.geometry(f'+{e.x_root - self.drag[0]}+{e.y_root - self.drag[1]}')

    def on_release(self, e):
        self.drag = None
        self.settings['x'], self.settings['y'] = self.root.winfo_x(), self.root.winfo_y()
        save_settings(self.settings)

    def on_double(self, e):
        # 双击：把现在说话的那个来源的窗口叫到前台
        proc = SOURCE_PROC.get(self.source)
        hwnd = find_agent_window((proc,) if proc else HOST_PROCS)
        if hwnd:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)

    # ---------- 循环 ----------
    def poll(self):
        try:
            self.scan()
            # 休眠中又有来源发状态：马上醒，不用等 watch_hosts 那 30 秒一轮
            if self.dormant and any(time.time() - r[0] < 300 for r in self.live):
                self.dormant = False
                self.last_alive = time.time()
        except Exception:
            pass  # 读状态出任何问题都不能让桌宠停住
        self.root.after(250, self.poll)

    def scan(self):
        now = time.time()
        wanted = self.filter_var.get()
        self.live = [r for r in read_all() if now - r[0] < LIVE_TTL and wanted in ('全部', r[1])]
        alive = {r[3] for r in self.live}
        for gone in [p for p in self.seen if p not in alive]:
            self.seen.pop(gone, None)

        for mtime, source, data, path in self.live:   # 这一轮有更新的来源：决定提示音和镜头
            if self.seen.get(path) == mtime:
                continue
            self.seen[path] = mtime
            if data.get('state') in ATTENTION:
                self.sticky_path, self.sticky_until = path, now + STICKY
            sound = data.get('sound')
            if sound in ('done', 'error') and self.sound_var.get() and not self.first_scan \
                    and now - self.last_sound > SOUND_GAP:
                self.last_sound = now
                try:
                    winsound.PlaySound(os.path.join(SOUNDS, sound + '.wav'),
                                       winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                except Exception:
                    pass
        self.first_scan = False

        pick = None
        if now < self.sticky_until:
            pick = next((r for r in self.live if r[3] == self.sticky_path), None)
        if pick is None and self.live:
            pick = self.live[-1]  # 最近有动作的那个
        if pick is not None:
            self.show(pick)
        elif self.effective_state() != self.bubble_state:  # 等太久，进入发呆
            self.draw_bubble()

    def show(self, record):
        mtime, source, data, path = record
        state = data.get('state', 'waiting')
        if state not in SPRITES:
            state = 'waiting'
        if (path, mtime) == self.shown_key:
            if self.effective_state() != self.bubble_state:  # 等太久，进入发呆
                self.draw_bubble()
            return
        self.shown_key = (path, mtime)
        if (path, state) != (self.primary, self.state):      # 换人或换状态：小跳一下、发呆计时重来
            self.hop_at = self.state_since = time.time()
        self.primary, self.source = path, source
        self.state, self.text = state, data.get('text', '')
        self.project = data.get('project', '')
        self.draw_bubble()

    def animate(self):
        t = time.time()
        st = self.effective_state()
        s = self.scale
        if st == 'stone':
            bob = 0
        elif st == 'tool':
            bob = 2.5 * math.sin(t * 9)   # 敲键盘：快速小幅抖动
        elif st == 'error':
            bob = 2 * math.sin(t * 25)    # 慌张：发抖
        else:
            bob = 3 * math.sin(t * 2.2)   # 平时：慢慢呼吸
        since = t - self.hop_at
        hop = -HOP * math.sin(since / 0.28 * math.pi) if since < 0.28 else 0  # 换状态时小跳一下
        y = self.rest_y + round((bob + hop) * s)
        text = self.bubble_text
        if self.dots_base is not None:
            # “思考中…” 这类进行中的台词，后面的点点点一跳一跳
            text = self.dots_base + '.' * (int(t * 2.5) % 3 + 1)
        if not self.hidden:
            self.render(st, y, text)
        self.root.after(33, self.animate)

    def watch_focus(self):
        should_hide = self.dormant or (self.hide_var.get() and agent_is_foreground()
                                       and self.drag is None)
        if should_hide and not self.hidden:
            self.root.withdraw()
            self.hidden = True
        elif not should_hide and self.hidden:
            self.root.deiconify()
            self.raise_top()   # 不能用 attributes('-topmost', True)：Tk 自己记着「已经是了」，会不做事
            self.hidden = False
            self.last_frame = None  # 重新显示后强制重画一帧
        self.root.after(300, self.watch_focus)

    def raise_top(self):
        """直接用 SetWindowPos 抢回最上层。

        不走 Tk 的 attributes('-topmost', True)：Tk 会拿自己记的值比对，觉得「已经设过了」
        就什么都不做 —— 而旗标是被外面弄掉的，Tk 并不知道。SWP_NOACTIVATE 是必须的，
        不然抢回来的同时会把焦点从你正在打字的窗抢走。
        """
        hwnd = self.layer.hwnd()
        user32.SetWindowPos(hwnd, wt.HWND(HWND_TOPMOST), 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    def watch_top(self):
        """桌宠要一直在最上层。设一次是不够的 —— 这是 2026-12-10 才查出来的毛病。

        原本只在两个时机设 `-topmost`：建窗的时候，和从隐藏回来的时候。问题是它可以在
        「一直显示着」的状态下掉掉：锁屏回来、explorer 重启、远端桌面接上又断开，
        都会让 Windows 重排 z 序；而窗从来没有被隐藏过，watch_focus 那条「重新显示就重设」
        的路径永远不会跑到，所以一掉就是掉到你自己发现为止（通常是上班机器闲置被锁屏之后）。

        这里每两秒自己查一次真正的 WS_EX_TOPMOST，而不是信 Tk 记的值。只有两种情况才动手：
        旗标不见了，或者明明还在、却被一般窗压住。压在上面的是谁会记一行 —— 下次就不用猜
        是哪个程序干的。只在「刚被压住」那一刻记，不然两秒一行会把日志刷掉。
        """
        try:
            if not self.hidden:
                hwnd = self.layer.hwnd()
                if not user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST:
                    why = '旗标整个不见了'
                else:
                    above = buried_under(hwnd)
                    why = '被压在「%s」下面' % above if above else ''
                if why:
                    self.raise_top()
                    if not self.was_buried:
                        elog('桌宠掉出最上层了（%s），抢回来' % why, kind='掉出最上层')
                    self.was_buried = True
                else:
                    self.was_buried = False
        except Exception as err:
            elog('查最上层出错：%s' % err, kind='查最上层出错')
        self.root.after(2000, self.watch_top)

    def watch_hosts(self):
        # Claude 和 Cursor 都关掉、又没有来源还在发状态，两分钟后桌宠退场。
        # 退场 ≠ 退出行程：开机自动启动时登入还没开 agent，真退出就再也回不来了。
        # 醒来由 poll() 和这里一起管（有人发状态立刻醒，纯粹开了 app 最多等 30 秒）。
        clog_flush()   # 流水攒着的重复次数，定期吐出来（来源安静下来也不会漏）
        fresh = any(time.time() - r[0] < 300 for r in self.live)
        if fresh or host_running():
            self.last_alive = time.time()
            self.dormant = False
        elif not self.dormant and time.time() - self.last_alive > 120:
            self.dormant = True
        self.root.after(30000, self.watch_hosts)


if __name__ == '__main__':
    try:
        start_collector()   # 远端来源经 ssh 隧道 POST 进来
        Pet().root.mainloop()
    except Exception:
        import traceback
        with open(os.path.join(RUN_DIR, 'pet-error.log'), 'w', encoding='utf-8') as f:
            traceback.print_exc(file=f)
