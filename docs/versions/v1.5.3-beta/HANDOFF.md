# v1.5.3-beta 本地构建与验收

2027-01-02 · [主交接书](../../MASTER_HANDOFF.md) · [版本说明](../../releases/v1.5.3-beta.md) · [收费站动作测试](../../../tests/test_toll_actions.py) · [显示恢复测试](../../../tests/test_toll_display.py)

**Windows x64 便携包已构建并签名，打包版待实驾。** 发行标签 `v1.5.3-beta` 基于 `2dfac25`，包含两项收费站修复。[GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.3-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.3-beta)

## 本地交付

按[签名规范](../../releases/UPDATER_SIGNING.md)构建一次。下表四份文件位于 `dist/candidate-20270102-v153-signed-6df1781a/`。同目录的 `.files.json` 是本地审计副本。双平台使用这套已验签的原件。

| 附件 | 字节 | SHA-256 |
|---|---:|---|
| `RHODES_NAV_v1.5.3-beta_win64.zip` | 30,393,094 | `6df1781ad790bd985b0d438dd352d0436f537af80c3b7e6acd1bf4d4d6154272` |
| `.zip.sha256` | 100 | `495fd653994f050c766d23f959b27216d49f872e53e1c267825cebf8dc548796` |
| `.zip.manifest.json` | 265 | `911e7554d24a6eb9a6f30284fd3194c16b6c867dce824ddccb2b8509a8d219e9` |
| `.zip.sig` | 64 | `dbe885453952872bd1b939b449ca3d01b1e9ade1db933ac42f1b941a3b90c243` |

Ed25519 签名覆盖更新清单，密钥 ID 为 `rhodes-nav-prod-2027-01`。签名工具、新版 EXE 的 `--verify-release` 及旧版更新器公钥验签通过。项目发行流程未对 EXE 做 Windows Authenticode 签名。

## 回归与成品检查

本地证据在 `build/v153-20270102-0309/`。独立回归与构建副本使用当前工作树的受管源码、两份新增收费站测试和从已核验 v1.5.2-beta ZIP 提取的内置语音与两份 SDK DLL。

| 项目 | 验证结果 |
|---|---|
| 回归 | 主套件 281 项（含收费站 39 项），独立第二阶段 12 项、第三阶段 19 项，共 312 项通过。见 `suite0.log` 至 `suite2.log`。 |
| 修复入包 | 从解压的主程序读取 46 个项目模块，各代码对象与相同环境编译的构建源码一致。`toll_data.py` 含纯 HUD 重复定义分组和附表 v4，`toll.py` 与 `toll_index.py` 含独立语音锁及短失配处理。三份文件均与工作区和回归副本逐字节相同。 |
| 包内容 | ZIP 1,170 项，CRC、清单内外一致性、1,169 个受管文件摘要与受信公钥通过。文件路径集合与上版一致。默认配置等于仓库模板。逐文件检查未发现个人配置、实驾记录、游戏地图或模组、存档、地图数据库及私钥。 |
| 启动 | Windows x64 冻结版自检通过，52 条内置语音、原始和处理后的 WAV、两份 SDK 插件均已核验。干净目录无预置地图索引。见 `selfcheck.txt`、`verify.json`。 |
| 构建提示 | PyInstaller 对 miniaudio 单文件模块收集与 pycparser 两个表模块的提示与上版相同。EXE 自检识别 miniaudio 1.73。见 `build.log`。 |

## 旧版升级与验证边界

用 v1.5.2-beta 的配置类生成标准、智能兼容和纯 SDK 三套合成配置，启用收费站图标与语音，设置提前量 4.5 秒。新版 EXE 分别载入并确认模式与提前量。用旧版正式 ZIP 的独立副本和旧提交的 `update_install.install` 离线安装本次四件套，纯 SDK 模式启动新版 EXE，界面、采样、语音和受管资源健康检查通过。测试进程使用独立互斥名，完成健康检查后退出。

隔离升级事务结果为 `healthy`，冲突 0。新旧目录各核对 1,169 项受管文件，旧配置及模拟自建语音包共 106 个文件逐字节保留。此次演练从本地附件安装，线上发现和下载待发布后验证。

源码版此前已通过四组实包共 16 次生命周期检查和法国同站实驾。该趟实驾定位稳定，短失配由历史轨迹回放和自动化测试覆盖。**打包版尚未实驾**，仍需复核图标持续显示、单次播报、短失配恢复、绕行静默、道路节点接缝及跨隔离区撤销与恢复。
