#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
创维视频展台 —— 全通道输入信号捕获（无需选择设备序号）

用途：
  同时监听本机【所有】HID 接口 + Windows Raw Input 通道，记录采集窗口内
  出现的每一个输入信号，用于定位创维展台「拍照键」对应的设备与原始报文。
  最终只服务于拍照键的协议桥接，不解析其它按键的功能语义。

两条捕获通道：
  A) HID 接口直读：对每个能打开的 HID collection 起一个同步 ReadFile 线程，
     拿到完整 input report（厂商自定义协议通常走这里）。
  B) Raw Input：注册隐藏消息窗口，接收键盘 / 鼠标 / 消费类控制 / 以及本机
     枚举到的所有 (UsagePage, Usage) 组合的 WM_INPUT，
     解决「按键被系统当键盘独占、CreateFile 打不开」的情况（raw keyboard
     上报扫描码，raw hid 上报原始报告）。

用法：
  python capture_all_signals.py --list                # 只列出设备与注册计划
  python capture_all_signals.py --seconds 120         # 全通道捕获 120 秒
  python capture_all_signals.py --selftest            # 无硬件自检

输出（脚本同目录）：
  all_signals_capture.json   结构化结果：设备清单、每路信号统计、拍照帧候选
  all_signals_raw.log        全量原始报文（时间戳 + 来源 + 字节）
"""

import argparse
import ctypes as C
import json
import os
import queue
import struct
import sys
import threading
import time
from collections import Counter, defaultdict
from ctypes import wintypes as W
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

# 希沃端期望的拍照报文（EasiCamera.Business.dll CommonHidComponent.DataProcess）
#   BB CC 固定头 + 01 按键事件 + 05 Key5 = 拍照
SEEWO_EXPECTED = bytes([0xBB, 0xCC, 0x01, 0x05])
SEEWO_WHITELIST_VID = 0x1FF7

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_JSON = os.path.join(HERE, "all_signals_capture.json")
OUT_LOG = os.path.join(HERE, "all_signals_raw.log")

MAX_FRAMES_PER_SRC = 20000
MAX_FRAMES_TOTAL = 120000

kernel32 = C.WinDLL("kernel32", use_last_error=True)
setupapi = C.WinDLL("setupapi", use_last_error=True)
hiddll = C.WinDLL("hid", use_last_error=True)
user32 = C.WinDLL("user32", use_last_error=True)


class GUID(C.Structure):
    _fields_ = [("Data1", W.DWORD), ("Data2", W.WORD),
                ("Data3", W.WORD), ("Data4", W.BYTE * 8)]


class SP_DEVICE_INTERFACE_DATA(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("InterfaceClassGuid", GUID),
                ("Flags", W.DWORD), ("Reserved", C.c_size_t)]


class HIDD_ATTRIBUTES(C.Structure):
    _fields_ = [("Size", W.ULONG), ("VendorID", W.USHORT),
                ("ProductID", W.USHORT), ("VersionNumber", W.USHORT)]


GUID_DEVINTERFACE_HID = GUID(
    0x4D1E55B2, 0xF16F, 0x11CF,
    (W.BYTE * 8)(0x88, 0xCB, 0x00, 0x11, 0x11, 0x00, 0x00, 0x30))

DIGCF_PRESENT = 0x02
DIGCF_DEVICEINTERFACE = 0x10
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x01
FILE_SHARE_WRITE = 0x02
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = C.c_void_p(-1).value

setupapi.SetupDiGetClassDevsW.argtypes = [C.POINTER(GUID), W.LPCWSTR, W.HWND, W.DWORD]
setupapi.SetupDiGetClassDevsW.restype = C.c_void_p
setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
    C.c_void_p, C.c_void_p, C.POINTER(GUID), W.DWORD,
    C.POINTER(SP_DEVICE_INTERFACE_DATA)]
setupapi.SetupDiEnumDeviceInterfaces.restype = W.BOOL
setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
    C.c_void_p, C.POINTER(SP_DEVICE_INTERFACE_DATA), C.c_void_p,
    W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
setupapi.SetupDiGetDeviceInterfaceDetailW.restype = W.BOOL
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [C.c_void_p]
setupapi.SetupDiDestroyDeviceInfoList.restype = W.BOOL

kernel32.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                                 W.DWORD, W.DWORD, W.HANDLE]
kernel32.CreateFileW.restype = C.c_void_p
kernel32.ReadFile.argtypes = [C.c_void_p, C.c_void_p, W.DWORD,
                              C.POINTER(W.DWORD), C.c_void_p]
kernel32.ReadFile.restype = W.BOOL
kernel32.CloseHandle.argtypes = [C.c_void_p]
kernel32.CloseHandle.restype = W.BOOL
kernel32.CancelIoEx.argtypes = [C.c_void_p, C.c_void_p]
kernel32.CancelIoEx.restype = W.BOOL

hiddll.HidD_GetAttributes.argtypes = [C.c_void_p, C.POINTER(HIDD_ATTRIBUTES)]
hiddll.HidD_GetAttributes.restype = W.BOOLEAN
hiddll.HidD_GetPreparsedData.argtypes = [C.c_void_p, C.POINTER(C.c_void_p)]
hiddll.HidD_GetPreparsedData.restype = W.BOOLEAN
hiddll.HidP_GetCaps.argtypes = [C.c_void_p, C.c_void_p]
hiddll.HidP_GetCaps.restype = C.c_long
hiddll.HidD_FreePreparsedData.argtypes = [C.c_void_p]
hiddll.HidD_FreePreparsedData.restype = W.BOOLEAN
for _fn in ("HidD_GetManufacturerString", "HidD_GetProductString"):
    getattr(hiddll, _fn).argtypes = [C.c_void_p, C.c_void_p, W.ULONG]
    getattr(hiddll, _fn).restype = W.BOOLEAN


def _hid_string(fn, handle):
    buf = C.create_unicode_buffer(256)
    return buf.value if fn(handle, buf, C.sizeof(buf)) else ""


def _usage_label(page, usage):
    if page == 0x01 and usage == 0x06:
        return "键盘"
    if page == 0x01 and usage == 0x02:
        return "鼠标"
    if page == 0x0C:
        return "消费类控制(多媒体键)"
    if page >= 0xFF00:
        return "厂商自定义"
    return ""


def _open_hid(path):
    """优先读写打开；失败则降级为只读（部分设备仅允许只读共享）。"""
    for access in (GENERIC_READ | GENERIC_WRITE, GENERIC_READ):
        h = kernel32.CreateFileW(
            path, access, FILE_SHARE_READ | FILE_SHARE_WRITE,
            None, OPEN_EXISTING, 0, None)
        if h and h != INVALID_HANDLE_VALUE:
            return h
    return None


def enumerate_hid_devices():
    devinfo = setupapi.SetupDiGetClassDevsW(
        C.byref(GUID_DEVINTERFACE_HID), None, None,
        DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if not devinfo or devinfo == INVALID_HANDLE_VALUE:
        raise RuntimeError("SetupDiGetClassDevsW 失败")

    devices = []
    idx = 0
    try:
        while True:
            iface = SP_DEVICE_INTERFACE_DATA()
            iface.cbSize = C.sizeof(iface)
            if not setupapi.SetupDiEnumDeviceInterfaces(
                    devinfo, None, C.byref(GUID_DEVINTERFACE_HID), idx,
                    C.byref(iface)):
                break
            idx += 1
            needed = W.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                devinfo, C.byref(iface), None, 0, C.byref(needed), None)
            if needed.value < 8:
                continue
            detail = C.create_string_buffer(needed.value)
            cb_size = 8 if C.sizeof(C.c_void_p) == 8 else 6
            struct.pack_into("<I", detail, 0, cb_size)
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                    devinfo, C.byref(iface), detail, needed.value, None, None):
                continue
            path = C.wstring_at(C.addressof(detail) + 4)

            handle = _open_hid(path)
            if not handle:
                devices.append({"index": idx, "path": path,
                                "openable": False, "error": C.get_last_error()})
                continue
            attrs = HIDD_ATTRIBUTES()
            attrs.Size = C.sizeof(attrs)
            hiddll.HidD_GetAttributes(handle, C.byref(attrs))
            usage = usage_page = in_len = 0
            preparsed = C.c_void_p()
            if hiddll.HidD_GetPreparsedData(handle, C.byref(preparsed)):
                caps = C.create_string_buffer(128)
                hiddll.HidP_GetCaps(preparsed, caps)
                usage, usage_page, in_len = struct.unpack_from("<HHH", caps, 0)
                hiddll.HidD_FreePreparsedData(preparsed)
            info = {
                "index": idx, "path": path, "openable": True,
                "vid": attrs.VendorID, "pid": attrs.ProductID,
                "version": attrs.VersionNumber,
                "manufacturer": _hid_string(hiddll.HidD_GetManufacturerString, handle),
                "product": _hid_string(hiddll.HidD_GetProductString, handle),
                "usage_page": usage_page, "usage": usage,
                "input_report_length": in_len,
                "label": _usage_label(usage_page, usage),
            }
            kernel32.CloseHandle(handle)
            devices.append(info)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(devinfo)
    return devices


def print_devices(devices):
    print("\n=== 本机 HID 接口（无需选择，全部监听） ===")
    print("序号  VID     PID     类型                厂商 / 产品                      报告长度 可打开")
    print("-" * 104)
    for d in devices:
        if not d.get("openable"):
            print(f"{d['index']:>3}   (独占/无法打开, err={d.get('error')})")
            continue
        flag = "  <- 希沃自家" if d["vid"] == SEEWO_WHITELIST_VID else ""
        name = f"{d['manufacturer']} / {d['product']}".strip(" /")
        print(f"{d['index']:>3}   0x{d['vid']:04X}  0x{d['pid']:04X}  "
              f"{(d['label'] or '-'):<18} {name[:34]:<34} "
              f"{d['input_report_length']:>3}     Y{flag}")
    print("-" * 104)


# ---------------------------------------------------------------- Raw Input
class WNDCLASSW(C.Structure):
    _fields_ = [("style", W.UINT), ("lpfnWndProc", C.c_void_p),
                ("cbClsExtra", C.c_int), ("cbWndExtra", C.c_int),
                ("hInstance", W.HINSTANCE), ("hIcon", W.HICON),
                ("hCursor", W.HANDLE), ("hbrBackground", W.HANDLE),
                ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]


class RAWINPUTDEVICE(C.Structure):
    _fields_ = [("usUsagePage", W.USHORT), ("usUsage", W.USHORT),
                ("dwFlags", W.DWORD), ("hwndTarget", W.HWND)]


class RAWINPUTHEADER(C.Structure):
    _fields_ = [("dwType", W.DWORD), ("dwSize", W.DWORD),
                ("hDevice", W.HANDLE), ("wParam", W.WPARAM)]


class RAWKEYBOARD(C.Structure):
    _fields_ = [("MakeCode", W.USHORT), ("Flags", W.USHORT),
                ("Reserved", W.USHORT), ("VKey", W.USHORT),
                ("Message", W.UINT), ("ExtraInformation", W.ULONG)]


class RAWHID(C.Structure):
    _fields_ = [("dwSizeHid", W.DWORD), ("dwCount", W.DWORD),
                ("bRawData", W.BYTE * 1)]


WNDPROC = C.WINFUNCTYPE(W.LPARAM, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
user32.RegisterClassW.argtypes = [C.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = W.ATOM
user32.CreateWindowExW.argtypes = [
    W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int,
    W.HWND, W.HMENU, W.HINSTANCE, C.c_void_p]
user32.CreateWindowExW.restype = W.HWND
user32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
user32.DefWindowProcW.restype = W.LPARAM
user32.DestroyWindow.argtypes = [W.HWND]
user32.DestroyWindow.restype = W.BOOL
user32.UnregisterClassW.argtypes = [W.LPCWSTR, W.HINSTANCE]
user32.UnregisterClassW.restype = W.BOOL
user32.RegisterRawInputDevices.argtypes = [
    C.POINTER(RAWINPUTDEVICE), W.UINT, W.UINT]
user32.RegisterRawInputDevices.restype = W.BOOL
user32.GetRawInputData.argtypes = [C.c_void_p, W.UINT, C.c_void_p,
                                   C.POINTER(W.UINT), W.UINT]
user32.GetRawInputData.restype = W.UINT
user32.PeekMessageW.argtypes = [C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT]
user32.PeekMessageW.restype = W.BOOL
user32.TranslateMessage.argtypes = [C.POINTER(W.MSG)]
user32.DispatchMessageW.argtypes = [C.POINTER(W.MSG)]
user32.DispatchMessageW.restype = W.LPARAM

RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
WM_INPUT = 0x00FF
PM_REMOVE = 0x0001
HWND_MESSAGE = W.HWND(-3)
RIM_TYPEKEYBOARD = 1
RIM_TYPEHID = 2


def hexstr(data):
    return " ".join(f"{b:02X}" for b in data)


def reg_plan(devices):
    """Raw Input 注册计划：常用 TLC + 本机枚举到的所有 usage 组合。"""
    combos = {(0x01, 0x06), (0x01, 0x02), (0x0C, 0x01)}
    for d in devices:
        if d.get("openable") and d.get("usage_page"):
            combos.add((d["usage_page"], d["usage"]))
    return sorted(combos)


def raw_input_thread(q, stop, combos, ready):
    """隐藏消息窗口 + WM_INPUT 接收，轮询消息以便干净退出。"""
    wndproc_holder = []

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_INPUT:
            try:
                size = W.UINT(0)
                hdr_sz = C.sizeof(RAWINPUTHEADER)
                user32.GetRawInputData(C.c_void_p(lparam), RID_INPUT, None,
                                       C.byref(size), hdr_sz)
                if size.value:
                    buf = C.create_string_buffer(size.value)
                    got = user32.GetRawInputData(
                        C.c_void_p(lparam), RID_INPUT, buf,
                        C.byref(size), hdr_sz)
                    if got == size.value:
                        hdr = C.cast(buf, C.POINTER(RAWINPUTHEADER)).contents
                        dev = f"0x{(hdr.hDevice or 0):X}"
                        payload_off = hdr_sz
                        raw = bytes(buf.raw)
                        if hdr.dwType == RIM_TYPEKEYBOARD:
                            kb = C.cast(C.byref(buf, payload_off),
                                        C.POINTER(RAWKEYBOARD)).contents
                            q.put(("raw", "keyboard", dev,
                                   f"KB sc=0x{kb.MakeCode:02X} "
                                   f"vk=0x{kb.VKey:02X} fl=0x{kb.Flags:02X} "
                                   f"msg=0x{kb.Message:X}"))
                        elif hdr.dwType == RIM_TYPEHID:
                            rh = C.cast(C.byref(buf, payload_off),
                                        C.POINTER(RAWHID)).contents
                            one, cnt = rh.dwSizeHid, rh.dwCount
                            blob = raw[payload_off + 8:
                                       payload_off + 8 + one * cnt] if one else b""
                            q.put(("raw", "hid", dev, hexstr(blob[:128])))
            except Exception as e:
                q.put(("raw", "error", "-", f"parse:{e}"))
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    cb = WNDPROC(wndproc)
    wndproc_holder.append(cb)  # 防止被 GC
    cls = WNDCLASSW()
    cls.lpfnWndProc = C.cast(cb, C.c_void_p)
    cls.hInstance = kernel32.GetModuleHandleW(None)
    cls.lpszClassName = "EasiCapRawInputProbe"
    kernel32.GetModuleHandleW.argtypes = [W.LPCWSTR]
    kernel32.GetModuleHandleW.restype = W.HMODULE
    cls.hInstance = kernel32.GetModuleHandleW(None)

    if not user32.RegisterClassW(C.byref(cls)):
        q.put(("raw", "error", "-", "RegisterClassW failed"))
        ready.set()
        return
    hwnd = user32.CreateWindowExW(
        0, cls.lpszClassName, "probe", 0, 0, 0, 0, 0,
        HWND_MESSAGE, None, cls.hInstance, None)
    if not hwnd:
        q.put(("raw", "error", "-", "CreateWindowExW failed"))
        ready.set()
        return

    arr = (RAWINPUTDEVICE * len(combos))()
    registered = []
    for i, (page, usage) in enumerate(combos):
        arr[i].usUsagePage = page
        arr[i].usUsage = usage
        arr[i].dwFlags = RIDEV_INPUTSINK
        arr[i].hwndTarget = hwnd
    ok = user32.RegisterRawInputDevices(arr, len(combos), C.sizeof(RAWINPUTDEVICE))
    if not ok:
        # 部分 usage 不被允许时逐个注册，保住可用的那部分
        for i, (page, usage) in enumerate(combos):
            one = (RAWINPUTDEVICE * 1)()
            one[0] = arr[i]
            if user32.RegisterRawInputDevices(one, 1, C.sizeof(RAWINPUTDEVICE)):
                registered.append((page, usage))
    else:
        registered = list(combos)
    q.put(("raw", "info", "-", f"registered {len(registered)} usage TLCs"))
    ready.set()

    msg = W.MSG()
    while not stop.is_set():
        if user32.PeekMessageW(C.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(C.byref(msg))
            user32.DispatchMessageW(C.byref(msg))
        else:
            time.sleep(0.01)
    user32.DestroyWindow(hwnd)
    user32.UnregisterClassW(cls.lpszClassName, cls.hInstance)


def hid_reader(handle, src, q, stop, buflen):
    buf = C.create_string_buffer(max(512, buflen + 1))
    nread = W.DWORD(0)
    while not stop.is_set():
        ok = kernel32.ReadFile(handle, buf, C.sizeof(buf),
                               C.byref(nread), None)
        if stop.is_set():
            return
        if not ok:
            q.put(("hid_error", src, C.get_last_error()))
            return
        q.put(("hid", src, bytes(buf[:nread.value])))


# ---------------------------------------------------------------- 分析
def seewo_compare(hex_text):
    """把帧（允许前导 00 report id）与希沃拍照报文逐字节对照。"""
    try:
        data = bytes(int(x, 16) for x in hex_text.split())
    except ValueError:
        return {"matches": False, "diff": [], "note": "非字节帧（键盘扫描码等）"}
    payload = data[1:] if len(data) > 1 and data[0] == 0x00 else data
    diff = [i for i in range(min(len(payload), len(SEEWO_EXPECTED)))
            if payload[i] != SEEWO_EXPECTED[i]]
    return {
        "matches": payload[:len(SEEWO_EXPECTED)] == SEEWO_EXPECTED,
        "diff": diff,
        "payload_hex": hexstr(payload),
    }


def analyze(frames):
    by_src = defaultdict(list)
    for f in frames:
        by_src[f["src"]].append(f)

    devices_summary = []
    candidates = []
    for src, fs in by_src.items():
        first = fs[0]
        baseline = first["hex"]
        last_hex = None
        changed = 0
        events = []
        for f in fs:
            if f["hex"] != last_hex:
                changed += 1
                last_hex = f["hex"]
                if f["hex"] != baseline:
                    events.append(f)
        counts = Counter(f["hex"] for f in events)
        devices_summary.append({
            "src": src,
            "device": {k: first.get(k) for k in
                       ("vid", "pid", "product", "manufacturer", "label",
                        "usage_page", "usage")},
            "frames_total": len(fs),
            "frames_changed": changed,
            "non_baseline_events": len(events),
            "baseline_hex": baseline[:96],
            "first_t": round(fs[0]["t"], 3),
            "last_t": round(fs[-1]["t"], 3),
            "high_frequency_noise": len(fs) > 200,
        })
        for h, cnt in counts.items():
            ts = [f["t"] for f in events if f["hex"] == h]
            cmp = seewo_compare(h)
            candidates.append({
                "src": src,
                "hex": h,
                "occurrences": cnt,
                "first_t": round(min(ts), 3),
                "last_t": round(max(ts), 3),
                "matches_seewo_photo": cmp["matches"],
                "diff_vs_seewo": cmp["diff"],
                "payload_hex": cmp.get("payload_hex", ""),
                "note": cmp.get("note", ""),
                "high_frequency_noise": len(fs) > 200,
            })

    # 排序：非噪声优先 -> 匹配希沃格式优先 -> 出现次数适中(1~10)优先 -> 次数升序
    def rank(c):
        return (
            1 if c["high_frequency_noise"] else 0,
            0 if c["matches_seewo_photo"] else 1,
            0 if 1 <= c["occurrences"] <= 10 else 1,
            c["occurrences"],
        )
    candidates.sort(key=rank)
    devices_summary.sort(key=lambda d: (d["high_frequency_noise"],
                                        -d["non_baseline_events"]))
    return {
        "devices": devices_summary,
        "photo_key_candidates": candidates[:40],
        "signals_total": len(frames),
    }


def selftest():
    print("=== 自检（合成全通道信号） ===")
    frames = []
    t = 0.0
    for i in range(6):
        frames.append({"t": t, "src": "HID#4", "hex": "00 00 00 00",
                       "vid": 0x1234, "pid": 0x5678, "product": "fake"})
        t += 0.5
    for i in range(3):
        frames.append({"t": t, "src": "HID#4",
                       "hex": "00 BB CC 01 05 00 00", "vid": 0x1234,
                       "pid": 0x5678, "product": "fake"})
        t += 0.2
        frames.append({"t": t, "src": "HID#4", "hex": "00 00 00 00",
                       "vid": 0x1234, "pid": 0x5678, "product": "fake"})
        t += 0.3
    frames.append({"t": t, "src": "RAW/KB",
                   "hex": "KB sc=0x2A vk=0x10 fl=0x00 msg=0x100"})
    r = analyze(frames)
    top = r["photo_key_candidates"][0]
    print("总帧:", r["signals_total"], " 设备通道:", len(r["devices"]))
    print("首选候选:", top["hex"], "次数:", top["occurrences"],
          "符合希沃拍照格式:", top["matches_seewo_photo"])
    ok = (top["matches_seewo_photo"] and top["occurrences"] == 3)
    print("自检结果:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def capture_all(seconds, *, collect_only=False, log_path=None):
    """
    全通道采集 seconds 秒。

    collect_only=True 时由 auto_bridge.py 调用：不写 JSON 报告、不做候选排序，
    直接返回结构化数据（frames 含每帧的设备 VID/PID），交给上层做自动推断。
    独立运行（CLI）时行为不变：输出 all_signals_capture.json / all_signals_raw.log。
    """
    devices = enumerate_hid_devices()
    print_devices(devices)
    combos = reg_plan(devices)
    print(f"Raw Input 将注册 {len(combos)} 个 Usage TLC:",
          ", ".join(f"0x{p:04X}/0x{u:02X}" for p, u in combos[:12]),
          "..." if len(combos) > 12 else "")

    q = queue.Queue()
    stop = threading.Event()
    handles = []
    threads = []

    openable = [d for d in devices if d.get("openable")]
    for d in openable:
        h = _open_hid(d["path"])
        if not h:
            continue
        handles.append(h)
        src = (f"HID#{d['index']} 0x{d['vid']:04X}/0x{d['pid']:04X} "
               f"{d['label'] or d['product'] or '-'}")
        th = threading.Thread(
            target=hid_reader,
            args=(h, src, q, stop, d.get("input_report_length", 0)),
            daemon=True)
        th.start()
        threads.append(th)

    raw_ready = threading.Event()
    raw_th = threading.Thread(
        target=raw_input_thread, args=(q, stop, combos, raw_ready), daemon=True)
    raw_th.start()
    threads.append(raw_th)
    raw_ready.wait(timeout=5)

    print("=" * 78)
    print(f"  【全通道捕获已启动】共 {len(handles)} 个 HID 接口 + Raw Input")
    print(f"  采集 {seconds} 秒，期间请【只按展台的拍照键 3~5 次】，间隔约 1 秒")
    print("  不要按其它键、不要输入密码；其余输入只作背景噪声会被自动降权")
    print("  时间到会自动停止并生成报告，无需任何操作")
    print("=" * 78, flush=True)

    frames = []
    dropped = Counter()
    start = time.time()
    logf = open(log_path or OUT_LOG, "w", encoding="utf-8")
    logf.write("# t(秒)\t来源\t类型\t原始信号(hex / 扫描码)\n")
    deadline = start + seconds
    last_print = 0

    try:
        while time.time() < deadline:
            item = None
            try:
                item = q.get(timeout=0.1)
            except queue.Empty:
                pass
            now = time.time() - start
            # 无条件心跳：即使完全没有输入，也能确认捕获进程仍在正常轮询
            if now - last_print >= 10:
                last_print = now
                print(f"  [{int(now):>3}s / {seconds}s] 已记录 {len(frames)} 帧, "
                      f"活跃通道 {len(set(f['src'] for f in frames))}",
                      flush=True)
            if item is None:
                continue
            kind = item[0]
            if kind == "hid":
                _, src, data = item
                hx = hexstr(data)
                ftype = "hid_report"
            elif kind == "hid_error":
                _, src, err = item
                hx = f"READ_ERR={err}"
                ftype = "hid_error"
            elif kind == "raw":
                _, subtype, dev, hx = item
                src = f"RAW/{subtype}@{dev}"
                ftype = "raw_" + subtype
                if subtype in ("info", "error"):
                    print(f"  [RawInput {subtype}] {hx}", flush=True)
                    continue
            else:
                continue

            if dropped[src] >= MAX_FRAMES_PER_SRC or len(frames) >= MAX_FRAMES_TOTAL:
                dropped[src] += 1
                continue
            frame = {"t": round(now, 3), "src": src, "kind": ftype, "hex": hx}
            # 补充设备信息（供报告用）
            if kind == "hid":
                for d in openable:
                    if src.startswith(f"HID#{d['index']} "):
                        frame.update({k: d.get(k) for k in
                                      ("vid", "pid", "product", "manufacturer",
                                       "label", "usage_page", "usage")})
                        break
            frames.append(frame)
            logf.write(f"{now:8.3f}\t{src}\t{ftype}\t{hx}\n")
    except KeyboardInterrupt:
        print("\n[Ctrl+C] 提前结束")
    finally:
        logf.close()
        stop.set()
        for h in handles:
            try:
                kernel32.CancelIoEx(h, None)
            except Exception:
                pass
        time.sleep(0.2)
        for h in handles:
            kernel32.CloseHandle(h)

    if collect_only:
        return {
            "frames": frames,
            "devices": devices,
            "openable": openable,
            "combos": combos,
            "handles": len(handles),
            "dropped": dict(dropped),
            "duration": round(time.time() - start, 1),
            "log_path": log_path or OUT_LOG,
            "captured_at": datetime.now().isoformat(timespec="seconds"),
        }

    result = analyze(frames)
    report = {
        "purpose": "创维展台拍照键：全通道输入信号捕获（无需设备序号）",
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "duration_seconds": round(time.time() - start, 1),
        "channels": {
            "hid_interfaces_total": len(devices),
            "hid_interfaces_opened": len(handles),
            "raw_input_usage_tlcs": [f"0x{p:04X}/0x{u:02X}" for p, u in combos],
        },
        "hid_device_list": [{k: v for k, v in d.items() if k != "path"}
                            for d in devices],
        "dropped_frames": dict(dropped),
        "seewo_expectation": {
            "frame": hexstr(SEEWO_EXPECTED),
            "meaning": "0xBB 0xCC 固定头 + 0x01 按键事件 + 0x05 Key5=拍照",
            "whitelist_vid": f"0x{SEEWO_WHITELIST_VID:04X}",
            "source": "EasiCamera.Business.dll CommonHidComponent.DataProcess",
        },
        **result,
        "next_step": "从 photo_key_candidates 中确认创维拍照帧，改写为 BB CC 01 05 并满足 VID/PID 白名单",
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n=== 捕获完成 ===")
    print(f"时长 {report['duration_seconds']}s，总信号 {result['signals_total']} 帧，"
          f"活跃通道 {len(result['devices'])} 路")
    print("\n--- 各通道信号统计（非噪声优先）---")
    for d in result["devices"][:15]:
        print(f"  {d['src'][:52]:<52} 帧={d['frames_total']:<6} "
              f"变化={d['frames_changed']:<5} 非空闲事件={d['non_baseline_events']:<5} "
              f"{'[高频噪声]' if d['high_frequency_noise'] else ''}")
    print("\n--- 拍照帧候选 TOP 12 ---")
    for i, c in enumerate(result["photo_key_candidates"][:12], 1):
        mark = " <== 符合希沃拍照格式" if c["matches_seewo_photo"] else ""
        print(f"  {i:>2}. [{c['src'][:38]}] {c['hex'][:60]:<60} "
              f"x{c['occurrences']} t={c['first_t']}s{mark}")
    if not result["photo_key_candidates"]:
        print("  （无变化信号：请确认展台已连接、按键确实产生输入）")
    print(f"\n结果: {OUT_JSON}\n原始: {OUT_LOG}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="创维展台全通道输入信号捕获")
    ap.add_argument("--list", action="store_true", help="仅列出 HID 设备与 Raw Input 注册计划")
    ap.add_argument("--seconds", type=int, default=120, help="自动结束秒数（默认 120）")
    ap.add_argument("--selftest", action="store_true", help="无硬件自检")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if os.name != "nt":
        print("此脚本仅支持 Windows")
        return 1
    devices = enumerate_hid_devices()
    if args.list:
        print_devices(devices)
        combos = reg_plan(devices)
        print("Raw Input 注册计划:",
              ", ".join(f"0x{p:04X}/0x{u:02X}" for p, u in combos))
        return 0
    return capture_all(args.seconds)


if __name__ == "__main__":
    sys.exit(main())
