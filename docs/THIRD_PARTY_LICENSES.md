# 第三方组件、开源许可与外部资源获取说明

本工具仅以只读方式读取本地共享内存与玩家本机正版游戏文件，不修改、不反编译、不重新分发任何《欧洲卡车模拟 2》游戏原文件、地图数据或第三方闭源插件。

---

## 1. Python 运行时与可选/构建依赖

| 组件 | 版本 / 来源 | 许可证 | 用途与分发说明 |
|---|---|---|---|
| **Python Runtime & Standard Library** | Python 3.10+（打包测试使用 3.11.8） | PSF License 2.0 | 核心程序 100% 基于标准库运行；绿色便携版内嵌运行时 |
| **Tcl / Tk** | Python 内置 | Tcl/Tk License (BSD-like) | 桌面设置界面与极简驾驶悬浮窗 |
| **`miniaudio`** | `>= 1.70`（测试版 `1.73`，Irmen de Jong / 底层 C 库 David Reid） | MIT License（底层 C 库 Public Domain / MIT-0） | 可选依赖，用于本机离线解码 MP3 自定义语音 |
| **`cffi`** | `2.1.1`（`miniaudio` 依赖） | MIT License | `miniaudio` 原生扩展调用桥接 |
| **`pycparser`** | `3.12`（`cffi` 依赖） | BSD 3-Clause License | `cffi` 依赖解析组件 |
| **`PyInstaller`** | `6.22.3`（仅构建期使用） | GPLv2-or-later **含特殊运行时例外条款**（允许打包并分发任意协议的可执行文件） | 绿色便携版 `onedir` 打包工具 |

---

## 2. 游戏只读数据接口插件（外部获取说明）

本源代码仓库**不包含**预编译 `.dll` 二进制文件。请从上游开源仓库获取并放置到 `vendor/ets2la_sdk_1.62/`：

| 文件名 | 上游来源（MIT 许可） | 参考 SHA-256（1.62 Windows x64） | 用途 |
|---|---|---|---|
| `ets2la_plugin.dll` | [`ETS2LA/ETS2LA`](https://github.com/ETS2LA/ETS2LA) · `Assets/SDKs/1.62/Windows/`（commit `572e945b`） | `DB6A902BEAACEAEBEDD8CD4962405C8AFC40130866E8BF8D931332748E1CDDC5` | 只读导出 ETS2 1.62 信号灯、导航路线与视角至共享内存 |
| `scs-telemetry.dll` | [`ETS2LA/ETS2LA`](https://github.com/ETS2LA/ETS2LA) · `Assets/SDKs/1.62/Windows/`（commit `572e945b`，基于 RenCloud / truckermudgeon `scs-sdk-plugin`） | `F361894A5434746933DAB47ED8BC17A6F22F65802CE92256FC7CD7D4FC7FAC3A` | 只读导出车辆遥测至 `Local\SCSTelemetry` |

- 未来欧卡 2 升级大版本（如 `1.63`）时，可从上游获取对应版本的 DLL，直接通过程序界面「插件与向导 -> 导入新版插件」或放入 `vendor/ets2la_sdk_<版本号>/` 完成独立更新。

---

## 3. 二进制格式规范参考（纯 Python 独立实现，未引入原库代码或二进制）

| 参考项目 | 许可证 | 参考范围 |
|---|---|---|
| `sk-zk/TruckLib` / `TruckLib.HashFs` / `TruckLib.Models` | MIT License | SCS HashFS v1/v2 归档头结构、`.base` v907 扇区与 `.ppd` v25 预制体格式规范 |
| `truckermudgeon/maps` | MIT License | ETS2 v907 地图扇区项结构与 Prefab 坐标变换参考 |
| Google `CityHash` (`CityHash64`) | MIT License | SCS HashFS 路径哈希算法参考 |

---

## 4. 语音素材与地图数据授权边界（暂不随源码库上传）

- **语音音频文件（`assets/audio/*.wav`、`data/voice_packs/`）**：
  - 由于 Windows 系统内置语音（`Microsoft Huihui Desktop`）及个人自定义替换录音的公开再分发授权不明确，本仓库**不上传任何音频二进制文件**，仅保留空白模板 `voice_pack_template/` 与生成脚本 `tools/generate_voice.py`。
  - **本机获取方式**：
    1. 运行 `python tools\generate_voice.py` 调用本机 Windows 离线语音生成基础提示音；
    2. 或参考 `voice_pack_template/台词参考_README.txt` 录制/准备自有授权的 WAV/MP3，在界面「语音与地图」中一键导入。
  - **公开发布二进制压缩包前置条件**：在对外公开分发含音频的绿色版 ZIP 前，应将内置语音替换为 CC0 / 自录明确授权人声，或改为首次启动时在玩家本机离线现场生成。
- **地图索引与行驶数据（`data/*.sqlite`、`data/verified_timings.json`、`data/dlc_scan_cache.json`、`logs/`）**：
  - 严禁上传或分发任何由游戏档案提取的地图索引或个人行程记录；全部由软件在玩家本机现场只读生成与保存。
