# binaries/ —— 本地二进制成果（不上传 GitHub）

> **重要**：本目录下的 `*.dll` 是希沃/CVTE 专有程序集及其衍生二进制，
> 已由仓库根 `.gitignore` 排除，**不会进入 git 仓库**。
> 仓库只分发「生成补丁的脚本」与参数配置；使用者需自行持有合法软件副本，
> 在自己的机器上运行 `src/bridge_patch.py` / `src/auto_bridge.py` 生成补丁。

## 本地文件清单

| 文件 | 说明 | SHA256 |
|---|---|---|
| `EasiCamera.Business.dll.orig` | **未修改的原版**（补丁生成器的输入，务必保留） | `78312310…03385` |
| `EasiCamera.Business.dll.patched` | 阶段一成果：仅隐藏「按键失效」弹窗 | `f7e752c2…b2941` |
| `EasiCamera.Business.dll.photobridge` | 阶段二成果：创维展台拍照键完整协议转换补丁（已部署） | `bbcfbd37…5d8` |
| `EasiCamera.Business.dll.bridge` | `bridge_patch.py --preset skyworth` 重新生成的产物，与上一行**逐字节一致** | `bbcfbd37…5d8` |

完整哈希见 `evidence/sha256.txt`。

## 如何获得原版 DLL

补丁**必须从原版生成**。`bridge_patch.locate_original()` 按以下顺序查找：

1. `--orig` 显式指定的路径；
2. 本目录的 `EasiCamera.Business.dll.orig`；
3. 希沃安装目录 `Main\EasiCamera.Business.dll`（**仅当它仍是原版**）。

若安装目录里的 DLL 已被打过补丁，脚本会明确拒绝并提示先用官方安装包修复安装，
或从同版本软件的另一份干净安装中复制原版 DLL 到本目录。

判断依据：MethodDef rid=105 的方法体 codesize 应为 302 且首字节不是 `ret`；
12 处 `new CommonHidComponent(...)` 的原 VID 应为 8183（0x1FF7）。

## 生成 / 校验 / 还原

```bat
REM 用创维预设从原版重新生成（输出覆盖 EasiCamera.Business.dll.bridge）
python src\bridge_patch.py --preset skyworth

REM 校验当前安装目录里的 DLL
python src\bridge_patch.py --verify "C:\Program Files (x86)\Seewo\EasiCamera\EasiCamera_2.1.0.4352\Main\EasiCamera.Business.dll" --preset skyworth

REM 一键还原原版（会先关闭希沃、备份、再重启）
python src\auto_bridge.py --restore
```

`auto_bridge.py` 每次部署前会自动把安装目录里当时的 DLL 备份为
`binaries/installed_backup_<时间戳>.dll`，同样不会入库。
