# easicam-photo-key-bridge

**让任意第三方视频展台的「拍照键」在希沃视频展台软件上生效。**

希沃视频展台（EasiCamera 2.1.0.4352）只认自家展台的按键 HID 协议。接上创维等第三方展台后，
软件会反复提示「检测到展台按键失效，是否重启软件？」，拍照键完全不工作。
本项目把协议转换**直接做进希沃软件内部**：改写 `EasiCamera.Business.dll` 的等长 IL 字节，
让它去注册第三方展台的 HID 设备，并把该展台的拍照报文翻译成自身的 `Key5`（拍照）命令。
不依赖常驻进程、不依赖窗口前台、不装驱动。

在此基础上，仓库提供 **`auto_bridge.py`：运行后自动捕获 30 秒内所有端口的输入信号，
自动推断设备身份与拍照报文，自动生成并部署补丁** —— 换任何展台都不需要手工逆向。

> 本仓库只修复**拍照键**，不解析、不映射其它按键。

---

## ⚠️ 使用前必读

| 项目 | 说明 |
|---|---|
| 适用版本 | **仅限 EasiCamera 2.1.0.4352**。其它版本的 IL 偏移不同，脚本会校验并拒绝执行 |
| 系统 | Windows（依赖 SetupAPI / hid.dll / Raw Input；补丁部署需要管理员权限） |
| 合法副本 | 你必须自行持有合法的希沃软件与展台硬件。仓库**不含任何第三方 DLL、源码或反编译产物**（见 `.gitignore`） |
| 风险 | 修改第三方软件可能违反其许可协议或使保修失效；请先备份。部署脚本会自动备份当前 DLL |
| 官方升级 | 希沃升级覆盖 DLL 后补丁失效，重跑一次 `auto_bridge.py --preset skyworth`（或重新自动捕获）即可 |
| 端到端确认 | 部署后需**人工按一次物理拍照键**确认生成照片，脚本无法替你按 |

---

## 效果

| | 原始状态 | 补丁后 |
|---|---|---|
| 设备识别 | 只找 `VID 0x1FF7`，日志刷屏 `Can not find the hid device` | 注册第三方展台 HID（如 `0x1986/0x1119`），日志 `Register HID Device succeed` |
| 弹窗 | 「检测到展台按键失效，是否重启软件？」+ 自动重启 | 不再弹出 |
| 拍照键 | 无反应 | 按下 → `Key5` → `ECCommands.CaptureImage` 拍照 |
| 其它按键 | — | 一律忽略（严格只放行拍照键） |
| 摄像头 / UI | 正常 | 不受影响 |

---

## 快速开始

### 1. 准备

```bash
git clone https://github.com/wangjiacheng121/easicam-photo-key-bridge.git
cd easicam-photo-key-bridge
python -m pip install -r requirements.txt     # dnfile、dncil；捕获脚本本身零依赖
```

把**未修改的原版** `EasiCamera.Business.dll` 放到 `binaries/EasiCamera.Business.dll.orig`。
（若安装目录仍是原版，脚本会自动取用；若已打过补丁，请先用官方安装包修复安装。）
校验方式：

```bash
python src/bridge_patch.py --selftest
```

### 2. 一键自动适配（推荐，适用于任意展台）

双击 **`scripts/运行-一键自动桥接.bat`**（会请求管理员权限），然后：

> 提示出现后的 **30 秒内，只按展台的拍照键 3~5 次**，每次间隔约 1 秒。
> 不要敲键盘、不要输入密码。时间到脚本自动完成推断、生成补丁、备份、部署、重启希沃。

等价命令行：

```bash
python src/auto_bridge.py                    # 捕获30s + 自动推断 + 生成 + 部署 + 重启
python src/auto_bridge.py --seconds 45      # 延长捕获窗口
python src/auto_bridge.py --dry-run         # 只推断与生成，不改动系统
python src/auto_bridge.py --preset skyworth # 跳过捕获，用已知创维参数重新生成/部署
python src/auto_bridge.py --spec config/last_bridge.json  # 复用上次推断结果
python src/auto_bridge.py --selftest        # 离线跑通全链路，不碰硬件与系统
python src/auto_bridge.py --list            # 只列出本机 HID 接口
python src/auto_bridge.py --restore         # 一键还原原版 DLL
```

部署完成后，打开希沃视频展台**按一次展台拍照键**，成功时日志出现 `DataProcess Key 5` 并生成照片。

### 3. 只想研究 / 手工分析

```bash
python src/capture_all_signals.py --list          # 列出全部 HID 接口
python src/capture_all_signals.py --seconds 120   # 全通道捕获并出报告
python src/capture_photo_key.py --capture         # 单设备精确捕获（交互选序号）
python src/bridge_patch.py --preset skyworth      # 手工生成创维补丁
```

`scripts/` 下另有对应的双击启动器。

---

## 目录结构

```
easicam-photo-key-bridge/
├── README.md                   ← 本文
├── LICENSE                     MIT + 第三方合规附加声明
├── requirements.txt            dnfile / dncil（仅补丁生成需要）
├── .gitignore / .gitattributes 排除专有 DLL、反编译产物与运行产物
├── src/
│   ├── auto_bridge.py          ★ 一键：捕获 → 推断 → 生成 → 部署 → 重启
│   ├── bridge_patch.py         ★ 参数化补丁生成器（等长 IL 替换 + 校验 + 回放）
│   ├── capture_all_signals.py    全通道捕获（所有 HID 接口 + Raw Input）
│   ├── capture_photo_key.py      单设备精确捕获（早期工具，保留）
│   └── legacy/
│       └── apply_photo_bridge_patch.py   创维专用初版补丁生成器（历史对照）
├── scripts/                    双击运行的 .bat（含管理员自提权、依赖自动安装）
├── config/
│   ├── presets.json            已知展台预设（skyworth）与字段说明
│   └── last_bridge.json        运行时生成：最近一次自动推断结果（git 忽略）
├── docs/                       4 篇技术文档：问题分析、捕获、实现、通用桥接原理
├── evidence/                   真实捕获报文、结构化报告、SHA256 清单
└── binaries/                   本地 DLL 成果（git 忽略，见 binaries/README.md）
```

---

## 工作原理

```mermaid
flowchart LR
    A[第三方展台<br/>按下拍照键] --> B[HID input report<br/>如 00 11 00 00 ...]
    B --> C[HidLibrary<br/>剥掉 report id]
    C --> D[DataProcess<br/>判定 data 0..2]
    D -->|匹配| E[强制 key = 5]
    E --> F[switch case 5<br/>get_CaptureImage]
    F --> G[ECCommands.CaptureImage<br/>拍照]
    D -->|不匹配| H[丢弃<br/>松开帧 / 其它按键]
```

**希沃原版逻辑**（反编译 `CommonHidComponent.DataProcess` 得到）：

```csharp
if (data[0] == 0xBB && data[1] == 0xCC && data[2] == 1) {
    byte key = data[3];
    switch (key) { ... case 5: CaptureImage(); break; }   // Key5 = hw_captureImage
}
```

两道门槛：① 按键设备注册写死 `VID 0x1FF7` + PID 白名单；② 报文必须是 `BB CC 01 05`。
第三方展台两者都不满足。

**补丁做法**（全部是等长 IL 字节替换，不增删指令、不移动任何分支目标）：

| 编号 | 位置 | 修改 |
|---|---|---|
| P1 | MethodDef rid=105（弹窗方法） | 方法体 → 单条 `ret`，清掉方法头 MoreSecs 标志 |
| P2a | `CameraService` 中 12 处 `newobj CommonHidComponent` | `VID/PID` 常量 → 第三方展台的 VID/PID |
| P2b | `CommonHidComponent.DataProcess` | 判定 `BB CC 01 / key=data[3]` → `C0 C1 C2 / 常量 key=5` |

关键点：`HidLibrary.HidReport.Data` **会剥掉 report 的第 0 字节（report id）**。
创维帧 `00 11 00 00 …` 进入希沃代码时是 `11 00 00 …`，所以 `C0=0x11, C1=0x00, C2=0x00`；
松开帧全零（`data[0]=0x00 ≠ 0x11`）被丢弃，其它键码同样被丢弃 → **严格只放行拍照键**。

详细逆向过程、IL 偏移与验证记录见 `docs/03-协议转换实现.md`。

---

## 自动推断算法（通用能力）

`auto_bridge.py` 不写死任何厂商参数，流程如下：

1. **全通道捕获**：对本机每一个可打开的 HID 接口起同步 `ReadFile` 线程，
   同时注册 Windows Raw Input（键盘 / 鼠标 / 消费类控制 / 所有枚举到的 Usage TLC），
   避免「按键被系统当键盘独占、设备打不开」导致漏抓。
2. **基线判定**：每个通道以全零帧（或出现最多、最后出现最晚的帧）作为空闲/松开基线。
   按下与松开次数常常相等，只看 `most_common` 会误把按下帧当基线。
3. **状态跳变折叠**：把连续相同的帧折叠为跳变序列，非基线跳变即「按下事件」，
   统计次数、时间跨度、与基线的变化字节数。
4. **可补丁性检查**：调用 `signature_from_frames()` 推导 `(C0,C1,C2)`，
   要求按下帧前 3 字节与基线不同（否则松开也会误触发），且 `C2 ∈ 0..8`
   （`IL_003f` 是 1 字节 `ldc.i4.1`，等长替换只能换成 `ldc.i4.0..8`）。
5. **打分排序**：噪声通道降权、VID 非希沃加分、报告长度 ≥8 加分、厂商自定义 Usage 加分、
   Raw Input 双通道佐证加分、按下次数 2~10 加分、变化字节少加分。
6. **生成 + 校验 + 回放**：从原版 DLL 生成补丁，回读元数据校验，
   再用刚捕获的真实按下/松开帧回放，确认「按下→拍照、松开→忽略」。
7. **部署**：关闭希沃 → 备份当前 DLL → 写入补丁 → 重启希沃 →
   保存 `config/last_bridge.json`（含规格、候选、哈希、验证结果）。

约束与不适用情况、如何扩展见 `docs/04-通用桥接原理.md`。

---

## 已验证

| 验证项 | 结果 |
|---|---|
| 参数化生成器复现历史成果 | `--preset skyworth` 生成的 DLL 与实机部署版 **SHA256 完全一致**（`bbcfbd37…5d8`） |
| 离线全链路自检 | `--selftest` 从 `evidence/all_signals_raw.log` 的 36 帧自动推断出 `0x1986/0x1119`、`sig=(0x11,0,0)`、9 次按下，并生成校验通过 |
| 实机部署 | 日志 `Register HID Device succeed ... hid#vid_1986&pid_1119`、`Start up finished.`、`Camera FirstVideoFrameCame!`，fatal 0 行、无弹窗 |
| 捕获链路 | 本机 32 个 HID 接口 + 13 个 Raw Input TLC 同时监听，短测干净退出（`CancelIoEx`） |
| 报文回放 | 拍照按下 → `Key5`；松开 → 忽略；其它键码 → 忽略 |

> 唯一未由脚本自动验证的：**物理按下拍照键端到端生成照片**（需要人在设备前按键）。
> 部署后请按一次确认。

---

## 常见问题

**Q：捕获到 0 帧？**
确认展台已连接且按键确实产生输入；加 `--kill-app` 关闭希沃后重试（排除 HID 接口被独占）；
以管理员身份运行；加 `--seconds 60` 延长窗口。也可先用 `scripts/运行-列出设备.bat` 看设备是否存在。

**Q：提示「找不到未修改的原版」？**
补丁必须从原版生成。把干净安装里的 `EasiCamera.Business.dll` 复制到
`binaries/EasiCamera.Business.dll.orig`，或用官方安装包修复安装目录。

**Q：提示「按下帧与空闲帧的前 3 字节相同」？**
该展台的键码位于报告更靠后的位置，等长 IL 替换无法判定，脚本会拒绝生成（避免误触发）。
这类设备需要外部 HID 桥接（虚拟设备注入 / Raw Input 转发），不在本仓库范围内。

**Q：希沃升级后失效？**
重新运行 `python src/auto_bridge.py --preset skyworth`，或换展台时重新自动捕获。

**Q：想贡献新展台参数？**
把 `config/last_bridge.json` 里 `spec` 的内容整理成 `config/presets.json` 中的新预设并提交 PR，
不要附带任何 DLL 或反编译源码。

---

## 许可

MIT，见 `LICENSE`。附加声明：本仓库不含第三方专有代码/二进制，仅供个人设备互操作性修复
与技术学习使用；相关商标归各自所有者所有。
