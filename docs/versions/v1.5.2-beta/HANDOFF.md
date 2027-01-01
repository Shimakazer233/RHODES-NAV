# v1.5.2-beta 交接与验收

2027-01-01 · [最终范围](DEVELOPMENT_PLAN.md) · [发行说明](../../releases/v1.5.2-beta.md) · [主交接书](../../MASTER_HANDOFF.md)

## 裁剪结果

基准为 `v1.5.1-beta`（`aac5070`），开发起点为 `main` 的 `4d65f1f`。裁剪前将 26 份未提交文件及 Git 差异备份至仓库外独立目录，逐文件比对 SHA-256。原有本地实验副本留存。依据负责人最终指令，删除未知区域扩展及专用空间表、运行时准入、语音和几何变动。降级仲裁、收费站、红绿灯、绿波、高速出口和限速的业务文件与基准相同。索引沿用 Schema 2.3 及解析器 v6。

- [手动清理](../../../src/ets2_greenlight/map_cache.py)仅扫描安装目录下 `data/` 顶层白名单。确认后预检占用，保留失败库对应的辅助文件。[清理细则](../../MASTER_HANDOFF.md#手动清除缓存)
- [模组检测](../../../src/ets2_greenlight/map_builder.py)收集可归因的第三方缺包、工坊资源不匹配、AEM 与打开失败。未识别的散装媒体目录也须确认。[共用弹窗](../../../src/ets2_greenlight/setup_wizard.py)默认纯 SDK，关闭等同取消。CLI 需确认时返回界面处理。
- [引擎](../../../src/ets2_greenlight/engine.py)重新探测当前环境。配置字段 `approved_mod_environment` 绑定一次明确同意的组合。调序、内容或故障变化触发重评。指纹规则变化可能导致首次重建。清缓存保留选择。[运行时校验](../../../src/ets2_greenlight/map_index.py)核对 `unverified_mods`、忽略清单和有效归档，收费附表沿用原校验。
- 仅对可确认跳过的第三方异常提供选择。基础资源错误、已挂载包内关键拓扑受保护、所有扇区不可读等按原策略处理。误跳地图模组可能导致地图缺失或错误提示，玩家可选择纯 SDK。大归档的有界采样沿用既有限制。

## 本轮回归

Windows x64 独立副本 `build/v152-trim-20270101-2036/regression/`，由已核验的 v1.5.1 正式 ZIP 补充内置资源。运行结果留在同级 `regression.log`，独立套件结果录自命令输出。

| 对象 | 本轮结果 | 覆盖边界 |
|---|---|---|
| 主套件 `unittest discover -s tests -v` | 263 项通过，36.018 秒 | 含下列三个专项 |
| [缓存](../../../tests/test_map_cache.py) | 8 项通过 | 白名单、占用、链接、失败、按钮与重启 |
| [模组确认](../../../tests/test_mod_review.py) | 14 项通过 | 合成工坊、缺包、AEM、坏包、三个选择、关闭、96/120/144 DPI、复用和失效、收费同源、基础资源保护 |
| [收费站主套件](../../../tests/test_toll.py) | 21 项通过 | 现有收费站逻辑 |
| [收费第二阶段](../../research/toll_phase2/test_phase2.py) | 12 项通过 | 原有独立用例 |
| [收费第三阶段](../../research/toll_phase3/test_phase3.py) | 19 项通过 | 使用归档结果表 |

共 294 项通过。模组故障为合成模拟，玩家原包实测与实驾未覆盖。

## 发行记录

构建源为裁剪后的未提交工作区，暂存区为空，源码与回归副本逐文件相同。独立构建目录为 `build/v152-trim-20270101-2036/release/`。按[正式流程](../../releases/UPDATER_SIGNING.md)构建一次，正式附件位于 `dist/candidate-20270101-v152-signed-11906819/`。签名工具和解压后的新版 EXE 验签通过。ZIP 共 1,170 项，CRC、包内外清单和 1,169 项受管文件摘要通过。Windows x64 便携版自检确认内置 52 条语音。

| 附件 | 字节 | SHA-256 |
|---|---:|---|
| `RHODES_NAV_v1.5.2-beta_win64.zip` | 30,381,217 | `11906819298d5a9a0179b22cab09f650a794ed1a51dacb403bf4473a6dd24856` |
| `.zip.sha256` | 100 | `32f49da27405adfa4d51654b4ae297660dca4ee7a5a5bf9a419ed0e62686cc1d` |
| `.zip.manifest.json` | 265 | `035bb13ea9688ca6db2a3f0e2a1b57db74fdafffe9995449eb8334b41e1f3968` |
| `.zip.sig` | 64 | `92aefa653d62a5ef44469820db8467b09f40941e6736774ccfd53dcbadb8b2c6` |

**隔离升级通过。** 使用 `v1.5.1-beta` 标签的更新器源码校验附件，从上一版正式 ZIP 解压测试副本后调用 `update_install.install`。新版 EXE 启动并通过 GUI、采样、语音和资源检查，结果为 `healthy`，冲突 0。新旧目录各核对 1,169 项受管文件，配置、自建语音清单及 WAV 逐字节相同。在线发现与下载另行记录。
