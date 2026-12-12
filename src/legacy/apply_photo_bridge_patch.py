#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
【历史文件 / legacy】希沃视频展台 EasiCamera 2.1.0.4352 —— 创维展台「拍照键」协议转换补丁生成器

注意：这是 2026-11-06 的初版脚本，参数写死为创维 0x1986/0x1119，仅作复现对照保留。
      通用版请改用仓库中的 src/bridge_patch.py（参数化）或 src/auto_bridge.py（自动推断）。
      路径已按仓库结构调整为 binaries/。

从【原版】 EasiCamera.Business.dll 出发，一次性应用两个补丁：
  P1 隐藏「展台按键失效」弹窗：MethodDef rid=105 方法体 -> ret
  P2 创维拍照键协议转换：
     a) CameraService.CreateCameraController 中 12 处
        new CommonHidComponent(8183, XXXX) 的 VID/PID 改为
        0x1986 / 0x1119（创维展台按键 HID 设备）
     b) CommonHidComponent.DataProcess 的报文判定改为识别创维帧
        创维 input report(23B): 00 11 00 00 ...
        HidLibrary 剥掉 report id 后 Data = 11 00 00 00 ...
        原判定: data[0]==BB && data[1]==CC && data[2]==1 -> key=data[3]
        新判定: data[0]==11 && data[1]==0  && data[2]==0 -> key=5 (拍照)
        松开帧 00 00 00... 与其它按键码 !=0x11 全部被丢弃

所有改动均为【等长字节替换】，不增删 IL、不移动任何分支目标。

用法：
  python apply_photo_bridge_patch.py            # 生成补丁版 DLL（不部署）
  python apply_photo_bridge_patch.py --verify  # 校验现有补丁版
输出： EasiCamera.Business.dll.photobridge
"""

import argparse
import os
import shutil
import struct
import sys

import dnfile
from dncil.cil.body.reader import read_method_body_from_bytes

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))   # src/legacy -> src -> 仓库根
ORIG = os.path.join(REPO, "binaries", "EasiCamera.Business.dll.orig")
OUT = os.path.join(REPO, "binaries", "EasiCamera.Business.dll.photobridge")

VID_SEEWO, PID_SEEWO = 8183, None
VID_SKYWORTH, PID_SKYWORTH = 0x1986, 0x1119
DIALOG_METHOD_RID = 105
DIALOG_ORIG_CODESIZE = 302


def owner_of(pe, rid):
    for t in pe.net.mdtables.TypeDef:
        ml = [r.row_index for r in t.MethodList]
        if ml and min(ml) <= rid <= max(ml):
            return str(t.TypeNamespace) + "." + str(t.TypeName)
    return "?"


def method_body(pe, rid):
    m = pe.net.mdtables.MethodDef[rid - 1]
    off = pe.get_offset_from_rva(m.Rva)
    b = read_method_body_from_bytes(pe.__data__[off:off + 0x8000])
    return m, off, list(b.instructions)


def find_method(pe, type_suffix, name):
    r = [i for i, m in enumerate(pe.net.mdtables.MethodDef, 1)
         if str(m.Name) == name and owner_of(pe, i).endswith(type_suffix)]
    if len(r) != 1:
        raise RuntimeError(f"定位 {type_suffix}.{name} 失败，命中 {r}")
    return r[0]


def patch(data, off, expected_opcode, new_bytes, note):
    """在 file offset=off 处替换（等长），并校验原操作码。"""
    if data[off] != expected_opcode:
        raise RuntimeError(f"{note}: 操作码不符 {hex(data[off])} != {hex(expected_opcode)} @ {hex(off)}")
    old = bytes(data[off:off + len(new_bytes) + 1])
    data[off + 1:off + 1 + len(new_bytes)] = new_bytes
    return old


def build():
    if not os.path.isfile(ORIG):
        raise RuntimeError(f"缺少原版备份: {ORIG}")
    shutil.copyfile(ORIG, OUT)
    pe = dnfile.dnPE(OUT)
    data = bytearray(pe.__data__)
    mdt = pe.net.mdtables
    log = []

    # ---------------- P1: 隐藏按键失效弹窗 ----------------
    m = mdt.MethodDef[DIALOG_METHOD_RID - 1]
    off = pe.get_offset_from_rva(m.Rva)
    fs = struct.unpack_from("<H", data, off)[0]
    cs = struct.unpack_from("<I", data, off + 4)[0]
    if not (fs & 3 == 3 and ((fs >> 12) & 0xF) == 3 and cs == DIALOG_ORIG_CODESIZE):
        raise RuntimeError("P1: 弹窗方法头不符合预期（原版校验失败）")
    struct.pack_into("<H", data, off, fs & ~0x0008)   # 去掉 MoreSecs / EH 表
    struct.pack_into("<I", data, off + 4, 1)          # codesize = 1
    data[off + 12] = 0x2A                             # ret
    for i in range(off + 13, off + 12 + DIALOG_ORIG_CODESIZE):
        data[i] = 0
    log.append(f"P1 弹窗方法 rid={DIALOG_METHOD_RID} -> ret (codesize {cs} -> 1)")

    # ---------------- P2a: VID / PID -> 创维 ----------------
    ctor = find_method(pe, "CommonHidComponent", ".ctor")
    sites = []
    for rid, mm in enumerate(mdt.MethodDef, 1):
        try:
            _, moff, ins = method_body(pe, rid)
        except Exception:
            continue  # 无 IL 体的方法（抽象/接口/PInvoke）
        for j, x in enumerate(ins):
            if not str(x.opcode).startswith("newobj"):
                continue
            op = x.operand
            trid = op.rid if hasattr(op, "rid") else None
            if trid != ctor:
                continue
            a, b = ins[j - 2], ins[j - 1]
            if str(a.opcode) != "ldc.i4" or str(b.opcode) != "ldc.i4":
                raise RuntimeError(f"P2a: newobj @{rid} 前两条不是 ldc.i4")
            pa = moff + a.offset + 1
            pb = moff + b.offset + 1
            if int(a.operand) != VID_SEEWO:
                raise RuntimeError(f"P2a: 非预期 VID {a.operand}")
            patch(data, pa - 1, 0x20, struct.pack("<i", VID_SKYWORTH), f"rid{rid} VID")
            patch(data, pb - 1, 0x20, struct.pack("<i", PID_SKYWORTH), f"rid{rid} PID")
            sites.append((rid, int(b.operand), x.offset))
    if not sites:
        raise RuntimeError("P2a: 未找到任何 CommonHidComponent 构造调用")
    log.append(f"P2a {len(sites)} 处构造调用 VID/PID -> "
               f"0x{VID_SKYWORTH:04X}/0x{PID_SKYWORTH:04X}; "
               f"原 PID 列表={sorted(set(s[1] for s in sites))}")

    # ---------------- P2b: DataProcess 报文判定 ----------------
    dp = find_method(pe, "CommonHidComponent", "DataProcess")
    _, doff, ins = method_body(pe, dp)
    byoff = {x.offset: x for x in ins}

    def chk(iloff, opname, operand=None):
        x = byoff.get(iloff)
        if x is None or str(x.opcode) != opname:
            raise RuntimeError(f"P2b: IL_{iloff:04x} 不是 {opname}")
        if operand is not None and int(x.operand) != operand:
            raise RuntimeError(f"P2b: IL_{iloff:04x} operand {x.operand} != {operand}")
        return x

    x1 = chk(0x25, "ldc.i4", 187)     # BB -> 11
    x2 = chk(0x32, "ldc.i4", 204)     # CC -> 00
    x3 = chk(0x3f, "ldc.i4.1")        # data[2]==1 -> ==0
    # IL_004b..4d = ldloc.0 / ldc.i4.3 / ldelem.u1 -> ldc.i4.5 / nop / nop
    if bytes(data[doff + 0x4b:doff + 0x4e]) != b"\x06\x19\x91":
        raise RuntimeError("P2b: IL_004b 取 key 的指令序列不符")
    if str(byoff[0x4e].opcode) != "stloc.1":
        raise RuntimeError("P2b: IL_004e 不是 stloc.1")

    patch(data, doff + x1.offset, 0x20, struct.pack("<i", 0x11), "data[0]==BB")
    patch(data, doff + x2.offset, 0x20, struct.pack("<i", 0x00), "data[1]==CC")
    data[doff + x3.offset] = 0x16   # ldc.i4.0
    data[doff + 0x4b:doff + 0x4e] = b"\x1b\x00\x00"  # ldc.i4.5 + nop + nop
    log.append(f"P2b DataProcess rid={dp}: BB CC 01/data[3] -> 11 00 00/常量5")

    with open(OUT, "r+b") as f:
        f.seek(0)
        f.write(bytes(data))
    return log


def verify(path):
    pe = dnfile.dnPE(path)
    data = pe.__data__
    mdt = pe.net.mdtables
    out = []

    m = mdt.MethodDef[DIALOG_METHOD_RID - 1]
    off = pe.get_offset_from_rva(m.Rva)
    cs = struct.unpack_from("<I", data, off + 4)[0]
    out.append(f"P1 弹窗方法 codesize={cs}, 首字节={hex(data[off+12])} "
               f"{'OK' if cs == 1 and data[off+12] == 0x2A else 'FAIL'}")

    ctor = find_method(pe, "CommonHidComponent", ".ctor")
    vals = set()
    for rid, mm in enumerate(mdt.MethodDef, 1):
        try:
            _, moff, ins = method_body(pe, rid)
        except Exception:
            continue
        for j, x in enumerate(ins):
            if str(x.opcode).startswith("newobj") and getattr(x.operand, "rid", None) == ctor:
                vals.add((int(ins[j-2].operand), int(ins[j-1].operand)))
    out.append(f"P2a 构造参数集合: {sorted(vals)} "
               f"{'OK' if vals == {(VID_SKYWORTH, PID_SKYWORTH)} else 'FAIL'}")

    dp = find_method(pe, "CommonHidComponent", "DataProcess")
    _, doff, ins = method_body(pe, dp)
    byoff = {x.offset: x for x in ins}
    c0, c1, c2 = (byoff[0x25].operand, byoff[0x32].operand, str(byoff[0x3f].opcode))
    keyseq = bytes(data[doff + 0x4b:doff + 0x4e])
    ok = (int(c0) == 0x11 and int(c1) == 0 and c2 == "ldc.i4.0"
          and keyseq == b"\x1b\x00\x00")
    out.append(f"P2b 判定常量: data[0]=={c0}, data[1]=={c1}, data[2]{c2}, "
               f"key 序列={keyseq.hex(' ')} {'OK' if ok else 'FAIL'}")
    out.append(f"MethodDef 数量: {len(pe.net.mdtables.MethodDef)} (元数据解析成功)")
    return out


def replay_logic(report):
    """按补丁后的判定逻辑回放一帧真实创维 input report。"""
    # HidLibrary: Data = report[1:]  (剥掉 report id)
    d = report[1:]
    if d is None or len(d) <= 3 or d[0] != 0x11 or d[1] != 0 or d[2] != 0:
        return None
    return 5  # 强制 Key5 -> hw_captureImage


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true", help="校验现有补丁版")
    ap.add_argument("--path", default=OUT)
    args = ap.parse_args()

    if args.verify:
        print("\n".join(verify(args.path)))
        return 0

    log = build()
    print("=== 补丁生成 ===")
    for l in log:
        print("  " + l)
    print("\n=== 回读校验 ===")
    for l in verify(OUT):
        print("  " + l)

    press = bytes([0x00, 0x11] + [0x00] * 21)
    release = bytes([0x00] * 23)
    other = bytes([0x00, 0x12] + [0x00] * 21)
    print("\n=== 真实报文回放（只放行拍照键） ===")
    for name, frame in [("拍照按下", press), ("松开", release), ("其它按键", other)]:
        print(f"  {name:<8} {frame[:4].hex(' ')} ... -> "
              f"{'Key5 拍照' if replay_logic(frame) == 5 else '忽略'}")

    print(f"\n输出: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
