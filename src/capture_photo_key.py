#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
创维视频展台 —— 拍照键 信号报文捕获脚本（仅拍照键，不处理其它按键）

用途：
  捕获创维展台在按下「拍照键」时通过 USB HID 上报的原始 input report，
  并与希沃视频展台(EasiCamera)期望的拍照报文 BB CC 01 05 做对照，
  为后续「只修复拍照键」的协议桥接提供数据。

特点：
  * 零第三方依赖，直接调用 Windows SetupAPI / hid.dll / kernel32
  * 只关注拍照键：采集期间请只按拍照键，脚本只输出拍照键候选报文
  * 不读取、不解析其它按键的功能语义
  * 支持 --selftest 用合成报文自检（无需展台硬件）

用法：
  python capture_photo_key.py --list                 # 列出所有 HID 设备
  python capture_photo_key.py --capture             # 交互选择设备并捕获
  python capture_photo_key.py --capture --index 3   # 直接指定设备序号
  python capture_photo_key.py --capture --vid 0x1234 --pid 0x5678
  python capture_photo_key.py --selftest             # 无硬件自检

输出：
  photo_key_capture.json   候选拍照报文 + 设备信息 + 希沃期望格式对照
  photo_key_raw.log        全量原始报文（含时间戳）
"""

import argparse
import ctypes as C
import json
import msvcrt
import os
import queue
import struct
import sys
import threading
import time
from collections import Counter
from ctypes import wintypes as W
from datetime import datetime

# ---------------------------------------------------------------- 控制台编码
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

# 希沃端期望的拍照报文（来自 EasiCamera.Business.dll 反编译）
#   CommonHidComponent.DataProcess:
#       data[0]==0xBB && data[1]==0xCC && data[2]==0x01 -> key = data[3]
#       key==5 -> 拍照 (hw_captureImage / HidMessage.Key5)
SEEWO_EXPECTED = bytes([0xBB, 0xCC, 0x01, 0x05])
SEEWO_WHITELIST_VID = 0x1FF7  # 8183，希沃展台厂商 ID

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_JSON = os.path.join(HERE, "photo_key_capture.json")
OUT_LOG = os.path.join(HERE, "photo_key_raw.log")

# ---------------------------------------------------------------- Win32 HID
kernel32 = C.WinDLL("kernel32", use_last_error=True)
setupapi = C.WinDLL("setupapi", use_last_error=True)
hiddll = C.WinDLL("hid", use_last_error=True)


class GUID(C.Structure):
    _fields_ = [("Data1", W.DWORD), ("Data2", W.WORD),
                ("Data3", W.WORD), ("Data4", W.BYTE * 8)]


class SP_DEVICE_INTERFACE_DATA(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("InterfaceClassGuid", GUID),
                ("Flags", W.DWORD), ("Reserved", C.c_size_t)]


class SP_DEVICE_INTERFACE_DETAIL_DATA_W(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("DevicePath", W.WCHAR * 1)]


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
for _fn in ("HidD_GetManufacturerString", "HidD_GetProductString",
            "HidD_GetSerialNumberString"):
    getattr(hiddll, _fn).argtypes = [C.c_void_p, C.c_void_p, W.ULONG]
    getattr(hiddll, _fn).restype = W.BOOLEAN


def _hid_string(fn, handle):
    buf = C.create_unicode_buffer(256)
    if fn(handle, buf, C.sizeof(buf)):
        return buf.value
    return ""


def _usage_label(page, usage):
    """仅用于标注设备类型，不解析按键语义。"""
    if page == 0x01 and usage == 0x06:
        return "键盘"
    if page == 0x01 and usage == 0x02:
        return "鼠标"
    if page == 0x0C:
        return "消费类控制(多媒体键)"
    if page >= 0xFF00:
        return "厂商自定义"
    return ""


def enumerate_hid_devices():
    """枚举所有 HID 接口，返回设备信息列表。"""
    devinfo = setupapi.SetupDiGetClassDevsW(
        C.byref(GUID_DEVINTERFACE_HID), None, None,
        DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if not devinfo or devinfo == INVALID_HANDLE_VALUE:
        raise RuntimeError("SetupDiGetClassDevsW 失败，请以管理员身份运行")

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

            handle = kernel32.CreateFileW(
                path, GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
            if not handle or handle == INVALID_HANDLE_VALUE:
                devices.append({"index": idx, "path": path,
                                "openable": False, "error": C.get_last_error()})
                continue

            attrs = HIDD_ATTRIBUTES()
            attrs.Size = C.sizeof(attrs)
            hiddll.HidD_GetAttributes(handle, C.byref(attrs))

            usage = usage_page = in_len = 0
            preparsed = C.c_void_p()
            if hiddll.HidD_GetPreparsedData(handle, C.byref(preparsed)):
                caps = C.create_string_buffer(128)  # 远大于 HIDP_CAPS
                hiddll.HidP_GetCaps(preparsed, caps)
                usage, usage_page, in_len = struct.unpack_from("<HHH", caps, 0)
                hiddll.HidD_FreePreparsedData(preparsed)

            manufacturer = _hid_string(hiddll.HidD_GetManufacturerString, handle)
            product = _hid_string(hiddll.HidD_GetProductString, handle)
            kernel32.CloseHandle(handle)

            devices.append({
                "index": idx, "path": path, "openable": True,
                "vid": attrs.VendorID, "pid": attrs.ProductID,
                "version": attrs.VersionNumber,
                "manufacturer": manufacturer, "product": product,
                "usage_page": usage_page, "usage": usage,
                "input_report_length": in_len,
                "label": _usage_label(usage_page, usage),
            })
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(devinfo)
    return devices


def print_devices(devices):
    print("\n=== 本机 HID 设备 ===")
    print("序号  VID     PID     类型              厂商 / 产品                         报告长度")
    print("-" * 96)
    for d in devices:
        if not d.get("openable"):
            print(f"{d['index']:>3}   (无法打开, err={d.get('error')})  {d['path'][-60:]}")
            continue
        vid, pid = d["vid"], d["pid"]
        flag = ""
        if vid == SEEWO_WHITELIST_VID:
            flag = "  <- 希沃自家展台"
        lbl = d["label"] or "-"
        name = f"{d['manufacturer']} / {d['product']}".strip(" /")
        print(f"{d['index']:>3}   0x{vid:04X}  0x{pid:04X}  {lbl:<16} "
              f"{name[:36]:<36} {d['input_report_length']:>3}{flag}")
    print("-" * 96)
    print("提示：创维展台通常是「厂商自定义」或非希沃 VID 的那一项；")
    print("      若按键模拟键盘，也可能显示为「键盘」——请按实际接线挑选。\n")


# ---------------------------------------------------------------- 捕获与分析
def hexstr(data):
    return " ".join(f"{b:02X}" for b in data)


def reader_thread(handle, q, stop_event):
    """同步 ReadFile 阻塞读取；作为 daemon 线程运行，随进程退出而结束。"""
    buf = C.create_string_buffer(512)
    nread = W.DWORD(0)
    while not stop_event.is_set():
        ok = kernel32.ReadFile(handle, buf, 512, C.byref(nread), None)
        if not ok:
            q.put(("error", C.get_last_error()))
            return
        q.put(("data", bytes(buf[:nread.value])))


def analyze(frames, expected=SEEWO_EXPECTED):
    """只做拍照键归纳：以状态变化帧为依据，统计重复出现的按下帧。"""
    baseline = frames[0][1] if frames else b""
    changed = []
    last = None
    for ts, data in frames:
        if data != last:
            changed.append((ts, data))
            last = data

    counts = Counter()
    first_seen = {}
    for ts, data in changed:
        if data == baseline:          # 松开 / 回到空闲，不计入按键
            continue
        h = data.hex().upper()
        counts[h] += 1
        first_seen.setdefault(h, ts)

    candidates = []
    for h, cnt in counts.most_common(5):
        data = bytes.fromhex(h)
        payload = data[1:] if len(data) > 1 and data[0] == 0x00 else data
        diff = [i for i in range(min(len(payload), len(expected)))
                if payload[i] != expected[i]]
        candidates.append({
            "hex": hexstr(data),
            "hex_no_report_id": hexstr(payload),
            "length": len(data),
            "occurrences": cnt,
            "first_seen": first_seen[h],
            "matches_seewo_photo": payload[:len(expected)] == expected,
            "diff_vs_seewo_at_bytes": diff,
        })
    return {
        "baseline_idle_frame": hexstr(baseline),
        "frames_total": len(frames),
        "frames_changed": len(changed),
        "photo_key_candidates": candidates,
        "seewo_expected_photo_frame": hexstr(expected),
    }


def capture(device, seconds, expected):
    handle = kernel32.CreateFileW(
        device["path"], GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
    if not handle or handle == INVALID_HANDLE_VALUE:
        raise RuntimeError(f"打开设备失败 (err={C.get_last_error()})，"
                           "请尝试以管理员身份运行，或确认设备未被独占")

    print(f"\n已打开设备 #{device['index']}  VID=0x{device['vid']:04X} "
          f"PID=0x{device['pid']:04X}  {device['manufacturer']} {device['product']}")
    print("=" * 74)
    print("  现在请【只按拍照键】，连按 3~5 次，每次间隔约 1 秒")
    print("  不要按其它按键；其它按键产生的帧会被忽略/污染统计")
    print("  捕获期间请勿输入密码等敏感信息")
    print("  按 q 结束（或等待自动超时）")
    print("=" * 74)

    q = queue.Queue()
    stop = threading.Event()
    th = threading.Thread(target=reader_thread, args=(handle, q, stop), daemon=True)
    th.start()

    frames = []
    raw_lines = []
    deadline = time.time() + seconds
    last_printed = None
    try:
        while time.time() < deadline:
            try:
                kind, payload = q.get(timeout=0.1)
            except queue.Empty:
                pass
            else:
                if kind == "error":
                    print(f"[!] ReadFile 错误 err={payload}，设备可能已拔出")
                    break
                ts = datetime.now().isoformat(timespec="milliseconds")
                frames.append((ts, payload))
                raw_lines.append(f"{ts}\t{hexstr(payload)}")
                if payload != last_printed:
                    print(f"  {ts[11:]}  {hexstr(payload)}")
                    last_printed = payload
            if msvcrt.kbhit() and msvcrt.getwch().lower() == "q":
                break
    except KeyboardInterrupt:
        print("\n[Ctrl+C] 结束捕获")
    finally:
        stop.set()
        # 取消读线程里挂起的同步 ReadFile，否则无数据时进程无法干净退出
        try:
            kernel32.CancelIoEx(handle, None)
        except Exception:
            pass
        time.sleep(0.1)
        kernel32.CloseHandle(handle)

    result = analyze(frames, expected)
    report = {
        "purpose": "仅拍照键：创维展台 -> 希沃视频展台 协议桥接前置捕获",
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "device": {k: v for k, v in device.items() if k != "path"},
        "seewo_expectation": {
            "frame": hexstr(expected),
            "meaning": "0xBB 0xCC 固定头 + 0x01 按键事件 + 0x05 Key5=拍照",
            "whitelist_vid": f"0x{SEEWO_WHITELIST_VID:04X}",
            "source": "EasiCamera.Business.dll CommonHidComponent.DataProcess",
        },
        **result,
        "next_step": "把候选报文改写成希沃格式 BB CC 01 05 并满足 VID/PID 白名单，仅需处理拍照键",
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    with open(OUT_LOG, "w", encoding="utf-8") as f:
        f.write("# timestamp\traw HID input report (hex)\n")
        f.write("\n".join(raw_lines) + "\n")

    print("\n=== 捕获结果（仅拍照键） ===")
    print(f"总帧数 {result['frames_total']}，状态变化帧 {result['frames_changed']}")
    print(f"空闲基线帧: {result['baseline_idle_frame']}")
    print(f"希沃期望拍照帧: {result['seewo_expected_photo_frame']}")
    if result["photo_key_candidates"]:
        for i, c in enumerate(result["photo_key_candidates"], 1):
            print(f"  候选{i}: {c['hex']:<48} 出现 {c['occurrences']} 次 "
                  f"{'[已符合希沃格式]' if c['matches_seewo_photo'] else ''}")
    else:
        print("  未捕获到变化帧：请确认设备选择正确、拍照键确实触发了 HID 报告")
    print(f"\n结果已保存: {OUT_JSON}")
    print(f"原始报文:   {OUT_LOG}")


def selftest():
    """无硬件自检：模拟空闲帧 + 3 次拍照帧，验证归纳逻辑。"""
    print("=== 自检（合成报文，无需展台） ===")
    frames = []
    idle = bytes([0x00] * 8)
    press = bytes([0x00, 0xBB, 0xCC, 0x01, 0x05, 0x00, 0x00, 0x00, 0x00])
    frames.append(("t0", idle))
    for i in range(3):
        frames.append((f"t{i+1}a", press))
        frames.append((f"t{i+1}b", idle))
    r = analyze(frames)
    print("总帧:", r["frames_total"], " 变化帧:", r["frames_changed"])
    for c in r["photo_key_candidates"]:
        print("  候选:", c["hex"], "次数:", c["occurrences"],
              "符合希沃拍照格式:", c["matches_seewo_photo"])
    ok = (r["photo_key_candidates"] and
          r["photo_key_candidates"][0]["occurrences"] == 3 and
          r["photo_key_candidates"][0]["matches_seewo_photo"])
    print("自检结果:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def parse_hex_arg(s):
    return int(s, 16) if s else None


def main():
    ap = argparse.ArgumentParser(
        description="创维展台拍照键 HID 报文捕获（仅拍照键）")
    ap.add_argument("--list", action="store_true", help="列出本机 HID 设备")
    ap.add_argument("--capture", action="store_true", help="开始捕获")
    ap.add_argument("--index", type=int, help="设备序号（见 --list）")
    ap.add_argument("--vid", type=parse_hex_arg, help="设备 VID，如 0x1FF7")
    ap.add_argument("--pid", type=parse_hex_arg, help="设备 PID，如 0x0F16")
    ap.add_argument("--seconds", type=int, default=60, help="自动结束秒数（默认 60）")
    ap.add_argument("--expected", default="BB CC 01 05",
                    help="希沃期望的拍照报文（默认 BB CC 01 05）")
    ap.add_argument("--selftest", action="store_true", help="无硬件自检")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not (args.list or args.capture):
        ap.print_help()
        return 0
    if os.name != "nt":
        print("此脚本仅支持 Windows")
        return 1

    expected = bytes(int(x, 16) for x in args.expected.split())

    devices = enumerate_hid_devices()
    if args.list or not args.capture:
        print_devices(devices)
        return 0

    # 选择设备
    chosen = None
    if args.vid is not None and args.pid is not None:
        chosen = next((d for d in devices if d.get("vid") == args.vid
                       and d.get("pid") == args.pid and d.get("openable")), None)
        if not chosen:
            print(f"未找到 VID=0x{args.vid:04X} PID=0x{args.pid:04X} 的设备")
            print_devices(devices)
            return 1
    elif args.index is not None:
        chosen = next((d for d in devices if d["index"] == args.index), None)
        if not chosen or not chosen.get("openable"):
            print(f"序号 {args.index} 不可用")
            print_devices(devices)
            return 1
    else:
        print_devices(devices)
        # 优先推荐：可打开、非键鼠、非希沃自家 VID 的设备
        pool = [d for d in devices if d.get("openable")
                and d["vid"] != SEEWO_WHITELIST_VID
                and d["label"] not in ("键盘", "鼠标")]
        if len(pool) == 1:
            chosen = pool[0]
            print(f"自动选择唯一可疑展台设备 #{chosen['index']}\n")
        else:
            try:
                s = input("请输入创维展台的设备序号: ").strip()
                n = int(s)
                chosen = next((d for d in devices if d["index"] == n), None)
            except (ValueError, EOFError):
                chosen = None
            if not chosen or not chosen.get("openable"):
                print("序号无效")
                return 1

    capture(chosen, args.seconds, expected)
    return 0


if __name__ == "__main__":
    sys.exit(main())
