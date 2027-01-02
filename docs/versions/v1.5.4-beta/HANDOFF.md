# v1.5.4-beta 发行记录

2027-01-02 · [主交接书](../../MASTER_HANDOFF.md) · [发布说明](../../releases/v1.5.4-beta.md) · [行车日志专项验收](../../testing/V1.5.4_DRIVING_LOG_REPORT.md) · [GitHub](https://github.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.4-beta) · [Gitee](https://gitee.com/Shimakazer233/RHODES-NAV/releases/tag/v1.5.4-beta)

## 冻结基线与成品验收

基于 v1.5.3-beta 的 `2a54af8` 增量开发。冻结范围包括收费站定位与语音、图标恢复、悬浮窗纵坐标、收费附表 v5 自动重建和行车日志循环记录、独立事件、脱敏导出与回放。法国复测中图标持续显示至暂停，语音完整一次。黑山 06 通往收费站的下坡匝道按历史通路重建回放，持续显示至入口；绕行反例静默。

- 隔离目录 `build/v154-20270102-release/`。主套件 335 项、收费第二阶段 12 项、第三阶段 19 项，合计 366 项通过，零跳过。旧 Tk 窗口销毁后的定时回调与主题提示仍可见。
- 构建和回归使用独立副本，内置语音与只读 SDK 插件来自已验签的上一版。构建一次，ZIP 共 1,170 项。解压后核对 1,169 项受管文件、清单和公钥。与上一版路径集合一致。包内 50 个项目模块与冻结源码编译结果逐个一致。配置等于仓库模板。未发现玩家数据、实驾记录、数据库、游戏资源或私钥。
- Windows x64 成品自检通过。52 条语音、两份 SDK 插件和 miniaudio 1.73 就绪。独立输入合成样本，回放 290 帧。PyInstaller 对 miniaudio 模块收集和 pycparser 表模块的提示与上版相同。
- 用上版标签的安装器和上版已签名 ZIP 独立副本执行离线升级。新程序实际启动，GUI、采样、语音与资源检查返回 `healthy`，冲突 0，配置及模拟语音目录共 107 个文件逐字节保留。便携包实际游戏道路驾驶待验证。

## 正式附件

生产密钥 ID 为 `rhodes-nav-prod-2027-01`。Ed25519 对清单原始字节签名，清单绑定版本、文件名、大小及 ZIP 的 SHA-256。正式签名工具、新版程序和旧版更新协议验签通过。签名范围为更新清单，Windows Authenticode 属于另一套机制。原件位于 `dist/candidate-20270102-v154-signed-e042e3ef/`，本地审计清单 `.files.json` 单独留存。

| 文件 | 字节 | SHA-256 |
|---|---:|---|
| `RHODES_NAV_v1.5.4-beta_win64.zip` | 30,493,657 | `e042e3ef7595c4d6a336ac6f468b2f1c3099c6a18668dbfd64c362935ae9b90f` |
| `RHODES_NAV_v1.5.4-beta_win64.zip.manifest.json` | 265 | `23e020a44d431eefaf4046429c246f1b87871d844a388dbf0dc2b438fc497a7d` |
| `RHODES_NAV_v1.5.4-beta_win64.zip.sha256` | 100 | `aa4166e4540118e8fcf92711f3c1ee3679b9efc40aa4dd802597495aee662c77` |
| `RHODES_NAV_v1.5.4-beta_win64.zip.sig` | 64 | `1c8530120c9ff25ee855a0653bc3ddbda8ebc9e91e5c9808c24e20d80e18b34a` |

## Gitee 预检

使用 v1.5.3-beta 标签的 [更新客户端](../../../src/ets2_greenlight/update_client.py) 匿名分页读取 Gitee API v5 的 `releases` 和 `tags`，返回 7 个发行版与 13 个标签。客户端比较版本号选择最高版本，若更高标签尚未发布则提示同步中。预检选中 v1.5.3-beta。

客户端按四个精确文件名查找唯一的 `assets` 记录，要求 `browser_download_url` 与仓库、标签和文件名组成的标准 HTTPS 地址一致。下载允许跳转至同仓库的 `attach_files/<编号>/download/<文件名>`，随后可到 `foruda.gitee.com/attach_file/`。清单与签名先验，下载时核对校验文件和 ZIP，安装前再验四件套。

v1.5.2-beta 历史发行中 ZIP、清单和签名由浏览器补传。实测 v1.5.2-beta 和 v1.5.3-beta 的 API 附件字段均通过客户端检查，按原客户端网络规则匿名回读 v1.5.2-beta 四件套，30,381,217 字节 ZIP 通过签名和摘要验证。浏览器上传可用于补齐缺件，前提是 Gitee 生成上述正式发行附件并能匿名下载。
