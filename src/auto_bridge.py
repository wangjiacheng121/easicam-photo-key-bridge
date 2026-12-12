#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
auto_bridge.py —— 一键让任意第三方展台的「拍照键」在希沃视频展台上生效

与创维专用补丁不同，本脚本不写死任何厂商参数。运行后：

  1. 【捕获】默认 30 秒，监听本机所有 HID 接口直读 + Windows Raw Input 全部通道；
            期间只需按展台拍照键 3~5 次（不要按其它键）。
  2. 【推断】自动找出「是哪台设备」「哪一帧是拍照键按下」，
            得出 VID/PID、input report、空闲帧，并推导出可打补丁的报文签名。
  3. 【生成】从原版 EasiCamera.Business.dll 生成参数化补丁（等长 IL 替换），
            回读校验 + 用刚捕获的真实帧回放（按下→拍照、松开→忽略）。
  4. 【部署】备份当前 DLL → 写入补丁 → 重启希沃视频展台 → 保存本次配置。

适用前提（脚本会自动检查并明确报错）：
  - Windows；希沃视频展台 EasiCamera 2.1.0.4352
  - 有一份【未修改的原版】 EasiCamera.Business.dll（binaries/ 目录，或安装目录仍是原版）
  - 展台按键设备能被 Windows 识别为 HID 接口且可打开
  - 按下帧剥掉 report id 后的前 3 字节与空闲帧不同，且第 3 字节在 0..8
    （等长 IL 替换的硬约束；不满足时脚本会说明并拒绝生成，不会误触发拍照）

常用命令：
  python auto_bridge.py                      # 完整一键流程（捕获30s + 自动配置 + 重启）
  python auto_bridge.py --seconds 45        # 延长捕获窗口
  python auto_bridge.py --dry-run           # 只推断与生成，不改动系统
  python auto_bridge.py --preset skyworth   # 跳过捕获，用已知预设重新生成/部署
  python auto_bridge.py --spec config/last_bridge.json   # 用上次推断结果重新部署
  python auto_bridge.py --selftest          # 用 evidence 里的真实日志离线验证全链路
  python auto_bridge.py --list              # 只列出本机 HID 接口
  python auto_bridge.py --restore           # 一键还原原版 DLL

依赖：dnfile、dncil（见仓库根 requirements.txt）；捕获部分零第三方依赖（纯 ctypes）。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
EVIDENCE = os.path.join(REPO, "evidence")
CONFIG = os.path.join(REPO, "config")
BINARIES = os.path.join(REPO, "binaries")
LAST_CONFIG = os.path.join(CONFIG, "last_bridge.json")
DEFAULT_CAPTURE_LOG = os.path.join(EVIDENCE, "auto_capture_raw.log")

SEEWO_VID = 0x1FF7                 # 希沃自家 VID，候选设备降权用
PROCESSES = ("EasiCamera.exe", "EasiCameraGuardian.exe")


def hexstr(data):
    return " ".join(f"{b:02X}" for b in data)


def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def app_processes():
    """返回正在运行的希沃相关进程名列表。"""
    try:
        out = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"], text=True,
            errors="ignore", stderr=subprocess.DEVNULL)
    except Exception:
        return []
    low = out.lower()
    return [p for p in PROCESSES if p.lower() in low]


def stop_app(silent=False):
    running = app_processes()
    for exe in running:
        subprocess.run(["taskkill", "/IM", exe, "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if running and not silent:
        print(f"  已关闭希沃进程: {', '.join(running)}")
    return running


def start_app():
    import bridge_patch
    if not os.path.isfile(bridge_patch.EASICAM_EXE):
        print("  警告：找不到 EasiCamera.exe，跳过自动重启")
        return False
    subprocess.Popen([bridge_patch.EASICAM_EXE], cwd=bridge_patch.APP_MAIN,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"  已重启希沃视频展台: {bridge_patch.EASICAM_EXE}")
    return True


def sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 日志解析
RAW_SRC_RE = re.compile(r"HID#\d+\s+0x([0-9A-Fa-f]{4})/0x([0-9A-Fa-f]{4})")


def parse_raw_log(path):
    """把 all_signals_raw.log / auto_capture_raw.log 解析成 frames（供离线自检）。"""
    frames = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            try:
                t = float(parts[0].strip())
            except ValueError:
                continue
            src, kind, hx = parts[1].strip(), parts[2].strip(), parts[3].strip()
            frame = {"t": t, "src": src, "kind": kind, "hex": hx}
            m = RAW_SRC_RE.search(src)
            if m:
                frame["vid"] = int(m.group(1), 16)
                frame["pid"] = int(m.group(2), 16)
                frame["usage_page"] = 0xFF00 if "厂商自定义" in src else 0
            frames.append(frame)
    return frames


# ---------------------------------------------------------------- 自动推断
def infer(frames, top=8):
    """
    从全通道帧中自动识别第三方展台的拍照键。

    判定思路：
      - 只看 HID 直读通道（带 VID/PID，才能配置希沃的设备注册）；
        Raw Input 通道仅用于交叉佐证。
      - 每个通道以「出现次数最多的帧」为基线（通常是全零空闲/松开帧）。
      - 把连续相同的帧折叠成状态跳变序列；非基线跳变即「按下事件」。
      - 对每个按下帧尝试推导补丁签名（前 3 字节可区分、C2 可编码），
        并按噪声、次数、报告长度、Usage、双通道佐证等打分排序。
    """
    import bridge_patch

    by_src = defaultdict(list)
    for f in frames:
        by_src[f["src"]].append(f)

    raw_hex = Counter()
    for src, fs in by_src.items():
        if src.startswith("RAW/"):
            for f in fs:
                if f.get("kind", "").startswith("raw_"):
                    raw_hex[f["hex"]] += 1

    candidates = []
    for src, fs in by_src.items():
        if not src.startswith("HID#"):
            continue
        parsed = []
        first = None
        for f in fs:
            if f.get("kind") not in ("hid_report", None):
                continue
            b = bridge_patch.parse_hex(f["hex"])
            if b is None:
                continue
            parsed.append((f, b))
            if first is None:
                first = f
        if not parsed or first is None:
            continue
        vid, pid = first.get("vid"), first.get("pid")
        if vid is None or pid is None:
            continue                              # 无身份，无法配置设备注册

        counts = Counter(b for _, b in parsed)
        last_seen = {}
        for f, b in parsed:
            last_seen[b] = f["t"]
        # 基线（空闲/松开帧）判定：全零帧优先；否则取出现次数最多且最后一次
        # 出现最晚的帧。按键的按下/松开次数常常相等，仅用 most_common 会平局
        # 且按插入顺序误把「按下帧」当成基线。
        zeros = [b for b in counts if all(v == 0 for v in b)]
        if zeros:
            baseline = max(zeros, key=lambda b: counts[b])
        else:
            top_count = max(counts.values())
            tied = [b for b, c in counts.items() if c == top_count]
            baseline = max(tied, key=lambda b: (last_seen[b], counts[b]))
        # 折叠连续相同帧，得到状态跳变序列
        seq, prev = [], None
        for _, b in parsed:
            if b != prev:
                seq.append(b)
                prev = b
        press_seq = [b for b in seq if b != baseline]

        events = defaultdict(list)
        for f, b in parsed:
            if b != baseline:
                events[b].append(f["t"])

        noise = len(parsed) > 200
        usage_page = first.get("usage_page") or 0
        manufacturer = first.get("manufacturer") or ""
        product = first.get("product") or ""
        label = first.get("label") or ""

        for press, times in events.items():
            press_count = press_seq.count(press)
            if press_count < 1:
                continue
            hx = hexstr(press)
            changed = sum(x != y for x, y in zip(press, baseline))
            spread = (max(times) - min(times)) if len(times) > 1 else 0.0
            sig, sig_ok, sig_error = None, True, ""
            try:
                sig = bridge_patch.signature_from_frames(press, baseline)
            except ValueError as exc:
                sig_ok, sig_error = False, str(exc)

            score = 60.0
            score -= 120 if noise else 0
            score += 40 if sig_ok else -200
            score += 20 if 2 <= press_count <= 10 else -15
            score += 15 if vid != SEEWO_VID else -25
            score += 12 if len(press) >= 8 else 0
            score += 10 if usage_page >= 0xFF00 else 0
            score += max(0, 12 - changed * 3)
            score += 8 if raw_hex.get(hx, 0) > 0 else 0
            score += 5 if spread >= 0.8 else 0
            score -= min(press_count, 20) * 0.2

            candidates.append({
                "src": src, "vid": vid, "pid": pid,
                "vid_hex": f"0x{vid:04X}", "pid_hex": f"0x{pid:04X}",
                "manufacturer": manufacturer, "product": product,
                "label": label, "usage_page": usage_page,
                "press_hex": hx, "baseline_hex": hexstr(baseline),
                "report_length": len(press), "press_count": press_count,
                "time_spread": round(spread, 2),
                "changed_bytes": changed, "noise": noise,
                "raw_confirmed": raw_hex.get(hx, 0) > 0,
                "sig": list(sig) if sig else None, "sig_ok": sig_ok,
                "sig_error": sig_error, "score": round(score, 1),
                "times": [round(t, 2) for t in times[:20]],
            })

    candidates.sort(key=lambda c: (-c["score"], -c["press_count"],
                                   c["changed_bytes"]))
    return candidates[:top]


def spec_from_candidate(c, key=5, source="auto_capture"):
    import bridge_patch
    press = bridge_patch.parse_hex(c["press_hex"])
    baseline = bridge_patch.parse_hex(c["baseline_hex"])
    name = " ".join(x for x in (c["manufacturer"], c["product"]) if x).strip()
    if not name:
        name = f"展台 {c['vid_hex']}/{c['pid_hex']}" + \
               (f" ({c['label']})" if c["label"] else "")
    spec = bridge_patch.BridgeSpec(
        vid=c["vid"], pid=c["pid"], sig=tuple(c["sig"]), key=key, name=name,
        report_length=c["report_length"],
        frame_hex=c["press_hex"], baseline_hex=c["baseline_hex"],
        source=source,
        note=(f"auto_bridge 自动推断；按下事件 {c['press_count']} 次，"
              f"时间跨度 {c['time_spread']}s，置信度 {c['score']}"))
    spec.validate()
    return spec, press, baseline


def print_candidates(cands):
    print("\n--- 自动推断候选 TOP %d ---" % len(cands))
    for i, c in enumerate(cands, 1):
        mark = "OK" if c["sig_ok"] else "不可补丁"
        print(f"  {i:>2}. [{c['score']:>6}] {c['vid_hex']}/{c['pid_hex']} "
              f"{c['report_length']:>3}B x{c['press_count']:<3} "
              f"{c['press_hex'][:32]:<32} {mark} "
              f"{'' if c['sig_ok'] else c['sig_error'][:38]}")
    print()


# ---------------------------------------------------------------- 生成 / 部署
def generate(spec, press, baseline, out=None):
    import bridge_patch
    orig = bridge_patch.locate_original()
    if not orig:
        raise RuntimeError(
            "找不到未修改的原版 EasiCamera.Business.dll。\n"
            f"  请把原版放到 {os.path.join(BINARIES, 'EasiCamera.Business.dll.orig')}，"
            "或用官方安装包修复安装目录后重试。")
    out = out or os.path.join(BINARIES, "EasiCamera.Business.dll.bridge")
    print("\n=== 生成补丁 ===")
    print(f"  原版: {orig}")
    for line in bridge_patch.build(orig, out, spec):
        print("  " + line)
    print("\n=== 回读校验 ===")
    lines, ok = bridge_patch.verify(out, spec)
    for line in lines:
        print("  " + line)
    print("\n=== 真实报文回放 ===")
    for name, frame in (("拍照按下", press), ("松开/空闲", baseline)):
        r = bridge_patch.replay(frame, spec)
        print(f"  {name:<10} {hexstr(frame[:4])} ... -> "
              f"{'Key' + str(spec.key) if r is not None else '忽略'}")
    replay_ok = (bridge_patch.replay(press, spec) == spec.key
                 and bridge_patch.replay(baseline, spec) is None)
    return {
        "orig": orig, "out": out, "verify_ok": ok, "replay_ok": replay_ok,
        "verify_lines": lines,
        "orig_sha256": sha256(orig), "out_sha256": sha256(out),
    }


def deploy(out, restart=True):
    import bridge_patch
    if not os.path.isfile(bridge_patch.INSTALLED_DLL):
        raise RuntimeError(f"找不到希沃安装目录: {bridge_patch.APP_MAIN}")
    print("\n=== 部署 ===")
    stop_app()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = os.path.join(BINARIES, f"installed_backup_{ts}.dll")
    shutil.copy2(bridge_patch.INSTALLED_DLL, bak)
    print(f"  已备份当前 DLL: {os.path.basename(bak)}")
    if not is_admin():
        print("  ⚠ 当前不是管理员，写入 Program Files 可能失败；"
              "若失败请右键以管理员身份运行 scripts/运行-一键自动桥接.bat")
    try:
        shutil.copy2(out, bridge_patch.INSTALLED_DLL)
    except PermissionError as exc:
        raise RuntimeError(
            f"写入失败（权限不足或文件被占用）: {exc}\n"
            "  请关闭希沃视频展台并以管理员身份重新运行本脚本。")
    got = sha256(bridge_patch.INSTALLED_DLL)
    want = sha256(out)
    print(f"  已部署，SHA256={got}")
    print(f"  校验一致: {'OK' if got == want else 'FAIL'}")
    if restart:
        start_app()
    return {"backup": bak, "deployed_sha256": got,
            "match": got == want, "restarted": restart}


def restore(restart=True):
    import bridge_patch
    orig = os.path.join(BINARIES, "EasiCamera.Business.dll.orig")
    if not os.path.isfile(orig):
        raise RuntimeError(f"缺少原版备份: {orig}")
    print("=== 还原原版 ===")
    stop_app()
    shutil.copy2(orig, bridge_patch.INSTALLED_DLL)
    print(f"  已还原，SHA256={sha256(bridge_patch.INSTALLED_DLL)}")
    if restart:
        start_app()


def save_config(spec, candidates, capture_info, patch_info,
                deploy_info=None, out_path=LAST_CONFIG):
    data = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "spec": spec.to_dict(),
        "candidates": candidates,
        "capture": capture_info,
        "patch": {k: v for k, v in patch_info.items() if k != "verify_lines"},
        "verify_lines": patch_info["verify_lines"],
        "deploy": deploy_info,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"  配置已保存: {out_path}")


# ---------------------------------------------------------------- 自检
def selftest():
    """用 evidence/all_signals_raw.log（创维真实 36 帧）离线跑通推断→生成→回放。"""
    import bridge_patch
    print("=== auto_bridge 自检（离线真实捕获日志，不接触硬件与系统目录） ===")
    log = os.path.join(EVIDENCE, "all_signals_raw.log")
    frames = parse_raw_log(log)
    print(f"  载入 {len(frames)} 帧，来自 {len(set(f['src'] for f in frames))} 个通道")
    cands = infer(frames)
    print_candidates(cands[:5])
    if not cands:
        print("自检结果: FAIL（无候选）")
        return 1
    best = cands[0]
    ok_identity = (best["vid"] == 0x1986 and best["pid"] == 0x1119)
    ok_sig = tuple(best["sig"] or ()) == (0x11, 0x00, 0x00)
    ok_count = best["press_count"] == 9
    print(f"  设备身份 0x1986/0x1119: {'OK' if ok_identity else 'FAIL'}")
    print(f"  报文签名 11 00 00   : {'OK' if ok_sig else 'FAIL'}")
    print(f"  按下事件 9 次        : {'OK' if ok_count else 'FAIL'}")
    spec, press, baseline = spec_from_candidate(
        best, source="selftest(evidence/all_signals_raw.log)")
    print(f"  生成规格: VID={spec.vid_hex if hasattr(spec, 'vid_hex') else hex(spec.vid)} "
          f"PID={hex(spec.pid)} sig={spec.sig} key={spec.key}")

    gen_ok = True
    if bridge_patch.locate_original():
        td = tempfile.mkdtemp(prefix="easibridge-auto-selftest-")
        try:
            info = generate(spec, press, baseline,
                            out=os.path.join(td, "selftest.dll"))
            gen_ok = info["verify_ok"] and info["replay_ok"]
        finally:
            import gc
            gc.collect()
            try:
                shutil.rmtree(td)
            except OSError:
                pass
    else:
        print("  [SKIP] 无原版 DLL，跳过补丁生成")
    passed = ok_identity and ok_sig and ok_count and gen_ok
    print("自检结果:", "PASS" if passed else "FAIL")
    return 0 if passed else 1


# ---------------------------------------------------------------- 主流程
def parse_int(text):
    return int(text, 0)


def main():
    ap = argparse.ArgumentParser(
        description="一键自动捕获并配置第三方展台拍照键桥接（默认 30 秒）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=int, default=30,
                    help="全通道捕获时长，默认 30 秒")
    ap.add_argument("--preset", help="跳过捕获，使用 config/presets.json 中的预设")
    ap.add_argument("--spec", help="跳过捕获，使用 JSON 配置（如 config/last_bridge.json）")
    ap.add_argument("--key", type=int, default=5,
                    help="希沃目标按键枚举值，默认 5 = Key5 = 拍照")
    ap.add_argument("--dry-run", action="store_true",
                    help="只推断与生成补丁，不写入希沃安装目录")
    ap.add_argument("--no-restart", action="store_true",
                    help="部署后不自动重启希沃软件")
    ap.add_argument("--kill-app", action="store_true",
                    help="捕获前关闭希沃软件（默认保留；抓不到信号时加此项重试）")
    ap.add_argument("--top", type=int, default=8, help="显示的候选数量")
    ap.add_argument("--list", action="store_true", help="只列出本机 HID 接口")
    ap.add_argument("--selftest", action="store_true", help="离线自检全链路")
    ap.add_argument("--restore", action="store_true", help="还原原版 DLL")
    args = ap.parse_args()

    if os.name != "nt":
        print("错误：本脚本仅支持 Windows", file=sys.stderr)
        return 1
    # Windows API 模块只在 Windows 上导入
    import bridge_patch
    import capture_all_signals as cap

    if args.list:
        cap.print_devices(cap.enumerate_hid_devices())
        return 0
    if args.selftest:
        return selftest()
    if args.restore:
        restore(restart=not args.no_restart)
        return 0

    capture_info = {"mode": "none", "seconds": args.seconds}
    candidates = []

    # ---- 1. 取得规格：捕获推断 / 预设 / 已有配置 ----
    if args.spec:
        with open(args.spec, encoding="utf-8") as f:
            data = json.load(f)
        d = data.get("spec", data)
        spec = bridge_patch.BridgeSpec.from_dict(d)
        press = bridge_patch.parse_hex(d.get("frame_hex", ""))
        baseline = bridge_patch.parse_hex(d.get("baseline_hex", ""))
        if press is None or baseline is None:
            raise RuntimeError("--spec 缺少 frame_hex / baseline_hex")
        candidates = data.get("candidates", [])
        capture_info = data.get("capture", capture_info)
        print(f"使用已有配置: {args.spec}")
    elif args.preset:
        spec = bridge_patch.load_preset(args.preset)
        press = bridge_patch.parse_hex(spec.frame_hex)
        baseline = bridge_patch.parse_hex(spec.baseline_hex)
        capture_info = {"mode": "preset", "name": args.preset}
        print(f"使用预设: {args.preset} — {spec.name}")
    else:
        if args.kill_app:
            stop_app()
        print("=" * 78)
        print(f"  【自动捕获 {args.seconds} 秒】监听全部 HID 接口 + Raw Input")
        print("  请现在【只按展台的拍照键 3~5 次】，每次间隔约 1 秒")
        print("  不要敲键盘、不要输入密码；其它输入会自动降权为噪声")
        print("  时间到自动停止并完成桥接配置，无需其它操作")
        print("=" * 78, flush=True)
        data = cap.capture_all(args.seconds, collect_only=True,
                               log_path=DEFAULT_CAPTURE_LOG)
        frames = data["frames"]
        capture_info = {
            "mode": "auto_capture", "seconds": args.seconds,
            "duration": data["duration"], "captured_at": data["captured_at"],
            "signals_total": len(frames),
            "channels": len(set(f["src"] for f in frames)),
            "hid_interfaces_total": len(data["devices"]),
            "hid_interfaces_opened": data["handles"],
            "raw_input_tlcs": [f"0x{p:04X}/0x{u:02X}" for p, u in data["combos"]],
            "raw_log": data["log_path"],
        }
        print(f"\n=== 捕获完成 === {len(frames)} 帧 / "
              f"{capture_info['channels']} 个活跃通道 / "
              f"{data['handles']} 个 HID 接口")
        if not frames:
            print("\n未捕获到任何输入信号。排查建议：", file=sys.stderr)
            print("  1) 确认展台已连接、拍照键确实产生输入；", file=sys.stderr)
            print("  2) 加 --kill-app 关闭希沃后重试（避免 HID 接口被独占）；", file=sys.stderr)
            print("  3) 以管理员身份运行；", file=sys.stderr)
            print("  4) 加 --seconds 60 延长窗口。", file=sys.stderr)
            return 3
        candidates = infer(frames, top=args.top)
        print_candidates(candidates)
        if not candidates or not candidates[0]["sig_ok"]:
            print("无法自动推断出可用的拍照帧。原因：", file=sys.stderr)
            if candidates:
                print(f"  {candidates[0]['sig_error']}", file=sys.stderr)
            print("  这类设备不适合等长 IL 补丁方案，需改用外部 HID 桥接（虚拟设备注入）。",
                  file=sys.stderr)
            print(f"  原始信号已保存: {DEFAULT_CAPTURE_LOG}", file=sys.stderr)
            return 4
        best = candidates[0]
        print(f"  ✔ 选定: {best['vid_hex']}/{best['pid_hex']}  "
              f"{best['report_length']}B 报告  按下帧 {best['press_hex'][:26]} ...")
        spec, press, baseline = spec_from_candidate(
            best, key=args.key,
            source=f"auto_bridge capture {args.seconds}s")

    print(f"\n  规格: VID=0x{spec.vid:04X} PID=0x{spec.pid:04X} "
          f"sig={tuple(f'0x{x:02X}' for x in spec.sig)} key={spec.key}")

    # ---- 2. 生成 + 校验 ----
    patch_info = generate(spec, press, baseline)
    if not (patch_info["verify_ok"] and patch_info["replay_ok"]):
        print("补丁校验未通过，已中止（未做任何部署）。", file=sys.stderr)
        return 5

    # ---- 3. 部署 ----
    deploy_info = None
    if args.dry_run:
        print("\n[dry-run] 已生成补丁，未改动希沃安装目录。")
        print(f"  手动部署: copy /Y \"{patch_info['out']}\" "
              f"\"{bridge_patch.INSTALLED_DLL}\"")
    else:
        deploy_info = deploy(patch_info["out"], restart=not args.no_restart)

    save_config(spec, candidates, capture_info, patch_info, deploy_info)

    print("\n" + "=" * 78)
    print("  桥接配置完成 ✅")
    print(f"  设备   : 0x{spec.vid:04X}/0x{spec.pid:04X}  {spec.name}")
    print(f"  按下帧 : {spec.frame_hex[:40]} ...")
    print(f"  签名   : {spec.sig}  ->  Key{spec.key}（拍照）")
    print(f"  补丁   : {patch_info['out']}")
    if deploy_info:
        print(f"  已部署 : {bridge_patch.INSTALLED_DLL}")
    print("\n  最后一步：打开希沃视频展台，按一次展台拍照键确认能生成照片。")
    print("  还原   : python auto_bridge.py --restore")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[已取消]")
        sys.exit(130)
    except Exception as exc:
        print(f"\n错误: {exc}", file=sys.stderr)
        sys.exit(2)
