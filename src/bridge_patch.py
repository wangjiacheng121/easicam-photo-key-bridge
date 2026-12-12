#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
bridge_patch.py —— EasiCamera「拍照键」通用协议转换补丁生成器（参数化）

原始成果是 apply_photo_bridge_patch.py（创维 0x1986/0x1119 专用、写死报文 00 11 00）。
本模块把设备身份与报文特征全部参数化，使任意第三方展台都能生成自己的补丁。

原理（全部为【等长 IL 字节替换】，不增删指令、不移动任何分支目标）：

  目标文件   EasiCamera 2.1.0.4352 / Main / EasiCamera.Business.dll（.NET Framework 程序集）
  目标方法   CommonHidComponent.DataProcess / CameraService.CreateCameraController /
             MethodDef rid=105（按键失效弹窗）

  P1  弹窗隐藏
      rid=105 方法体 -> 单条 ret，并清掉方法头 MoreSecs（异常表）标志。
      作用：第三方展台没有希沃私有协议应答时，不再弹「检测到展台按键失效，是否重启软件？」。

  P2a 设备身份
      12 处 new CommonHidComponent(8183, PID) 的 VID/PID 常量改为目标展台的 VID/PID。
      8183 = 0x1FF7 是希沃自家 VID；改写后希沃才会去打开第三方展台的 HID 接口。

  P2b 报文判定
      原版: data[0]==0xBB && data[1]==0xCC && data[2]==1  -> key = data[3]
      补丁: data[0]==C0   && data[1]==C1   && data[2]==C2 -> key = <常量, 默认 5 拍照>
      C0/C1 用 ldc.i4 (0x20 + 4 字节立即数)，可取 0..255；
      C2 原指令是 1 字节的 ldc.i4.1，只能换成同样 1 字节的 ldc.i4.N，故 C2 ∈ 0..8；
      key 原指令序列 ldloc.0 / ldc.i4.3 / ldelem.u1 (06 19 91)
          改为 ldc.i4.<key> / nop / nop，故 key ∈ 0..8（拍照 = Key5）。

  注意：HidLibrary.HidReport.Data 会剥掉 input report 的第 0 字节（report id），
  因此希沃代码看到的 data 是 report[1:]。本模块的 signature_from_frames() 已按此处理。

用法：
  python bridge_patch.py --preset skyworth                 # 用预设生成创维补丁
  python bridge_patch.py --vid 0x1986 --pid 0x1119 --sig 11,00,00
  python bridge_patch.py --spec config/last_bridge.json    # 用 auto_bridge 推断出的配置
  python bridge_patch.py --verify [path] --preset skyworth
  python bridge_patch.py --selftest                      # 无副作用全流程自检

依赖：dnfile、dncil（见仓库根 requirements.txt）
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import shutil
import struct
import sys
import tempfile
from dataclasses import asdict, dataclass
from typing import Optional

try:
    import dnfile
    from dncil.cil.body.reader import read_method_body_from_bytes
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "缺少依赖，请执行: python -m pip install -r requirements.txt\n"
        f"({exc})")

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

# ---------------------------------------------------------------- 路径与常量
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_ORIG = os.path.join(REPO, "binaries", "EasiCamera.Business.dll.orig")
DEFAULT_OUT = os.path.join(REPO, "binaries", "EasiCamera.Business.dll.bridge")
PRESET_FILE = os.path.join(REPO, "config", "presets.json")

APP_MAIN = os.path.join(
    os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    "Seewo", "EasiCamera", "EasiCamera_2.1.0.4352", "Main")
DLL_NAME = "EasiCamera.Business.dll"
INSTALLED_DLL = os.path.join(APP_MAIN, DLL_NAME)
EASICAM_EXE = os.path.join(APP_MAIN, "EasiCamera.exe")

SEEWO_ORIG_VID = 8183          # 0x1FF7，原版白名单 VID
DIALOG_METHOD_RID = 105       # 「按键失效」弹窗方法
DIALOG_ORIG_CODESIZE = 302

# CommonHidComponent.DataProcess 中的 IL 偏移（相对方法体起始）
IL_C0 = 0x25                  # ldc.i4 187 (0xBB)
IL_C1 = 0x32                  # ldc.i4 204 (0xCC)
IL_C2 = 0x3F                  # ldc.i4.1
IL_KEYSEQ = 0x4B              # ldloc.0 / ldc.i4.3 / ldelem.u1
IL_STLOC = 0x4E               # stloc.1
ORIG_KEYSEQ = b"\x06\x19\x91"
ORIG_C0, ORIG_C1, ORIG_C2 = 187, 204, 1

LDC_I4_0 = 0x16               # ldc.i4.0 ... ldc.i4.8 = 0x16..0x1E
LDC_I4 = 0x20                 # ldc.i4 <int32>
RET = 0x2A
NOP = 0x00

SEEWO_VID = 0x1FF7           # 用于判断候选设备是否为希沃自家


# ---------------------------------------------------------------- 规格对象
@dataclass
class BridgeSpec:
    """一次桥接所需的全部参数。可由 auto_bridge 自动推断，也可手工/预设提供。"""
    vid: int
    pid: int
    sig: tuple = (0x11, 0x00, 0x00)      # DataProcess 判定的 (C0, C1, C2)
    key: int = 5                          # 目标 HidMessage 枚举值，5 = Key5 = 拍照
    name: str = "third-party presenter"
    report_length: Optional[int] = None
    frame_hex: str = ""                   # 按下帧（含 report id）
    baseline_hex: str = ""                # 空闲/松开帧（含 report id）
    source: str = "manual"
    note: str = ""

    def validate(self):
        if not (0 <= self.vid <= 0xFFFF and 0 <= self.pid <= 0xFFFF):
            raise ValueError(f"VID/PID 必须是 0..0xFFFF: {self.vid:#x}/{self.pid:#x}")
        if isinstance(self.sig, list):
            self.sig = tuple(self.sig)
        if len(self.sig) != 3 or any(not (0 <= int(x) <= 255) for x in self.sig):
            raise ValueError(f"sig 必须是 3 个 0..255 的字节: {self.sig}")
        if not (0 <= int(self.sig[2]) <= 8):
            raise ValueError(
                f"C2={self.sig[2]} 无法编码：IL_003f 是 1 字节 ldc.i4.1，"
                "等长替换只能改成 ldc.i4.0..8，因此 C2 必须在 0..8。")
        if not (0 <= int(self.key) <= 8):
            raise ValueError(f"key={self.key} 无法编码：仅支持 ldc.i4.0..8 (0..8)")

    def to_dict(self):
        d = asdict(self)
        d["sig"] = list(self.sig)
        d["vid_hex"] = f"0x{self.vid:04X}"
        d["pid_hex"] = f"0x{self.pid:04X}"
        return d

    @classmethod
    def from_dict(cls, d):
        known = {k: d[k] for k in
                 ("vid", "pid", "sig", "key", "name", "report_length",
                  "frame_hex", "baseline_hex", "source", "note") if k in d}
        obj = cls(**known)
        if isinstance(obj.vid, str):
            obj.vid = int(obj.vid, 0)
        if isinstance(obj.pid, str):
            obj.pid = int(obj.pid, 0)
        obj.validate()
        return obj


def load_preset(name="skyworth", path=PRESET_FILE):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if name not in data["presets"]:
        raise KeyError(f"预设 {name!r} 不存在，可用: {list(data['presets'])}")
    return BridgeSpec.from_dict(data["presets"][name])


# ---------------------------------------------------------------- 帧 -> 签名
def parse_hex(text):
    """'00 11 00 ...' -> bytes；忽略非十六进制 token（如 READ_ERR=...）。"""
    out = []
    for tok in str(text).replace("\t", " ").split():
        try:
            out.append(int(tok, 16))
        except ValueError:
            return None
    return bytes(out)


def signature_from_frames(press: bytes, baseline: bytes):
    """
    由「按下帧」与「空闲/松开帧」推导 DataProcess 的 (C0, C1, C2)。

    HidLibrary 剥掉 report id，故取 report[1:4]。
    约束：
      1) 前 3 字节必须与空闲帧不同，否则松开帧也会命中（重复拍照/误触发）；
      2) C2 必须能用单字节 ldc.i4.N 编码（0..8）。
    """
    if not press or len(press) < 4:
        raise ValueError("按下帧太短（至少需要 report id + 3 字节）")
    d = press[1:4]
    b = baseline[1:4] if baseline and len(baseline) >= 4 else b""
    if b and tuple(d) == tuple(b):
        raise ValueError(
            "按下帧与空闲帧的前 3 字节相同，等长 IL 补丁无法区分按下/松开。"
            "此设备需要外部 HID 桥接方案（虚拟设备注入），不可直接打补丁。")
    c0, c1, c2 = d
    if c2 > 8:
        raise ValueError(
            f"C2=0x{c2:02X} 超出单字节 ldc.i4.N 可编码范围 0..8；"
            "该报文前 3 字节无法直接用等长替换判定。")
    return (c0, c1, c2)


def replay(report: bytes, spec: BridgeSpec):
    """按补丁后的 DataProcess 逻辑回放一帧 input report，返回 key 或 None。"""
    d = report[1:]                      # HidLibrary 剥掉 report id
    if len(d) < 3:
        return None
    c0, c1, c2 = spec.sig
    return spec.key if (d[0] == c0 and d[1] == c1 and d[2] == c2) else None


# ---------------------------------------------------------------- IL 工具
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


def replace_bytes(data, off, expected_opcode, new_bytes, note):
    """在 file offset=off 处替换（等长），并校验原操作码。"""
    if data[off] != expected_opcode:
        raise RuntimeError(
            f"{note}: 操作码不符 {data[off]:#x} != {expected_opcode:#x} @ {off:#x}")
    data[off + 1:off + 1 + len(new_bytes)] = new_bytes


def is_pristine_original(path):
    """判断某 DLL 是否为【未修改】的 EasiCamera 2.1.0.4352 原版。"""
    if not path or not os.path.isfile(path):
        return False
    try:
        pe = dnfile.dnPE(path)
        m = pe.net.mdtables.MethodDef[DIALOG_METHOD_RID - 1]
        off = pe.get_offset_from_rva(m.Rva)
        cs = struct.unpack_from("<I", pe.__data__, off + 4)[0]
        return cs == DIALOG_ORIG_CODESIZE and pe.__data__[off + 12] != RET
    except Exception:
        return False


def locate_original(explicit=None):
    """优先显式路径 -> 仓库 binaries 里的原版备份 -> 安装目录（仅当仍是原版）。"""
    for p in (explicit, DEFAULT_ORIG, INSTALLED_DLL):
        if is_pristine_original(p):
            return p
    return None


# ---------------------------------------------------------------- 生成补丁
def build(orig: str, out: str, spec: BridgeSpec):
    spec.validate()
    if not orig or not os.path.isfile(orig):
        raise RuntimeError(f"原版 DLL 不存在: {orig}")
    if not is_pristine_original(orig):
        raise RuntimeError(
            f"{orig} 不是未修改的原版 EasiCamera.Business.dll。\n"
            "补丁必须从原版生成；若安装目录已被打过补丁，请用官方安装包修复，"
            "或把原版 DLL 放到 binaries/EasiCamera.Business.dll.orig。")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(orig, "rb") as f, open(out, "wb") as g:
        g.write(f.read())
    pe = dnfile.dnPE(out)
    data = bytearray(pe.__data__)
    mdt = pe.net.mdtables
    log = []

    # P1: 隐藏「展台按键失效」弹窗 ------------------------------------------
    m = mdt.MethodDef[DIALOG_METHOD_RID - 1]
    off = pe.get_offset_from_rva(m.Rva)
    fs = struct.unpack_from("<H", data, off)[0]
    cs = struct.unpack_from("<I", data, off + 4)[0]
    if not (fs & 3 == 3 and ((fs >> 12) & 0xF) == 3 and cs == DIALOG_ORIG_CODESIZE):
        raise RuntimeError("P1: 弹窗方法头不符合预期（版本不匹配）")
    struct.pack_into("<H", data, off, fs & ~0x0008)      # 去掉 MoreSecs / EH 表
    struct.pack_into("<I", data, off + 4, 1)             # codesize = 1
    data[off + 12] = RET
    for i in range(off + 13, off + 12 + DIALOG_ORIG_CODESIZE):
        data[i] = 0
    log.append(f"P1 弹窗方法 rid={DIALOG_METHOD_RID} -> ret (codesize {cs} -> 1)")

    # P2a: 12 处按键设备注册 VID/PID ----------------------------------------
    ctor = find_method(pe, "CommonHidComponent", ".ctor")
    sites = []
    for rid, _ in enumerate(mdt.MethodDef, 1):
        try:
            _, moff, ins = method_body(pe, rid)
        except Exception:
            continue                                   # 抽象 / PInvoke 无 IL
        for j, x in enumerate(ins):
            if not str(x.opcode).startswith("newobj"):
                continue
            if getattr(x.operand, "rid", None) != ctor:
                continue
            a, b = ins[j - 2], ins[j - 1]
            if str(a.opcode) != "ldc.i4" or str(b.opcode) != "ldc.i4":
                raise RuntimeError(f"P2a: rid={rid} newobj 前两条不是 ldc.i4")
            if int(a.operand) != SEEWO_ORIG_VID:
                raise RuntimeError(
                    f"P2a: rid={rid} 原 VID={a.operand} != {SEEWO_ORIG_VID}，"
                    "输入的 DLL 版本与 2.1.0.4352 不符")
            replace_bytes(data, moff + a.offset, LDC_I4,
                          struct.pack("<i", spec.vid), f"rid{rid} VID")
            replace_bytes(data, moff + b.offset, LDC_I4,
                          struct.pack("<i", spec.pid), f"rid{rid} PID")
            sites.append((rid, int(b.operand)))
    if not sites:
        raise RuntimeError("P2a: 未找到 CommonHidComponent 构造调用")
    log.append(f"P2a {len(sites)} 处构造调用 VID/PID -> "
               f"0x{spec.vid:04X}/0x{spec.pid:04X}; "
               f"原 PID 列表={sorted(set(s[1] for s in sites))}")

    # P2b: DataProcess 报文判定 ----------------------------------------------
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

    x1 = chk(IL_C0, "ldc.i4", ORIG_C0)
    x2 = chk(IL_C1, "ldc.i4", ORIG_C1)
    chk(IL_C2, "ldc.i4.1")
    if bytes(data[doff + IL_KEYSEQ:doff + IL_KEYSEQ + 3]) != ORIG_KEYSEQ:
        raise RuntimeError("P2b: IL_004b 取 key 的指令序列不符")
    if str(byoff[IL_STLOC].opcode) != "stloc.1":
        raise RuntimeError("P2b: IL_004e 不是 stloc.1")

    c0, c1, c2 = (int(v) for v in spec.sig)
    replace_bytes(data, doff + x1.offset, LDC_I4, struct.pack("<i", c0), "data[0]")
    replace_bytes(data, doff + x2.offset, LDC_I4, struct.pack("<i", c1), "data[1]")
    data[doff + IL_C2] = LDC_I4_0 + c2                  # ldc.i4.<c2>
    data[doff + IL_KEYSEQ:doff + IL_KEYSEQ + 3] = bytes(
        [LDC_I4_0 + int(spec.key), NOP, NOP])           # 强制常量 key
    log.append(f"P2b DataProcess rid={dp}: BB CC 01/data[3] -> "
               f"{c0:02X} {c1:02X} {c2:02X}/常量 key={spec.key}")

    with open(out, "r+b") as f:
        f.seek(0)
        f.write(bytes(data))
    return log


# ---------------------------------------------------------------- 回读校验
def verify(path: str, spec: BridgeSpec):
    spec.validate()
    pe = dnfile.dnPE(path)
    data = pe.__data__
    mdt = pe.net.mdtables
    out = []

    m = mdt.MethodDef[DIALOG_METHOD_RID - 1]
    off = pe.get_offset_from_rva(m.Rva)
    cs = struct.unpack_from("<I", data, off + 4)[0]
    ok1 = cs == 1 and data[off + 12] == RET
    out.append(f"P1 弹窗方法 codesize={cs}, 首字节={data[off+12]:#x} "
               f"{'OK' if ok1 else 'FAIL'}")

    ctor = find_method(pe, "CommonHidComponent", ".ctor")
    vals = set()
    for rid, _ in enumerate(mdt.MethodDef, 1):
        try:
            _, _, ins = method_body(pe, rid)
        except Exception:
            continue
        for j, x in enumerate(ins):
            if str(x.opcode).startswith("newobj") and \
                    getattr(x.operand, "rid", None) == ctor:
                vals.add((int(ins[j - 2].operand), int(ins[j - 1].operand)))
    ok2 = vals == {(spec.vid, spec.pid)}
    out.append(f"P2a 构造参数集合: {sorted(vals)} {'OK' if ok2 else 'FAIL'}")

    dp = find_method(pe, "CommonHidComponent", "DataProcess")
    _, doff, ins = method_body(pe, dp)
    byoff = {x.offset: x for x in ins}
    c0, c1, c2 = (int(v) for v in spec.sig)
    got_c0, got_c1 = int(byoff[IL_C0].operand), int(byoff[IL_C1].operand)
    got_c2_byte = data[doff + IL_C2]
    keyseq = bytes(data[doff + IL_KEYSEQ:doff + IL_KEYSEQ + 3])
    ok3 = (got_c0 == c0 and got_c1 == c1 and got_c2_byte == LDC_I4_0 + c2
           and keyseq == bytes([LDC_I4_0 + int(spec.key), NOP, NOP]))
    out.append(f"P2b 判定常量: data[0]=={got_c0:#x}, data[1]=={got_c1:#x}, "
               f"data[2]=={got_c2_byte - LDC_I4_0}, key序列={keyseq.hex(' ')} "
               f"{'OK' if ok3 else 'FAIL'}")
    out.append(f"MethodDef 数量: {len(mdt.MethodDef)} (元数据解析成功)")
    return out, all([ok1, ok2, ok3])


# ---------------------------------------------------------------- 自检
def selftest():
    """用创维真实报文走完整流程：推断签名 -> 生成补丁 -> 回读校验 -> 回放。"""
    print("=== bridge_patch 自检（创维真实报文，临时目录内完成） ===")
    press = bytes([0x00, 0x11] + [0x00] * 21)
    release = bytes([0x00] * 23)
    other = bytes([0x00, 0x12] + [0x00] * 21)
    sig = signature_from_frames(press, release)
    print(f"  推断签名: {tuple(f'0x{x:02X}' for x in sig)}  (期望 0x11 0x00 0x00)")
    assert sig == (0x11, 0x00, 0x00)

    spec = BridgeSpec(vid=0x1986, pid=0x1119, sig=sig, key=5,
                      name="selftest", frame_hex=hexstr(press),
                      baseline_hex=hexstr(release))
    orig = locate_original()
    if not orig:
        print("  [SKIP] 未找到原版 DLL，跳过 DLL 生成部分")
        return 0 if replay(press, spec) == 5 else 1
    # dnfile 在 Windows 上可能以 mmap 保持文件句柄，故手动创建临时目录并容错清理
    td = tempfile.mkdtemp(prefix="easibridge-selftest-")
    passed = False
    try:
        out = os.path.join(td, "test.dll")
        for line in build(orig, out, spec):
            print("  " + line)
        lines, ok = verify(out, spec)
        for line in lines:
            print("  " + line)
        for name, frame in (("拍照按下", press), ("松开", release),
                            ("其它按键", other)):
            r = replay(frame, spec)
            print(f"  回放 {name:<6} {hexstr(frame[:4])} ... -> "
                  f"{'Key5 拍照' if r == 5 else '忽略'}")
        passed = (ok and replay(press, spec) == 5
                  and replay(release, spec) is None
                  and replay(other, spec) is None)
    finally:
        gc.collect()
        try:
            shutil.rmtree(td)
        except OSError:
            pass  # 句柄未释放时残留于系统临时目录，无副作用
    print("自检结果:", "PASS" if passed else "FAIL")
    return 0 if passed else 1


def hexstr(data):
    return " ".join(f"{b:02X}" for b in data)


def parse_int(text):
    return int(text, 0)


def parse_sig(text):
    parts = [p.strip() for p in text.replace(",", " ").split()]
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("--sig 需要 3 个字节，如 '11,00,00'")
    return tuple(int(p, 0) for p in parts)


def main():
    ap = argparse.ArgumentParser(description="EasiCamera 拍照键通用桥接补丁生成器")
    ap.add_argument("--preset", help="使用 config/presets.json 中的预设（如 skyworth）")
    ap.add_argument("--spec", help="使用 JSON 规格文件（auto_bridge 推断结果）")
    ap.add_argument("--vid", type=parse_int, help="目标展台 VID，如 0x1986")
    ap.add_argument("--pid", type=parse_int, help="目标展台 PID，如 0x1119")
    ap.add_argument("--sig", type=parse_sig,
                    help="按下帧剥 report id 后的前 3 字节，如 '11,00,00'")
    ap.add_argument("--key", type=int, default=5, help="目标按键枚举值（默认 5=拍照）")
    ap.add_argument("--orig", default=None, help="原版 DLL 路径")
    ap.add_argument("--out", default=DEFAULT_OUT, help="输出补丁 DLL 路径")
    ap.add_argument("--verify", nargs="?", const=DEFAULT_OUT, default=None,
                    metavar="PATH", help="校验补丁 DLL（不生成）")
    ap.add_argument("--selftest", action="store_true", help="无副作用全流程自检")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if args.spec:
        with open(args.spec, encoding="utf-8") as f:
            d = json.load(f)
        spec = BridgeSpec.from_dict(d.get("spec", d))
    elif args.preset:
        spec = load_preset(args.preset)
    elif args.vid is not None and args.pid is not None:
        spec = BridgeSpec(vid=args.vid, pid=args.pid,
                          sig=args.sig or (0x11, 0x00, 0x00), key=args.key)
    else:
        spec = load_preset("skyworth")
        print("未指定参数，使用默认预设 skyworth")
    spec.validate()

    if args.verify is not None:
        lines, ok = verify(args.verify, spec)
        print("\n".join(lines))
        print("校验:", "PASS" if ok else "FAIL")
        return 0 if ok else 1

    orig = locate_original(args.orig)
    if not orig:
        print("错误：找不到未修改的原版 EasiCamera.Business.dll。\n"
              f"  已尝试: {args.orig}, {DEFAULT_ORIG}, {INSTALLED_DLL}\n"
              "  请把原版 DLL 放到 binaries/ 目录，或用 --orig 指定。", file=sys.stderr)
        return 2

    print(f"原版: {orig}")
    print(f"规格: VID=0x{spec.vid:04X} PID=0x{spec.pid:04X} "
          f"sig={spec.sig} key={spec.key} ({spec.name})")
    print("\n=== 生成补丁 ===")
    for line in build(orig, args.out, spec):
        print("  " + line)
    print("\n=== 回读校验 ===")
    lines, ok = verify(args.out, spec)
    for line in lines:
        print("  " + line)
    if spec.frame_hex and spec.baseline_hex:
        p, b = parse_hex(spec.frame_hex), parse_hex(spec.baseline_hex)
        print("\n=== 真实报文回放 ===")
        for name, frame in (("拍照按下", p), ("松开/空闲", b)):
            r = replay(frame, spec)
            print(f"  {name:<10} {hexstr(frame[:4])} ... -> "
                  f"{'Key' + str(spec.key) if r is not None else '忽略'}")
    print(f"\n输出: {args.out}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
