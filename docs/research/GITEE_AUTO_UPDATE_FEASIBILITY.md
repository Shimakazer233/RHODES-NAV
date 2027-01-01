# Gitee 自动更新预研与实测

可行，Windows x64 玩家可用外置助手匿名从 Gitee 找到并装好新版，保留个人文件并继续检查更新，现有便携版首次使用仍需另行取得更新入口。

| 核心问题 | 结果与证据 |
|---|---|
| 不登录、不访问 GitHub 能否发现新版？ | **真实通过**。旧 EXE 自报 v1.3.3-beta，Gitee 公开发行列表与标签查询均为 HTTP 200，按版本选出 v1.4.0-beta。 |
| 发现后能否由程序直接下载？ | **真实通过**。助手选中 `RHODES_NAV_v1.4.0-beta_win64.zip`，经 `foruda.gitee.com` 下载 19,017,497 字节，9.922 秒，SHA-256 为 `E1C00408F4A3FA30517525AC10BAE653E4A0599333C6491FBC957056F234FF9E`。同名校验文件和本地发布记录均吻合。 |
| 能否自动完成一次升级并启动？ | **真实通过**。隔离目录的独立 Python 助手等待 v1.3.3-beta 窗口正常退出，换入下载包，自动运行 v1.4.0-beta 自检和 GUI。核对了系统报告的进程路径、窗口标题、当次启动日志和自检内容。 |
| 配置和自定义语音是否保留？ | **真实通过**。提前量 6.5 秒、旧版纯 SDK 开关、自定义包 1 条语音均由新版读出。配置、语音清单、WAV、无关文件四项前后逐字节一致。 |
| 升级后能否再次检查和下载？ | **真实通过**。v1.4.0-beta 复查显示“已是最新”，附件请求 0 次。另一份 v1.3.2-beta 通过历史测试通道升到 v1.3.3-beta，重新查到并完整核验线上 v1.4.0-beta，停在安装前。 |
| 更新失败能否恢复旧版？ | **模拟通过**。在两份独立副本中分别制造新版无法启动、自检读不到语音。助手自动换回 v1.3.3-beta，实际自检和窗口启动均通过，四项文件和旧索引标记都在。 |

## 实测范围

2027-01-01，北京时间，Windows x64、Python 3.11.8。开工时 `main` 对齐本地 `origin/main`，HEAD `32ef6180991873f34bdf2b1b8c29e1ef02b73cad`。已跟踪文件与暂存区干净，原有未跟踪文件为[本次任务书](../plans/RHODES-NAV_Gitee自动更新预研与实测任务书.md)。另一个热修工作树 `hotfix/v1.3.3-beta-audio` 在 `25bc2f4`，仅只读核对其发行 ZIP 和校验文件。本轮交付限本地预研目录和交接入口。

- 程序从 [包版本](../../src/ets2_greenlight/__init__.py) 取 `__version__`。[冻结入口](../../scripts/rhodes_nav_entry.py) 转交 [CLI](../../src/ets2_greenlight/cli.py)，自检及启动日志均包含实际版本。历史版与现版入口均无内置更新命令。原型读取 EXE 的自检版本，测试通道上限及离线验收摘要只服务测试。
- [打包脚本](../../scripts/build_portable_release.py) 另有带 v 的 `RELEASE_VERSION`，以 PyInstaller onedir 生成单根 `RHODES_NAV_<tag>_win64/`，附带干净配置、内置语音、许可、模板及随包 DLL，再生成 ZIP 和同名 `.sha256`。仓库中没有独立的客户端版本清单。
- [现有工作流](../../.github/workflows/sync-gitee-release.yml) 调用[双平台脚本](../../scripts/release_dual_platform.py)，同步提交与标签、创建或更新发行记录、上传同一对附件，最后认证及匿名回读。标签、发行记录和两个附件可能先后到达。原型只复用仓库常量、文件散列与校验文件解析等本地函数。发布者的跨平台验证命令不适合玩家端。[双平台手册](../releases/DUAL_PLATFORM_RELEASE.md)

## 公开接口与选择规则

以 `https://gitee.com/api/v5/repos/Shimakazer233/RHODES-NAV` 为前缀，使用无凭据 HTTPS GET。直连标准库客户端，只发送固定客户端标识和请求所需的协议头，忽略 Cookie。网络请求只含仓库资源、分页参数和 Gitee 自身返回的分发路径。个人文件、配置、日志、本机路径均留在本地。

| 查询 | 实测 |
|---|---|
| `/releases/latest` | 200，ID 1555318，v1.4.0-beta，`prerelease=false`，含 ZIP、校验文件、源码 ZIP 与 tar.gz。本次包含 Beta。 |
| `/releases?per_page=100&page=1` | 200，3 条，返回顺序为 v1.3.2-beta、v1.3.3-beta、v1.4.0-beta，均为 `prerelease=false`。对应 `created_at` 为 2026-12-31 19:09:43、21:02:00 和 2027-01-01 12:16:18（+08:00）。响应缺少 `published_at`，精确公开时间未验证。 |
| `/releases?page=2&per_page=2` | 200，响应头总数 3、总页数 2，第 2 页为 v1.4.0-beta。 |
| `/tags?page=1&per_page=100` | 200，9 个 Git 标签，最高 v1.4.0-beta。早期 6 个标签缺少对应 Gitee 发行记录。 |

选择发行列表的 `assets[].name` 和 `browser_download_url`，用标签列表识别同步窗口。每页 100 条，最多 10 页，满页继续，超限时报告失败。仅取 latest 会依赖平台推荐规则，当前数据无法验证平台如何处理 `prerelease=true`。页面解析还会受登录页、文案和 HTML 结构影响。公开 API 已能提供所需信息，无需抓取页面或新增在线清单。

按主、次、修订号的数值及同号正式版优先级排序，兼容 v 前缀和大小写 Beta，1.10 高于 1.9。发布记录有未知格式或重复版本时停下复核。只接受最高目标标签对应的唯一 win64 ZIP 与同名校验文件，地址须匹配当前仓库、标签和文件名。源码、其他架构、旧版本附件均不能替代。

- 两边版本相同显示“已是最新”。本地更高时保留当前版本。
- 更高标签只有 Git 记录，或发行记录缺 ZIP、缺校验文件、附件 404 时，显示“发现新版但附件未就绪，请稍后重试”。下次主动检查重新查询。
- 登录、限流、连接失败、网页冒充文件、校验错误时显示“检查失败”，保留具体原因。429 停止请求。网络中断和部分临时服务错误允许一次重试。

## 下载及独立复核

所有实际附件均由发行记录触发。每个请求链均为 `gitee.com 302 → gitee.com 302 → foruda.gitee.com 200`，中间为本仓库的 `attach_files` 路径。表中秒数按单个文件计，含跳转，均一次成功。临时签名参数不入记录。

| 场景与文件 | 字节 | 秒 | SHA-256 |
|---|---:|---:|---|
| 主升级 v1.4.0-beta 的 `.zip.sha256` | 100 | 0.922 | `529DB0A8C0C8F6299EEF94671CBA0D76A89B3CABF2FAA592E64D62A6EFFE11F0` |
| 主升级 `RHODES_NAV_v1.4.0-beta_win64.zip` | 19,017,497 | 9.922 | `E1C00408F4A3FA30517525AC10BAE653E4A0599333C6491FBC957056F234FF9E` |
| 历史通道 v1.3.3-beta 的 `.zip.sha256` | 100 | 0.797 | `85AEAC502CD987B7755D05213DAFA968814753DA02602037BAF7878B09D05E29` |
| 历史通道 `RHODES_NAV_v1.3.3-beta_win64.zip` | 22,675,587 | 11.063 | `0B5AFAE3C921AD6EE50D566022B8021455897D55CE1CCA1DBB3E7D4F161C598A` |
| 中间版复查 v1.4.0-beta 的 `.zip.sha256` | 100 | 0.782 | `529DB0A8C0C8F6299EEF94671CBA0D76A89B3CABF2FAA592E64D62A6EFFE11F0` |
| 中间版复查 `RHODES_NAV_v1.4.0-beta_win64.zip` | 19,017,497 | 13.172 | `E1C00408F4A3FA30517525AC10BAE653E4A0599333C6491FBC957056F234FF9E` |

本地独立依据如下。相同标签出现未知摘要就停止执行，即使同源校验通过也要核对本地记录。

- v1.3.2-beta 使用仓库 `dist/` 留存 ZIP 及配对摘要，21,633,716 字节，`656F5D49585CD1BBAA7A94FD682994E424C5630A49190120CB458E823C541688`，1,109 个成员。
- v1.3.3-beta 使用 `D:\RHODES_NAV_v133_audio\dist` 的同名文件对及[历史发布记录](../handoffs/v1.3/MASTER_HANDOFF_v1.3.3-beta.md)，与上表相符，1,152 个成员。
- v1.4.0-beta 使用任务书和[发布交接](../handoffs/v1.4/V1.4.0_CODEX_HANDOFF.md)所列 `dist/candidate-20270101-e1c00408/` 的文件对，与上表相符，1,101 个成员。另有同名历史候选 `dist/RHODES_NAV_v1.4.0-beta_win64.zip`，实算 `35BE9C53788D4CD4B30A013C567BCABDB38EAB15B7696AEA804E3A90C67D1F8A`，已排除，未执行。

单次网络操作超时 15 秒，每次传输循环检查 120 秒预算，最多 3 次跳转。每页 JSON、校验文件、ZIP 分别限 4 MiB、4 KiB、64 MiB。临时写入 `.part`，核对响应、长度、文件头、校验行中的精确文件名及散列，失败清理未完成文件。验收记录复核后检查单根、Windows 路径、链接、重复项、CRC、说明版本、x64 PE 入口和资源。上限为 3,000 项、单项 64 MiB、总量 160 MiB、单项压缩比 150 倍。逐文件解压至同盘空目录。

## 升级、复查和数据

每次在 `D:\RHODES_UpdateLab` 下新建随机目录。助手在安装目录外运行，测试旧版正常启动后由助手检查、下载并暂存。预检要求可写和至少 512 MiB 空余。只对助手启动的 PID 查找匹配版本的可见窗口，发送 WM_CLOSE 并等待正常退出，再用 Windows 独占打开逐文件查占用。按起始 ZIP 成员清单识别旧内置资源。迁移后将 `app` 改名为 `backup`，将 `stage` 改名为 `app`。失败时隔离新目录，恢复旧目录并重启复验。

**主测试** `online-s6md3sa2`。系统查询的实际程序为该目录下 `app\RHODES_NAV.exe`。旧自检 PID 81876，旧界面 PID 81488，12:39:33 写入 v1.3.3-beta 的 UI 启动记录。新版自检 PID 79424，界面 PID 68780，12:39:49 写入 `RHODES NAV v1.4.0-beta startup (mode=ui, frozen=True, py=3.11.8)`。两次 GUI 均核对窗口标题后正常关闭。自检确认 64 位冻结程序、配置通过、纯 SDK、实验语音包 1 个片段、随包两枚 DLL 均为 OK、自检完成。

12:39:50 再由安装位置运行新版自检，PID 85648。从 `app` 作为工作目录重新启动外置检查进程，读取新自检报告、说明版本，并将安装入口与已核验 ZIP 逐字节比对。重新请求发行列表和标签，分别返回 13,961 和 2,912 字节，均 HTTP 200。双方均为 v1.4.0-beta，显示“已是最新”。该复查分支只报告后续新版本，防止连装。

**三个真实版本** `chain-u9i95h6s`。第一跳把线上发行列表的版本上限设为 v1.3.3-beta，v1.3.2-beta 界面 PID 7272 正常退出，v1.3.3-beta 自检 PID 85620、界面 PID 96752 均通过。第二跳自检 PID 90664，重启助手、解除上限，重新读取公开发行列表，下载上表最后两项。仅解压核验至 `verified-only`，安装目录仍为 v1.3.3-beta。此轮使用发行列表完成，增加 Git 标签同步检查后又完整复跑了主测试。

**数据核对**。两套升级样本各自与备份逐字节比较，四项全部相同。主测试 SHA-256 如下，配置含隔离路径，每次复跑摘要会变化。

| 文件 | 升级前与升级后相同的 SHA-256 |
|---|---|
| `config/default_config.json` | `7AEF672DEEF943907877CE922A13CB9C45BB724232B6027A2D8A8330280EB59C` |
| `data/voice_packs/lab_voice/manifest.json` | `DF9225A0ABE820D0744B3012F16CA286F7F9714501688218D4AB7A33A1977137` |
| `data/voice_packs/lab_voice/processed/ready.wav` | `D6D2C02685D9781BD39B912575D48361B816932E0C9FF8D42E43B5845D854AB3` |
| `notes/随车记录.txt` | `CE5BCCB0FADB66569BB13992DA324356A4B57F8D53D59A2B207445A517967D23` |

- 原样保留个人 JSON，由新版 [AppConfig.from_dict](../../src/ets2_greenlight/config.py) 在加载时迁移。实测旧 `map_compat_mode=true` 生效为 `map_runtime_mode=pure_sdk`。自定义包以旧版自带的语音 WAV 作样本，建立独立清单，只填 ready，预期其他片段缺失。全程静音。
- `logs/`、自定义语音等额外文件随迁。若未知文件与新版资源同名，保留在完整备份中。复查两套已安装包的全部 ZIP 成员，唯一差异均为个人配置。第三份仅下载解压的包逐文件完全相同。
- 旧 SQLite 索引及其伴随文件、DLC 扫描缓存和配时缓存留在备份。测试用过期标记验证迁移排除，纯 SDK 下新版自检明确显示索引隔离且文件不存在。普通模式从 2.2 升至 2.3 需重新建图，等待建图可与程序健康并存。实际地图重建及实车表现参阅[既有回归记录](../testing/V1.4.0_REGRESSION_REPORT.md)。

## 失败演练

| 情况 | 结果与保留证据 |
|---|---|
| 断网超时、429、登录跳转、未知分发域、200 返回 HTML | **模拟通过**。超时共两次尝试，其他异常停止。无安装切换。 |
| 仅有 Git 标签、缺 ZIP、缺校验、已列出附件却返回 404 | **模拟通过**。均进入附件未就绪分支。源码包和其他架构不会补位。 |
| 下载中断、错误校验文件名、SHA-256 不符 | **模拟通过**。截短响应重试一次仍失败，散列与名称错误直接停止。未完成文件清理，无可安装 ZIP。 |
| 排序、路径越界、盘符、设备名、反斜线、链接、异常压缩比 | **模拟通过**。上述网络和规则合计 14 个测试方法全部通过。`offline-0_1g2232` 保留四项摘要，旧自检 PID 76192、界面 PID 75524 通过。 |
| 文件占用 | **真实通过**。`lock-28bp7ei0` 打开旧 EXE 持有句柄，Windows 返回共享冲突 32，切换前停止。释放后旧自检 PID 58116、界面 PID 94168 通过。 |
| 新版无法启动 | **模拟通过**。`start-ct3u51u0` 换入本地核验包后临时改名其入口，触发 WinError 2。自动恢复 v1.3.3-beta，自检 PID 58580、界面 PID 88948。 |
| 新版自检退化 | **模拟通过**。`health-udjyq3b7` 切换后移走测试 WAV，新自检 PID 87456 退出码为 0 且写了“自检完成”，实际片段数从 1 降至 0。助手据此回滚，旧自检 PID 61384、界面 PID 67700，片段数回到 1。 |

两次回滚各自核验全部个人文件及旧索引标记。故障使用本地独立安装副本或替换 HTTPS 响应，成功样本另存。限流、登录和网络中断均为本地注入。

## 复跑与清理

[外置助手](gitee_update_lab/run.py) · [匿名查询与下载](gitee_update_lab/gitee.py) · [包验证和迁移](gitee_update_lab/portable.py) · [进程及自检](gitee_update_lab/windows.py) · [离线故障入口](gitee_update_lab/faults.py)

在本机仓库根目录用 PowerShell 运行，需 Windows x64 可交互桌面、Python 3.11 标准库、现有发布脚本和上述本地 ZIP 对。online 需要本地 1.3.3，chain 需要本地 1.3.2，三项换包故障需要 1.3.3 和指定候选 1.4.0。测试窗口自动开关。前两条主动联网，每次仅允许安装一跳。其余为离线复验。

```powershell
python -I -B -X utf8 -u docs/research/gitee_update_lab/run.py online
python -I -B -X utf8 -u docs/research/gitee_update_lab/run.py chain
python -I -B -X utf8 -u docs/research/gitee_update_lab/faults.py
python -I -B -X utf8 -u docs/research/gitee_update_lab/run.py lock
python -I -B -X utf8 -u docs/research/gitee_update_lab/run.py start
python -I -B -X utf8 -u docs/research/gitee_update_lab/run.py health
```

如需在现有主测试样本再次查询，进入该样本的 `app` 后调用同一个外置助手。保留相邻的 `fresh.txt` 和 `download-<tag>` 供版本核验。此模式只查询。换机复跑需按实际仓库位置调整脚本路径、本地留存包路径及实验根目录。

```powershell
Set-Location -LiteralPath 'D:\RHODES_UpdateLab\online-s6md3sa2\app'
python -I -B -X utf8 -u 'D:\A欧卡2红绿灯提醒工具\docs\research\gitee_update_lab\run.py' recheck
```

每次运行首行打印实验目录。进程环境将用户目录、AppData、临时文件重定向到该实验目录，配置显式指向模拟游戏和文档目录。1.3.x 会回退扫描候选，因此创建两个空基础档案标记和较新时间戳的空游戏日志。自检显示两个标记、无活跃档案。首启向导、声音和录制关闭，使用独立互斥量。日志与缓存均留在副本内。测试使用随包文件检查，未部署游戏插件。

清理时退出测试目录，确认测试进程结束后，在资源管理器中只删除 `D:\RHODES_UpdateLab` 内对应的本次随机子目录。它包含下载、解压、旧备份及未脱敏自检和日志。保留仓库内原型即可从本地留存包重跑。

## 给项目负责人和极其猫的实施建议

1. 继续用现有双平台流程。首次由玩家手动下载一次带助手的新便携包，解压到新目录并导入个人文件。以后从设置页主动点“检查更新”，显示版本、附件和失败原因，确认后启动独立助手。默认离线。玩家版把助手打包为 EXE，运行前复制到安装目录外，等待主程序退出再换目录。
2. 正式接入时在 `src/ets2_greenlight/ui.py` 增加入口，`cli.py` 增加结构化版本及自检结果，沿用 `config.py` 与 `voice_pack.py` 的迁移和语音语义。新增检查模块和独立助手入口。在 `scripts/build_portable_release.py` 从 `__version__` 派生发布名，并在 `scripts/rhodes_nav.spec` 或独立 spec 纳入助手。用发布文件清单识别内置资源，用户覆盖冲突保留备份并提示。
3. Gitee 同步过程中按最高标签、发行记录、附件成对就绪的顺序判断，缺件让玩家稍后重试。保持现有上传及匿名回读机制。正式支持无人值守安装前，需要能独立证明来源。建议构建完成、校验 ZIP 后，由受控发布端签名包含版本、平台、文件名、大小和 SHA-256 的清单，随同一发行版同步。客户端内置公钥验签并防降级。届时扩展 `scripts/release_dual_platform.py` 及对应工作流的附件同步和回读，缺签名、旧清单或签名轮换失败时暂停安装。当前发现和下载可直接沿用现有发行记录。
4. **未验证**。同源 SHA-256 只能检查完整性。本轮依靠三份本地可信记录约束执行，尚无正式签名链。其他地区网络、真实限流或验证码、`prerelease=true`、未来新格式、断电中途恢复、杀软持续占用、助手自身跨版本更新、非默认外部语音目录、真实存档与地图升级均待验证。目录切换分两次改名，正式版需增加持久恢复记录，覆盖中途断电。以上结论适用于所测 Windows 便携包和隔离环境。
