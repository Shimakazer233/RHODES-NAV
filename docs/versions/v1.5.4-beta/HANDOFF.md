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

## 双平台发布复核

2027-01-02，GitHub 与 Gitee 正式公开发行，均为 `prerelease=false`。两个远端的附注标签对象为 `6b08666ac82bcb8ae11a668ea86d3b62fdcb224b`，均解析至 [发行提交 7f0108a](https://github.com/Shimakazer233/RHODES-NAV/commit/7f0108a1efb34723152bac76c612bbc7c54eab0c)。发布时两端 main 同步至该提交，后续验收文档独立提交。恢复发行源码请使用 `v1.5.4-beta` 标签。

1. GitHub 先上传四件套至草稿，确认附件齐全后公开，并设为最新发行。GitHub 默认域名解析地址一度连接重置，本次 Git 传输使用 GitHub 公布的另一服务地址，保留原域名与 HTTPS 证书校验。
2. [首次同步](https://github.com/Shimakazer233/RHODES-NAV/actions/runs/53241832822) 已推送 Gitee 分支与标签、创建发行版并上传校验文件。ZIP 在 168 秒内仅发送 6,422,528 / 30,493,657 字节。确认工作流已取消后，复用 Chrome 登录，在 Gitee 现有发行版 `1560349` 的编辑页补传同一套 ZIP、签名清单及签名。
3. [复核任务](https://github.com/Shimakazer233/RHODES-NAV/actions/runs/53242495959) 关闭强制替换，四件均跳过重复上传。核对标题、正文、标签、公开状态和附件，执行远端下载及验签，结果为 `ok=true`、`signature_verified=true`。匿名 API 回读的四个附件名称和下载地址均通过旧版客户端检查。
4. 本机从 GitHub 公开地址匿名下载四件套，各跟随一次重定向后返回 HTTP 200。Gitee 四件套由下述旧版正式更新器匿名下载。两组逐件核对大小、SHA-256 和完整字节，均与签名原件相同。新版 EXE 对两组分别执行 `--verify-release`，均返回 `verified=true`。

## 旧版正式程序在线更新

在 `build/v154-20270102-release/online/RHODES/` 解压已验签的 v1.5.3-beta 正式包，使用合成配置和模拟自建语音目录。游戏暂停，选择纯 SDK 模式，提前量 4.5 秒，收费提醒及收费语音开关启用，限速窗纵坐标 −1，关闭测试录制和主语音。

- 从正式程序界面点击「检查更新」，客户端通过 Gitee 公开 API 发现 v1.5.4-beta，显示 29.1 MiB、签名已验证。点击「立即更新」后由客户端完成真实下载、校验、外部助手交接和原位置重启。
- 事务为 `healthy`，冲突 0。实际窗口版本为 v1.5.4-beta，更新结果页确认成功。新旧目录分别校验 1,169 个受管文件。配置与模拟自建语音目录共 107 个文件，逐字节与升级前一致。负责人也确认可正常更新。
- 升级后的同一 EXE 通过 `--check-update` 再次访问 Gitee，返回 `local=remote=v1.5.4-beta`、`available=false`、`size=0`。本机证据包括 `new-online-check.json`、`release-metadata.json`、`github-public-verified.json`、`online/` 下的升级事务、健康报告、旧目录备份及四件套。保留原生产公钥和全部更新校验流程。
