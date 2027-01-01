# 第三方组件、开源许可与外部资源获取说明

本工具仅以只读方式读取本地共享内存与玩家本机正版游戏文件，不修改、不反编译、不重新分发任何《欧洲卡车模拟 2》游戏原文件、地图数据或第三方闭源插件。

---

## 1. Python 运行时与可选/构建依赖

| 组件 | 版本 / 来源 | 许可证 | 用途与分发说明 |
|---|---|---|---|
| **Python Runtime & Standard Library** | Python 3.10+（打包测试使用 3.11.8） | PSF License 2.0 | 绿色便携版内嵌运行时 |
| **cryptography** | >=43，测试版 50.0.2 | Apache 2.0 或 BSD，随包 docs/cryptography 提供许可 | 更新器 Ed25519 签名验证 |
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

## 4. 语音素材授权与地图数据合规说明

### 4.1 绿色便携版内置默认语音（AI 合成内容标识）

| 项目 | 说明 |
|---|---|
| **音色来源** | 开源项目 **[HachiMic（哈基麦）](https://github.com/Hajimi0721owo/HachiMic)** 官方预设音色（AI 合成语音，初始音色基于 Qwen3-TTS VoiceDesign） |
| **官方许可** | [哈基米录音与配文使用许可（presets/LICENSE.md）](https://github.com/Hajimi0721owo/HachiMic/blob/main/presets/LICENSE.md) |
| **授权范围** | 全球、非独占、免许可费；官方明确允许将合成语音用于视频、游戏等作品并发布/发行，也允许免费分享 |
| **使用限制与声明** | 本语音为 **AI 合成内容**，不代表获得 HachiMic 官方背书，不得冒充他人；未经原授权方书面同意，不得出售/出租该音色素材或基于其提供付费配音/代配服务。欢迎支持 HachiMic 原项目及原作者。 |
| **随包范围** | 绿色便携版（`RHODES_NAV_v1.1.0-beta-gwv2-rc2_win64.zip`）内置的全部 **36 条**默认语音（含 21 条红绿灯/绿波语音，其中 Green Wave V2 三条动作短句 `greenwave_accelerate.wav`「稍加速，可不停车过灯。」、`greenwave_decelerate.wav`「稍减速，可不停车过灯。」、`greenwave_hold.wav`「保持车速，可不停车过灯。」与 15 条高速出口/分流/主路直行/连续出口语音，位于 `data/voice_packs/builtin_default/`，合成参数与来源详见 `data/voice_packs/builtin_default/AUDIO_PROVENANCE.json`）及兜底语音（`assets/audio/green_soon_zh.wav`）**均统一使用 HachiMic 官方预设音色（`kimi`）合成版本**；源码仓库仍保持纯文本轻量化，不直接提交 `.wav` 二进制。 |

### 4.2 Windows 系统自带 TTS 语音核查结论（已从发行包移除）

- 早期开发脚本 `tools/generate_voice.py` 调用的 Windows 系统自带离线语音（`Microsoft Huihui Desktop`）归属操作系统内置组件，微软未提供面向第三方软件打包再分发的明确授权。
- 为确保发行包授权清晰无风险，**绿色便携版打包流程已将兜底文件 `assets/audio/green_soon_zh.wav` 替换为 HachiMic 官方预设音色合成的 `ready.wav`，安装包内不包含任何 Windows 系统 TTS 音频文件**；`tools/generate_voice.py` 仅保留作为源码开发者在本机离线自测的可选工具。

### 4.3 地图索引与行驶数据

- 严禁上传或分发任何由游戏档案提取的地图索引或个人行程记录（`data/*.sqlite`、`data/verified_timings.json`、`data/dlc_scan_cache.json`、`logs/`）；全部由软件在玩家本机现场只读生成与保存。
