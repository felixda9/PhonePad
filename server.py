#!/usr/bin/env python3
"""PhonePad: use your phone as a trackpad and keyboard for this Windows PC.

    python server.py             start, then scan a QR code with your phone (Wi-Fi or Tailscale)
    python server.py --tailscale only reachable over Tailscale (hidden from the Wi-Fi you're on)
    python server.py --dry-run   print what would be sent instead of moving the mouse
    python server.py --port N    use another port this time

Plain Python 3.8+ on Windows. Nothing to install.
"""
import asyncio
import base64
import concurrent.futures
import ctypes
import hashlib
import json
import math
import os
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import uuid
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, 'phone.html')
CONFIG = os.path.join(HERE, 'phonepad.json')
DRY_RUN = '--dry-run' in sys.argv
TAILSCALE_ONLY = '--tailscale' in sys.argv

# --------------------------------------------------------------------------
# Windows input injection (SendInput)
# --------------------------------------------------------------------------
user32 = ctypes.WinDLL('user32', use_last_error=True)
try:
    shcore = ctypes.WinDLL('shcore')
except OSError:
    shcore = None


def _make_dpi_aware():
    # Physical pixels everywhere, so the pointer lands exactly where we put it.
    try:
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # per-monitor v2
            return
    except Exception:
        pass
    try:
        shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


_make_dpi_aware()

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = (('dx', ctypes.c_long), ('dy', ctypes.c_long), ('mouseData', ctypes.c_ulong),
                ('dwFlags', ctypes.c_ulong), ('time', ctypes.c_ulong), ('dwExtraInfo', ULONG_PTR))


class KEYBDINPUT(ctypes.Structure):
    _fields_ = (('wVk', ctypes.c_ushort), ('wScan', ctypes.c_ushort), ('dwFlags', ctypes.c_ulong),
                ('time', ctypes.c_ulong), ('dwExtraInfo', ULONG_PTR))


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (('uMsg', ctypes.c_ulong), ('wParamL', ctypes.c_ushort), ('wParamH', ctypes.c_ushort))


class _INPUTUNION(ctypes.Union):
    _fields_ = (('mi', MOUSEINPUT), ('ki', KEYBDINPUT), ('hi', HARDWAREINPUT))


class INPUT(ctypes.Structure):
    _anonymous_ = ('u',)
    _fields_ = (('type', ctypes.c_ulong), ('u', _INPUTUNION))


class POINT(ctypes.Structure):
    _fields_ = (('x', ctypes.c_long), ('y', ctypes.c_long))


class RECT(ctypes.Structure):
    _fields_ = (('left', ctypes.c_long), ('top', ctypes.c_long), ('right', ctypes.c_long), ('bottom', ctypes.c_long))


class MONITORINFO(ctypes.Structure):
    _fields_ = (('cbSize', ctypes.c_ulong), ('rcMonitor', RECT), ('rcWork', RECT), ('dwFlags', ctypes.c_ulong))



user32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = ctypes.c_uint
user32.MonitorFromPoint.argtypes = (POINT, ctypes.c_ulong)
user32.MonitorFromPoint.restype = ctypes.c_void_p
user32.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.POINTER(MONITORINFO))
user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.MapVirtualKeyW.argtypes = (ctypes.c_uint, ctypes.c_uint)
user32.MapVirtualKeyW.restype = ctypes.c_uint
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetWindowThreadProcessId.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
user32.GetKeyboardLayout.argtypes = (ctypes.c_ulong,)
user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.VkKeyScanExW.argtypes = (ctypes.c_wchar, ctypes.c_void_p)
user32.VkKeyScanExW.restype = ctypes.c_short
user32.MapVirtualKeyExW.argtypes = (ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p)
user32.MapVirtualKeyExW.restype = ctypes.c_uint
user32.SystemParametersInfoW.argtypes = (ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint)
if shcore:
    shcore.GetDpiForMonitor.argtypes = (ctypes.c_void_p, ctypes.c_int,
                                        ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint))

M_MOVE = 0x0001
M_WHEEL, M_HWHEEL = 0x0800, 0x1000
BUTTONS = {'l': (0x0002, 0x0004), 'r': (0x0008, 0x0010), 'm': (0x0020, 0x0040)}
K_EXTENDED, K_UP, K_UNICODE, K_SCANCODE = 0x0001, 0x0002, 0x0004, 0x0008

VK = {
    'backspace': 0x08, 'tab': 0x09, 'enter': 0x0D, 'shift': 0x10, 'ctrl': 0x11, 'alt': 0x12,
    'capslock': 0x14, 'esc': 0x1B, 'space': 0x20, 'pgup': 0x21, 'pgdn': 0x22, 'end': 0x23,
    'home': 0x24, 'left': 0x25, 'up': 0x26, 'right': 0x27, 'down': 0x28, 'printscreen': 0x2C,
    'insert': 0x2D, 'delete': 0x2E, 'win': 0x5B, 'menu': 0x5D,
    'mute': 0xAD, 'voldown': 0xAE, 'volup': 0xAF, 'next': 0xB0, 'prev': 0xB1, 'playpause': 0xB3,
}
VK.update({f'f{n}': 0x6F + n for n in range(1, 25)})
EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D,
                0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB3}
MEDIA_VKS = {0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB3}
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C}  # these never auto-repeat


def mouse_ev(flags, dx=0, dy=0, data=0):
    return INPUT(type=0, mi=MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0))


def cursor_pos():
    p = POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def pointer_settings():
    """Windows' pointer speed and acceleration settings, to notice when they change."""
    speed, acc = ctypes.c_int(10), (ctypes.c_int * 3)()
    try:
        user32.SystemParametersInfoW(0x0070, 0, ctypes.byref(speed), 0)  # SPI_GETMOUSESPEED
        user32.SystemParametersInfoW(0x0003, 0, acc, 0)                   # SPI_GETMOUSE
    except Exception:
        pass
    return speed.value, tuple(acc)


def measure_pointer_gain():
    """How far Windows moves the pointer per count of mouse movement (its pointer speed setting).
    Found by nudging the pointer and putting it straight back. None if something held it still."""
    if DRY_RUN:
        return 1.0
    orig = cursor_pos()
    try:
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        user32.GetMonitorInfoW(user32.MonitorFromPoint(POINT(*orig), 2), ctypes.byref(mi))
        r = mi.rcMonitor
        user32.SetCursorPos((r.left + r.right) // 2, (r.top + r.bottom) // 2)  # room on every side
        time.sleep(0.01)
        a = cursor_pos()
        send(*[mouse_ev(M_MOVE, 6, 6) for _ in range(16)])  # 96 counts, in steps like a slow swipe
        time.sleep(0.03)
        b = cursor_pos()
    finally:
        user32.SetCursorPos(*orig)
    gx, gy = (b[0] - a[0]) / 96, (b[1] - a[1]) / 96
    if 0.02 <= gx <= 8 and abs(gx - gy) <= 0.1:
        return (gx + gy) / 2
    return None


def foreground_layout():
    """Keyboard layout of the window in front (AZERTY, QWERTY...)."""
    try:
        return user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)) \
            or user32.GetKeyboardLayout(0)
    except Exception:
        return None


def key_ev(vk, up=False):
    """A key press as a real keyboard sends it: by scan code, which games read too."""
    flags = K_UP if up else 0
    if vk in MEDIA_VKS:  # media keys work best by their virtual key
        return INPUT(type=1, ki=KEYBDINPUT(vk, user32.MapVirtualKeyW(vk, 0) & 0xFF,
                                           flags | K_EXTENDED, 0, 0))
    sc = user32.MapVirtualKeyExW(vk, 4, foreground_layout())  # MAPVK_VK_TO_VSC_EX: E0 prefix in the high byte
    if vk in EXTENDED_VKS or (sc >> 8) in (0xE0, 0xE1):
        flags |= K_EXTENDED
    if sc & 0xFF:
        flags |= K_SCANCODE
    return INPUT(type=1, ki=KEYBDINPUT(vk, sc & 0xFF, flags, 0, 0))


def typematic():
    """This PC's own key-repeat settings (Settings > Keyboard): (delay, interval) in seconds."""
    d, s = ctypes.c_uint(1), ctypes.c_uint(31)
    try:
        user32.SystemParametersInfoW(0x0016, 0, ctypes.byref(d), 0)  # SPI_GETKEYBOARDDELAY: 0..3
        user32.SystemParametersInfoW(0x000A, 0, ctypes.byref(s), 0)  # SPI_GETKEYBOARDSPEED: 0..31
    except Exception:
        pass
    return 0.25 * (min(d.value, 3) + 1), 1 / (2.5 + 27.5 * min(s.value, 31) / 31)


def unicode_ev(unit, up=False):
    return INPUT(type=1, ki=KEYBDINPUT(0, unit, K_UNICODE | (K_UP if up else 0), 0, 0))


def send(*events):
    if not events or DRY_RUN:
        return len(events)
    arr = (INPUT * len(events))(*events)
    return user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def tap_events(vk):
    return [key_ev(vk), key_ev(vk, True)]


def text_events(s):
    """Type any text, whatever keyboard layout the PC uses."""
    out = []
    for ch in s:
        if ch == '\r':
            continue
        if ch == '\n':
            out += tap_events(VK['enter'])
        elif ch == '\t':
            out += tap_events(VK['tab'])
        else:
            b = ch.encode('utf-16-le')
            for i in range(0, len(b), 2):
                unit = b[i] | (b[i + 1] << 8)
                out += [unicode_ev(unit), unicode_ev(unit, True)]
    return out


def vk_for_char(ch):
    """(vk, needs_shift) for a character on the layout of the window in front, or None."""
    if len(ch) != 1:
        return None
    if ch.isascii() and ch.isalpha():
        return ord(ch.upper()), ch.isupper()
    if ch.isascii() and ch.isdigit():
        return ord(ch), False
    if ch == ' ':
        return 0x20, False
    try:
        tid = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
        r = user32.VkKeyScanExW(ch, user32.GetKeyboardLayout(tid))
    except Exception:
        return None
    if r == -1:
        return None
    return r & 0xFF, bool(r & 0x100)


def vk_for_name(name):
    if name in VK:
        return VK[name]
    r = vk_for_char(name)
    return r[0] if r else None


class Controller:
    """Turns phone messages into real mouse and keyboard input."""

    def __init__(self):
        self.keys = {}          # key name -> vk, held down for the phone
        self.repeat = None      # (key name, timer) of the key auto-repeating, like a real keyboard
        self.buttons = set()    # mouse buttons held down for the phone
        self.last_move = 0.0
        self.mon = None
        self.rect = (0, 0, 1, 1)
        self.scale = 1.0
        self.wheel_v = self.wheel_h = 0.0
        self.last_wheel = 0.0
        self.rx = self.ry = 0.0  # movement not sent yet (less than one count)
        self.gain = None         # pixels per count of mouse movement on this PC
        self.settings = None

    # ---- pointer ----
    def _monitor_at(self, x, y):
        h = user32.MonitorFromPoint(POINT(int(math.floor(x)), int(math.floor(y))), 2)  # nearest
        if h != self.mon:
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            user32.GetMonitorInfoW(h, ctypes.byref(mi))
            r = mi.rcMonitor
            self.rect = (r.left, r.top, r.right, r.bottom)
            dpi = 96
            if shcore:
                dx, dy = ctypes.c_uint(96), ctypes.c_uint(96)
                if shcore.GetDpiForMonitor(h, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
                    dpi = dx.value or 96
            self.scale = dpi / 96
            self.mon = h
        return self.rect

    def move(self, dx, dy):
        """Move the pointer the way the laptop's own touchpad does: by saying how far it moved.
        Everything sees that as real mouse movement, including games that turn the camera with it
        (Roblox shift lock, first-person games)."""
        now = time.monotonic()
        if now - self.last_move > 0.12:  # a new swipe
            if self.gain is None or pointer_settings() != self.settings:
                self._update_gain()
            self.rx = self.ry = 0.0
        self.last_move = now
        here = cursor_pos()
        self._monitor_at(here[0] + 0.5, here[1] + 0.5)
        # Phone px -> screen px (scaled for this display), -> counts at Windows' pointer speed.
        k = self.scale / (self.gain or 1.0)
        self.rx += dx * k
        self.ry += dy * k
        ix, iy = int(self.rx), int(self.ry)
        self.rx -= ix
        self.ry -= iy
        if ix or iy:
            send(mouse_ev(M_MOVE, ix, iy))

    def _update_gain(self):
        """Measure Windows' pointer speed (at start, and again if its setting changes), so the
        pointer goes as far as your finger says whatever that setting is."""
        st = pointer_settings()
        g = measure_pointer_gain()
        if g:
            self.gain = g
        elif self.gain is None:
            self.gain = 1.0  # something held the pointer still: a fair guess until the setting changes
        self.settings = st
        return g

    def scroll(self, h, v):
        now = time.monotonic()
        if now - self.last_wheel > 0.4:
            self.wheel_h = self.wheel_v = 0.0
        self.last_wheel = now
        self.wheel_v += v
        self.wheel_h += h
        out = []
        iv, ih = int(self.wheel_v), int(self.wheel_h)
        if iv:
            out.append(mouse_ev(M_WHEEL, data=iv))
            self.wheel_v -= iv
        if ih:
            out.append(mouse_ev(M_HWHEEL, data=ih))
            self.wheel_h -= ih
        send(*out)

    def zoom(self, n):
        n = max(-10, min(10, n))
        if not n:
            return
        hold = 'ctrl' not in self.keys
        out = [key_ev(VK['ctrl'])] if hold else []
        out += [mouse_ev(M_WHEEL, data=120 if n > 0 else -120) for _ in range(abs(n))]
        if hold:
            out.append(key_ev(VK['ctrl'], True))
        send(*out)

    def button(self, b, down):
        if b not in BUTTONS:
            return
        if down and b not in self.buttons:
            self.buttons.add(b)
            send(mouse_ev(BUTTONS[b][0]))
        elif not down and b in self.buttons:
            self.buttons.discard(b)
            send(mouse_ev(BUTTONS[b][1]))

    def click(self, b):
        if b not in BUTTONS:
            return
        self.buttons.discard(b)
        send(mouse_ev(BUTTONS[b][0]), mouse_ev(BUTTONS[b][1]))

    # ---- keyboard ----
    def key_down(self, name):
        """Hold a key until key_up: lets games see W held down, and keys combine with ctrl/alt."""
        vk = vk_for_name(name)
        if vk is None or name in self.keys:
            return
        self.keys[name] = vk
        send(key_ev(vk))
        if vk not in MODIFIER_VKS:  # like a real keyboard: the last key held starts repeating
            self._stop_repeat()
            delay, interval = typematic()
            self._repeat_after(name, delay, interval)

    def _repeat_after(self, name, wait, interval):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # not running inside the server (tests): no repeat
        self.repeat = (name, loop.call_later(wait, self._repeat_tick, name, interval))

    def _repeat_tick(self, name, interval):
        vk = self.keys.get(name)
        if vk is None:
            return
        send(key_ev(vk))  # another "down" while held, exactly what a keyboard sends
        self._repeat_after(name, interval, interval)

    def _stop_repeat(self, name=None):
        if self.repeat and (name is None or self.repeat[0] == name):
            self.repeat[1].cancel()
            self.repeat = None

    def key_up(self, name):
        self._stop_repeat(name)
        vk = self.keys.pop(name, None)
        if vk is not None:
            send(key_ev(vk, True))

    def tap(self, name, n=1):
        vk = vk_for_name(name)
        if vk is None:
            return
        n = max(1, min(int(n), 300))
        send(*(tap_events(vk) * n))

    def combo(self, names):
        vks = [(n, vk_for_name(n)) for n in names]
        if not vks or any(v is None for _, v in vks):
            return
        press = [v for n, v in vks if n not in self.keys]
        send(*([key_ev(v) for v in press] + [key_ev(v, True) for v in reversed(press)]))

    def text(self, s):
        if self.keys.keys() & {'ctrl', 'alt', 'win'}:
            # Shortcuts (Ctrl+C...) need real keys, not typed characters.
            out = []
            for ch in s:
                r = vk_for_char(ch) if ch != '\n' else (VK['enter'], False)
                if r is None:
                    out += text_events(ch)
                    continue
                vk, shift = r
                seq = tap_events(vk)
                if shift and 'shift' not in self.keys:
                    seq = [key_ev(VK['shift'])] + seq + [key_ev(VK['shift'], True)]
                out += seq
            send(*out)
        else:
            send(*text_events(s))

    def release_all(self):
        self._stop_repeat()
        out = [mouse_ev(BUTTONS[b][1]) for b in self.buttons]
        out += [key_ev(vk, True) for vk in self.keys.values()]
        self.buttons.clear()
        self.keys.clear()
        send(*out)

    # ---- messages from the phone ----
    def handle(self, m):
        t = m.get('t')
        if t == 'p':
            return json.dumps({'t': 'p', 'i': m.get('i')}).encode()
        if DRY_RUN:
            print('   ', json.dumps(m, separators=(',', ':')), flush=True)
        if t == 'm':
            dx, dy = num(m.get('x')), num(m.get('y'))
            if dx or dy:
                self.move(dx, dy)
        elif t == 's':
            self.scroll(num(m.get('x')), num(m.get('y')))
        elif t == 'b':
            self.button(m.get('b'), bool(m.get('d')))
        elif t == 'cl':
            self.click(m.get('b'))
        elif t == 'z':
            self.zoom(int(num(m.get('n'))))
        elif t == 'k':
            self.tap(str(m.get('k')), num(m.get('n', 1)) or 1)
        elif t == 'kd':
            self.key_down(str(m.get('k')))
        elif t == 'ku':
            self.key_up(str(m.get('k')))
        elif t == 'c':
            self.combo([str(k) for k in (m.get('k') or [])][:5])
        elif t == 'x':
            self.text(str(m.get('s', ''))[:5000])
        elif t == 'r':
            self.release_all()
        return None


def num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(-5000.0, min(5000.0, f)) if math.isfinite(f) else 0.0


CTRL = Controller()

# --------------------------------------------------------------------------
# Optional: the laptop screen on the phone (GDI capture + GDI+ JPEG, built into Windows)
# --------------------------------------------------------------------------
VP = ctypes.c_void_p
gdi32 = ctypes.WinDLL('gdi32')
ole32 = ctypes.WinDLL('ole32')
kernel32 = ctypes.WinDLL('kernel32')
try:
    gdiplus = ctypes.WinDLL('gdiplus')
except OSError:
    gdiplus = None

user32.GetDC.argtypes = (VP,)
user32.GetDC.restype = VP
user32.ReleaseDC.argtypes = (VP, VP)
gdi32.CreateCompatibleDC.argtypes = (VP,)
gdi32.CreateCompatibleDC.restype = VP
gdi32.CreateCompatibleBitmap.argtypes = (VP, ctypes.c_int, ctypes.c_int)
gdi32.CreateCompatibleBitmap.restype = VP
gdi32.SelectObject.argtypes = (VP, VP)
gdi32.SelectObject.restype = VP
gdi32.SetStretchBltMode.argtypes = (VP, ctypes.c_int)
gdi32.SetBrushOrgEx.argtypes = (VP, ctypes.c_int, ctypes.c_int, VP)
gdi32.StretchBlt.argtypes = (VP, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             VP, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong)
gdi32.DeleteObject.argtypes = (VP,)
gdi32.DeleteDC.argtypes = (VP,)
kernel32.GlobalLock.argtypes = (VP,)
kernel32.GlobalLock.restype = VP
kernel32.GlobalUnlock.argtypes = (VP,)
ole32.CreateStreamOnHGlobal.argtypes = (VP, ctypes.c_int, ctypes.POINTER(VP))
ole32.GetHGlobalFromStream.argtypes = (VP, ctypes.POINTER(VP))
ole32.CoInitializeEx.argtypes = (VP, ctypes.c_ulong)


class GUID(ctypes.Structure):
    _fields_ = (('Data1', ctypes.c_ulong), ('Data2', ctypes.c_ushort), ('Data3', ctypes.c_ushort),
                ('Data4', ctypes.c_ubyte * 8))


class EncoderParameter(ctypes.Structure):
    _fields_ = (('Guid', GUID), ('NumberOfValues', ctypes.c_ulong), ('Type', ctypes.c_ulong), ('Value', VP))


class EncoderParameters(ctypes.Structure):
    _fields_ = (('Count', ctypes.c_uint), ('Parameter', EncoderParameter * 1))


class GdiplusStartupInput(ctypes.Structure):
    _fields_ = (('GdiplusVersion', ctypes.c_uint32), ('DebugEventCallback', VP),
                ('SuppressBackgroundThread', ctypes.c_int), ('SuppressExternalCodecs', ctypes.c_int))


def _guid(text):
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


JPEG_ENCODER = _guid('557CF401-1A04-11D3-9A73-0000F81EF32E')
ENCODER_QUALITY = _guid('1D5BE4B5-FA4A-452D-9CDD-5DB35105E7EB')
if gdiplus:
    gdiplus.GdiplusStartup.argtypes = (ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(GdiplusStartupInput), VP)
    gdiplus.GdipCreateBitmapFromHBITMAP.argtypes = (VP, VP, ctypes.POINTER(VP))
    gdiplus.GdipSaveImageToStream.argtypes = (VP, VP, ctypes.POINTER(GUID), ctypes.POINTER(EncoderParameters))
    gdiplus.GdipDisposeImage.argtypes = (VP,)
_gdiplus_token = None


def _com_method(obj, index, restype, *argtypes):
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(VP))).contents
    return ctypes.WINFUNCTYPE(restype, VP, *argtypes)(vtable[index])


def capture_jpeg(region, out_w, out_h, quality=70):
    """A screen region (physical pixels) as JPEG, scaled to out_w x out_h. Runs on the capture thread."""
    global _gdiplus_token
    if not gdiplus:
        return None
    if _gdiplus_token is None:
        token, start = ctypes.c_size_t(), GdiplusStartupInput(1, None, 0, 0)
        if gdiplus.GdiplusStartup(ctypes.byref(token), ctypes.byref(start), None) != 0:
            return None
        _gdiplus_token = token
    x, y, w, h = region
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, out_w, out_h)
    old = gdi32.SelectObject(mem, bitmap)
    gdi32.SetStretchBltMode(mem, 4)  # HALFTONE: smooth, readable downscaling
    gdi32.SetBrushOrgEx(mem, 0, 0, None)
    gdi32.StretchBlt(mem, 0, 0, out_w, out_h, screen, x, y, w, h, 0x00CC0020)  # SRCCOPY
    gdi32.SelectObject(mem, old)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(None, screen)
    image, stream = VP(), VP()
    try:
        if gdiplus.GdipCreateBitmapFromHBITMAP(bitmap, None, ctypes.byref(image)) != 0:
            return None
        if ole32.CreateStreamOnHGlobal(None, 1, ctypes.byref(stream)) != 0:
            return None
        q = ctypes.c_ulong(quality)
        params = EncoderParameters(1)
        params.Parameter[0] = EncoderParameter(ENCODER_QUALITY, 1, 4, VP(ctypes.addressof(q)))
        if gdiplus.GdipSaveImageToStream(image, stream, ctypes.byref(JPEG_ENCODER), ctypes.byref(params)) != 0:
            return None
        length = ctypes.c_ulonglong()
        seek = _com_method(stream, 5, ctypes.c_long, ctypes.c_longlong, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulonglong))
        seek(stream, 0, 1, ctypes.byref(length))  # position after writing = JPEG size
        memory = VP()
        ole32.GetHGlobalFromStream(stream, ctypes.byref(memory))
        ptr = kernel32.GlobalLock(memory)
        try:
            return ctypes.string_at(ptr, length.value)
        finally:
            kernel32.GlobalUnlock(memory)
    finally:
        if image:
            gdiplus.GdipDisposeImage(image)
        if stream:
            _com_method(stream, 2, ctypes.c_ulong)(stream)  # Release
        gdi32.DeleteObject(bitmap)


def cursor_pos():
    p = POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def monitor_rect_at(x, y):
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    user32.GetMonitorInfoW(user32.MonitorFromPoint(POINT(int(x), int(y)), 2), ctypes.byref(mi))
    r = mi.rcMonitor
    return r.left, r.top, r.right, r.bottom


# One background thread does all capturing, so pointer and keys are never held up by it.
CAPTURE_THREAD = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix='capture', initializer=lambda: ole32.CoInitializeEx(None, 0))
MAX_FRAME_SIDE = 1280
MAX_FPS = 12


class ScreenView:
    """Streams the screen to one phone. A frame is sent only when something changed
    and the phone drew the last one, so a slow connection never builds up lag."""

    def __init__(self, writer):
        self.writer = writer
        self.on = False
        self.w, self.h, self.zoom = 1280, 720, 1.0
        self.ready = True
        self.fresh = True
        self.sent_at = 0.0
        self.task = None
        self.center = None
        self.monitor = None

    def configure(self, m):
        self.on = bool(m.get('on'))
        self.w = int(max(64, min(4000, num(m.get('w')) or 1280)))
        self.h = int(max(64, min(4000, num(m.get('h')) or 720)))
        self.zoom = max(1.0, min(5.0, num(m.get('z')) or 1.0))
        self.ready = True
        self.fresh = True  # the phone may have cleared its picture: send one again right away
        if self.on and (self.task is None or self.task.done()):
            self.task = asyncio.ensure_future(self.run())

    def geometry(self, cx, cy):
        """Which part of the screen to send, and at what size."""
        left, top, right, bottom = monitor_rect_at(cx, cy)
        mw, mh = right - left, bottom - top
        if self.zoom <= 1.01:  # whole screen
            rx, ry, rw, rh = left, top, mw, mh
            self.center = None
        else:  # zoomed in, shaped like the phone's trackpad, following the pointer
            rw = mw / self.zoom
            rh = rw * self.h / self.w
            if rh > mh:
                rh = mh
                rw = rh * self.w / self.h
            if self.center is None or self.monitor != (left, top, right, bottom):
                self.center = [cx, cy]
            self.monitor = (left, top, right, bottom)
            c = self.center
            mx, my = rw * 0.2, rh * 0.2  # only pan once the pointer gets near an edge
            c[0] = min(max(c[0], cx - rw / 2 + mx), cx + rw / 2 - mx)
            c[1] = min(max(c[1], cy - rh / 2 + my), cy + rh / 2 - my)
            c[0] = min(max(c[0], left + rw / 2), right - rw / 2)
            c[1] = min(max(c[1], top + rh / 2), bottom - rh / 2)
            rx, ry = c[0] - rw / 2, c[1] - rh / 2
        scale = min(self.w / rw, self.h / rh, MAX_FRAME_SIDE / max(rw, rh), 1.0)
        region = (int(rx), int(ry), max(1, int(round(rw))), max(1, int(round(rh))))
        return region, max(16, int(rw * scale)), max(16, int(rh * scale))

    async def run(self):
        loop = asyncio.get_running_loop()
        last_cursor, last_digest, last_shot, unchanged = None, None, 0.0, 0
        while self.on and not self.writer.is_closing():
            try:
                if self.fresh:
                    self.fresh = False
                    last_cursor, last_digest, last_shot, unchanged = None, None, 0.0, 0
                cur = cursor_pos()
                if cur != last_cursor:  # the pointer is drawn on the phone, so it moves smoothly
                    self.writer.write(ws_frame(1, json.dumps({'t': 'cur', 'x': cur[0], 'y': cur[1]}).encode()))
                    last_cursor, unchanged = cur, 0
                now = loop.time()
                if not self.ready and now - self.sent_at > 3:
                    self.ready = True  # the phone's "got it" was lost: carry on
                interval = 1 / MAX_FPS if unchanged < 12 else 0.3  # look less often while nothing changes
                backed_up = self.writer.transport.get_write_buffer_size() > 256 * 1024
                if self.ready and not backed_up and now - last_shot >= interval:
                    last_shot = now
                    region, ow, oh = self.geometry(*cur)
                    jpeg = await loop.run_in_executor(CAPTURE_THREAD, capture_jpeg, region, ow, oh)
                    if jpeg and self.on and not self.writer.is_closing():
                        digest = hashlib.blake2b(jpeg + repr(region).encode(), digest_size=16).digest()
                        if digest != last_digest:
                            head = json.dumps({'x': region[0], 'y': region[1], 'w': region[2], 'h': region[3]}).encode()
                            self.writer.write(ws_frame(2, struct.pack('!I', len(head)) + head + jpeg))
                            self.ready, self.sent_at, last_digest, unchanged = False, now, digest, 0
                        else:
                            unchanged += 1
            except (ConnectionError, OSError):
                break
            except Exception as e:  # never let a capture problem break the connection
                if DRY_RUN:
                    print('    screen view error:', e, flush=True)
                await asyncio.sleep(1)
            await asyncio.sleep(1 / 30)

# --------------------------------------------------------------------------
# QR code for the terminal (byte mode, error correction L, versions 1-5)
# --------------------------------------------------------------------------
_QR_CAPACITY = {1: (19, 7), 2: (34, 10), 3: (55, 15), 4: (80, 20), 5: (108, 26)}  # data, ecc codewords


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    res = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            res[j] = _gf_mul(res[j], root)
            if j + 1 < degree:
                res[j] ^= res[j + 1]
        root = _gf_mul(root, 0x02)
    return res


def _rs_remainder(data, divisor):
    res = [0] * len(divisor)
    for b in data:
        factor = b ^ res.pop(0)
        res.append(0)
        for i, c in enumerate(divisor):
            res[i] ^= _gf_mul(c, factor)
    return res


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _penalty(m):
    n = len(m)
    p = 0
    for line in list(m) + [list(c) for c in zip(*m)]:
        run = 1
        for i in range(1, n + 1):
            if i < n and line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    p += run - 2
                run = 1
        s = ''.join('1' if v else '0' for v in line)
        p += 40 * (s.count('10111010000') + s.count('00001011101'))
    for y in range(n - 1):
        for x in range(n - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                p += 3
    dark = sum(map(sum, m))
    p += 10 * (abs(dark * 20 - n * n * 10) // (n * n))
    return p


def qr_matrix(text, mask=None):
    data = text.encode('utf-8')
    for ver in range(1, 6):
        n_data, n_ecc = _QR_CAPACITY[ver]
        if 12 + 8 * len(data) <= n_data * 8:
            break
    else:
        raise ValueError('text too long for this QR encoder')
    bits = [0, 1, 0, 0] + [int(c) for c in f'{len(data):08b}']
    bits += [int(c) for byte in data for c in f'{byte:08b}']
    bits += [0] * min(4, n_data * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int(''.join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < n_data:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    words += _rs_remainder(words, _rs_divisor(n_ecc))

    size = 17 + 4 * ver
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = dark
        fn[y][x] = True

    for i in range(size):                                    # timing patterns
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):    # finder patterns + separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    d = max(abs(dx), abs(dy))
                    setf(x, y, d not in (2, 4))
    if ver >= 2:                                             # the one alignment pattern
        a = size - 7
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                setf(a + dx, a + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(msk):
        d = (1 << 3) | msk                                   # error correction L = 01
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        b = ((d << 10) | rem) ^ 0x5412

        def bit(i):
            return (b >> i) & 1 == 1
        for i in range(6):
            setf(8, i, bit(i))
        setf(8, 7, bit(6))
        setf(8, 8, bit(7))
        setf(7, 8, bit(8))
        for i in range(9, 15):
            setf(14 - i, 8, bit(i))
        for i in range(8):
            setf(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, bit(i))
        setf(8, size - 8, True)

    draw_format(0)                                           # reserve the format area
    stream = [(w >> (7 - j)) & 1 for w in words for j in range(8)]
    i = 0
    right = size - 1
    while right >= 1:                                        # zigzag data placement
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = size - 1 - vert if ((right + 1) & 2) == 0 else vert
                if not fn[y][x] and i < len(stream):
                    mod[y][x] = stream[i] == 1
                    i += 1
        right -= 2

    def apply_mask(k):
        f = _MASKS[k]
        for y in range(size):
            for x in range(size):
                if not fn[y][x] and f(x, y):
                    mod[y][x] = not mod[y][x]

    if mask is None:
        best = None
        for k in range(8):
            apply_mask(k)
            draw_format(k)
            score = _penalty(mod)
            if best is None or score < best[0]:
                best = (score, k)
            apply_mask(k)
        mask = best[1]
    apply_mask(mask)
    draw_format(mask)
    return mod


def qr_terminal_lines(m, border=3):
    n = len(m) + 2 * border

    def dark(x, y):
        x, y = x - border, y - border
        return 0 <= x < len(m) and 0 <= y < len(m) and m[y][x]

    black, white = '0;0;0', '255;255;255'
    lines = []
    for y in range(0, n, 2):
        row = []
        for x in range(n):
            top, bottom = dark(x, y), dark(x, y + 1)
            row.append(f'\x1b[38;2;{black if top else white};48;2;{black if bottom else white}m\u2580')
        lines.append(''.join(row) + '\x1b[0m')
    return lines

# --------------------------------------------------------------------------
# App icon (drawn once, served as PNG)
# --------------------------------------------------------------------------
_icon_cache = None


def icon_png(size=192):
    global _icon_cache
    if _icon_cache:
        return _icon_cache
    s = size / 192

    def in_rrect(x, y, x0, y0, x1, y1, r):
        if x < x0 or x > x1 or y < y0 or y > y1:
            return False
        cx, cy = min(max(x, x0 + r), x1 - r), min(max(y, y0 + r), y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    bg, pad, key, dot = bytes((12, 13, 16)), bytes((42, 44, 52)), bytes((70, 73, 84)), bytes((52, 120, 246))
    raw = bytearray()
    for py in range(size):
        y = (py + 0.5) / s
        raw.append(0)
        for px in range(size):
            x = (px + 0.5) / s
            c = bg
            if in_rrect(x, y, 26, 24, 166, 108, 18):
                c = dot if (x - 112) ** 2 + (y - 62) ** 2 <= 121 else pad
            elif 122 <= y <= 136 or 142 <= y <= 156:
                if 26 <= x <= 166 and (x - 26) % 24 <= 20:
                    c = key
            elif 162 <= y <= 174 and 58 <= x <= 134:
                c = key
            raw += c

    def chunk(tag, body):
        return struct.pack('!I', len(body)) + tag + body + struct.pack('!I', zlib.crc32(tag + body) & 0xFFFFFFFF)
    _icon_cache = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!IIBBBBB', size, size, 8, 2, 0, 0, 0))
                   + chunk(b'IDAT', zlib.compress(bytes(raw), 9)) + chunk(b'IEND', b''))
    return _icon_cache

# --------------------------------------------------------------------------
# HTTP + WebSocket server (local network)
# --------------------------------------------------------------------------
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
TOKEN = ''
CLIENTS = set()
ADDRS = {'wifi': None, 'ts': None}  # base URLs the phone can switch between


def ws_frame(opcode, payload=b''):
    n = len(payload)
    if n < 126:
        head = struct.pack('!BB', 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack('!BBH', 0x80 | opcode, 126, n)
    else:
        head = struct.pack('!BBQ', 0x80 | opcode, 127, n)
    return head + payload


async def ws_read(reader):
    buf, first = b'', 1
    while True:
        b1, b2 = await reader.readexactly(2)
        op, fin, n = b1 & 0x0F, b1 & 0x80, b2 & 0x7F
        if n == 126:
            n, = struct.unpack('!H', await reader.readexactly(2))
        elif n == 127:
            n, = struct.unpack('!Q', await reader.readexactly(8))
        if n > 1 << 20:
            raise ConnectionError('frame too large')
        mask = await reader.readexactly(4) if b2 & 0x80 else b''
        data = await reader.readexactly(n)
        if mask and n:
            key = (mask * (n // 4 + 1))[:n]
            data = (int.from_bytes(data, 'big') ^ int.from_bytes(key, 'big')).to_bytes(n, 'big')
        if op >= 8:
            return op, data
        if op:
            first = op
        buf += data
        if fin:
            return first, buf


def http_response(status, ctype, body):
    head = (f'HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n'
            'Cache-Control: no-store\r\nConnection: close\r\n\r\n')
    return head.encode() + body


def manifest(start_url):
    return json.dumps({
        'name': 'PhonePad', 'short_name': 'PhonePad', 'start_url': start_url, 'scope': '/',
        'display': 'standalone', 'orientation': 'portrait',
        'background_color': '#0b0b0d', 'theme_color': '#0b0b0d',
        'icons': [{'src': '/icon.png', 'sizes': '192x192', 'type': 'image/png'}],
    }).encode()


async def on_client(reader, writer):
    sock = writer.get_extra_info('socket')
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # send replies right away
    except (OSError, AttributeError):
        pass
    peer = (writer.get_extra_info('peername') or ('?',))[0]
    try:
        head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 10)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError):
        writer.close()
        return
    lines = head.decode('latin-1').split('\r\n')
    parts = lines[0].split(' ')
    target = parts[1] if len(parts) > 1 else '/'
    headers = {}
    for ln in lines[1:]:
        if ':' in ln:
            k, v = ln.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    path, _, query = target.partition('?')
    key = urllib.parse.parse_qs(query).get('k', [''])[0]
    key_ok = bool(TOKEN) and secrets.compare_digest(key.encode(), TOKEN.encode())

    if path == '/ws' and headers.get('upgrade', '').lower() == 'websocket':
        await on_websocket(reader, writer, headers, key_ok, peer)
        return
    if path in ('/', '/index.html'):
        try:
            with open(PAGE, 'rb') as f:
                resp = http_response('200 OK', 'text/html; charset=utf-8', f.read())
        except OSError:
            resp = http_response('500 Internal Server Error', 'text/plain', b'phone.html is missing')
    elif path == '/manifest.json':
        resp = http_response('200 OK', 'application/manifest+json',
                             manifest(f'/?k={TOKEN}' if key_ok else '/'))
    elif path in ('/icon.png', '/favicon.ico', '/apple-touch-icon.png'):
        resp = http_response('200 OK', 'image/png', icon_png())
    else:
        resp = http_response('404 Not Found', 'text/plain', b'not found')
    try:
        writer.write(resp)
        await writer.drain()
    except (ConnectionError, OSError):
        pass
    writer.close()


async def on_websocket(reader, writer, headers, key_ok, peer):
    accept = base64.b64encode(hashlib.sha1((headers.get('sec-websocket-key', '') + WS_GUID).encode()).digest())
    writer.write(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                 b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
    if not key_ok:
        writer.write(ws_frame(8, struct.pack('!H', 4001) + b'wrong key'))
        try:
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        writer.close()
        print(f'  ! Refused {peer}: wrong pairing key (scan the QR code again)', flush=True)
        return
    writer.write(ws_frame(1, json.dumps({'t': 'hi', 'name': socket.gethostname(), 'rep': typematic(), **ADDRS}).encode()))
    CLIENTS.add(writer)
    view = ScreenView(writer)
    via = 'Tailscale' if is_tailscale_ip(peer) else 'this PC' if peer.startswith('127.') else 'Wi-Fi'
    print(f'  + Phone connected over {via} ({peer})', flush=True)
    try:
        while True:
            # The phone pings every 2 s; silence means it went away (Wi-Fi dropped, screen locked).
            op, data = await asyncio.wait_for(ws_read(reader), 12)
            if op == 1:
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                for m in (msg if isinstance(msg, list) else [msg]):
                    if isinstance(m, dict):
                        if m.get('t') == 'va':  # the phone drew the last screen frame
                            view.ready = True
                            continue
                        if m.get('t') == 'v':  # screen view on/off, trackpad size, zoom
                            view.configure(m)
                            continue
                        try:
                            reply = CTRL.handle(m)
                        except Exception as e:  # a bad message must never kill the connection
                            if DRY_RUN:
                                print('    error:', e, flush=True)
                            reply = None
                        if reply:
                            writer.write(ws_frame(1, reply))
            elif op == 8:
                writer.write(ws_frame(8, data[:2]))
                break
            elif op == 9:
                writer.write(ws_frame(10, data))
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
        pass
    finally:
        view.on = False
        CLIENTS.discard(writer)
        CTRL.release_all()  # never leave a key or button stuck down
        try:
            writer.close()
        except Exception:
            pass
        print(f'  - Phone disconnected ({peer})', flush=True)

# --------------------------------------------------------------------------
# Startup
# --------------------------------------------------------------------------


def load_config():
    cfg = {}
    try:
        with open(CONFIG, encoding='utf-8') as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        pass
    changed = False
    if not isinstance(cfg.get('token'), str) or len(cfg['token']) < 6:
        cfg['token'] = ''.join(secrets.choice('abcdefghjkmnpqrstuvwxyz23456789') for _ in range(8))
        changed = True
    if not isinstance(cfg.get('port'), int):
        cfg['port'] = 8765
        changed = True
    if changed:
        save_config(cfg)
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def is_tailscale_ip(ip):
    try:
        a, b = (int(p) for p in str(ip).split('.')[:2])
    except ValueError:
        return False
    return a == 100 and 64 <= b <= 127  # Tailscale hands out 100.64.0.0/10


def lan_ip():
    """This PC's Wi-Fi/Ethernet address, or None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))  # only picks the route; nothing is sent
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    # With a Tailscale exit node the default route is Tailscale itself: no usable Wi-Fi address.
    return None if is_tailscale_ip(ip) or ip.startswith('127.') else ip


def tailscale_ip():
    """This PC's Tailscale address while Tailscale is connected, or None."""
    exe = os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'), 'Tailscale', 'tailscale.exe')
    for cmd in ('tailscale', exe):
        try:
            out = subprocess.run([cmd, 'ip', '-4'], capture_output=True, text=True, timeout=5,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.SubprocessError):
            continue  # not installed here: try the next place
        for word in out.stdout.split():
            if is_tailscale_ip(word):
                return word
        return None  # installed but stopped or signed out
    # No Tailscale command at all: fall back to looking at this PC's addresses.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if is_tailscale_ip(info[4][0]):
                return info[4][0]
    except OSError:
        pass
    return None


def prepare_console():
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    try:
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, mode.value | 0x0004)  # allow colors (for the QR code)
        k.SetConsoleTitleW('PhonePad')
    except Exception:
        pass


def print_qr_codes(codes):
    """codes: [(label, url)]. Side by side when the window is wide enough, else one under the other."""
    blocks = []
    for label, url in codes:
        try:
            lines = qr_terminal_lines(qr_matrix(url))
        except ValueError:
            continue
        blocks.append((label, lines, lines[0].count('\u2580')))
    if not blocks:
        return
    gap = ' ' * 6
    columns = shutil.get_terminal_size((120, 40)).columns
    if len(blocks) > 1 and 2 + sum(w for _, _, w in blocks) + len(gap) * (len(blocks) - 1) <= columns:
        print('  ' + gap.join(label.ljust(w) for label, _, w in blocks))
        for i in range(max(len(lines) for _, lines, _ in blocks)):
            print('  ' + gap.join(lines[i] if i < len(lines) else ' ' * w for _, lines, w in blocks))
    else:
        for n, (label, lines, _) in enumerate(blocks):
            if n:
                print()
            print('  ' + label)
            for line in lines:
                print('  ' + line)


def show_banner(port, lan, ts):
    links = []
    if lan:
        links.append(('Same Wi-Fi', f'http://{lan}:{port}/?k={TOKEN}'))
    if ts:
        links.append(('Tailscale, from anywhere', f'http://{ts}:{port}/?k={TOKEN}'))
    notes = []
    if TAILSCALE_ONLY:
        notes.append('Tailscale only: nobody on this Wi-Fi can see it')
    if DRY_RUN:
        notes.append('DRY RUN: nothing will be moved or typed')
    print()
    print('  PhonePad is on' + ''.join(f'  ({n})' for n in notes))
    print()
    if not links:
        print('  No network found. Connect to Wi-Fi (or start Tailscale), then restart PhonePad.')
        print()
        return
    print_qr_codes(links)
    print()
    print('  Scan a code with your phone camera, or open:')
    for label, url in links:
        print(f'     {label + ":":<26}{url}')
    print()
    if ts:
        print('  Tailscale: the phone needs the Tailscale app on, signed in to the same account.')
    print('  Tip: in the phone browser, "Add to Home Screen" makes it a full-screen app.')
    print('  If Windows asks about the firewall, allow it. Keep this window open; Ctrl+C stops PhonePad.')
    print()
    sys.stdout.flush()


def quiet_disconnects(loop, context):
    """A phone vanishing mid-connection is normal: don't print a scary traceback for it."""
    if isinstance(context.get('exception'), (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    loop.default_exception_handler(context)


async def serve(cfg, port_override):
    asyncio.get_running_loop().set_exception_handler(quiet_disconnects)
    ts = tailscale_ip()
    if TAILSCALE_ONLY and not ts:
        print()
        print('  Tailscale is not connected on this PC. Open Tailscale, sign in, then start PhonePad again.')
        print('  (Or use "Start PhonePad.bat" to connect over Wi-Fi.)')
        return
    lan = None if TAILSCALE_ONLY else lan_ip()
    host = ts if TAILSCALE_ONLY else '0.0.0.0'  # Tailscale only: listen on the Tailscale address alone
    ports = [port_override] if port_override else [cfg['port'] + i for i in range(10)]
    server = None
    for port in ports:
        try:
            server = await asyncio.start_server(on_client, host, port)
            break
        except OSError:
            continue
    if server is None:
        print(f'  Could not open port {ports[0]}: something else is using it. Try:  python server.py --port 9000')
        return
    if not port_override and port != cfg['port']:
        cfg['port'] = port
        save_config(cfg)
    if not CTRL._update_gain():  # a quick nudge of the pointer and straight back
        print('  Could not measure the pointer speed (a game may be holding the pointer).')
        print('  If the pointer moves too far or not far enough, start PhonePad again from the desktop.')
    ADDRS['wifi'] = f'http://{lan}:{port}' if lan else None
    ADDRS['ts'] = f'http://{ts}:{port}' if ts else None
    show_banner(port, lan, ts)
    async with server:
        await server.serve_forever()


def main():
    global TOKEN
    prepare_console()
    port_override = None
    if '--port' in sys.argv:
        try:
            port_override = int(sys.argv[sys.argv.index('--port') + 1])
        except (IndexError, ValueError):
            print('  usage: python server.py --port 9000')
            return
    cfg = load_config()
    TOKEN = cfg['token']
    try:
        asyncio.run(serve(cfg, port_override))
    except KeyboardInterrupt:
        pass
    finally:
        CTRL.release_all()
        print('  PhonePad stopped.')


if __name__ == '__main__':
    main()
