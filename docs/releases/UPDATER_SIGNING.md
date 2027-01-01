# Windows 便携版更新签名

**2027-01-01 · v1.5.0-beta 生产签名已经接入。** 当前密钥 ID 为 `rhodes-nav-prod-2027-01`，32 字节公钥的 SHA-256 指纹为 `C89E9ACC5719FA91DB4969F59A81E2141E3E99B8D4A5C17467C21906CE18222A`。正式包已签名。签名对象为更新清单，Windows Authenticode 代码签名另属独立机制。

## 受信边界

- [版本源](../../src/ets2_greenlight/__init__.py) 提供程序版本。[发行协议](../../src/ets2_greenlight/update_release.py) 派生标签与文件名。[公钥表](../../src/ets2_greenlight/update_keys.py) 定义 `TRUSTED_KEYS` 和 `SIGNING_KEY_ID`。公钥使用 Ed25519 原始 32 字节的小写十六进制。客户端只信任程序内置映射。
- 发行附件为 `RHODES_NAV_<tag>_win64.zip` 以及在完整 ZIP 文件名后追加 `.sha256`、`.manifest.json`、`.sig` 的三个文件。最后一个文件为 64 字节二进制签名。构建旁的 `.files.json` 是包内 `release-files.json` 的审计副本，记录受管路径和逐文件 SHA-256，留作本地审计。
- 清单字段为 `format=1`、`project=Shimakazer233/RHODES-NAV`、`version`（带 v）、`platform=win64`、`filename`、`size`（字节）、`sha256`（小写十六进制）、`key_id`。按键排序，紧凑 JSON、UTF-8、无 BOM、无末尾换行。cryptography 的 Ed25519 对清单文件原始字节签名。任何重排、换行或替换均须拒绝。
- 客户端先验清单签名，再核对全部字段和更高版本；确认后下载同名校验文件及 ZIP。外部助手在换版前重新验证本地四件套。发行说明按未受信纯文本展示。历史 v1.4 及更早版本仍允许查询和双平台回读，自动安装要求完整的受信签名。

## 本机保管

在受控 Windows 签名机上可用 `python -m pip install "cryptography>=43" pywin32` 安装签名依赖。

签名机使用 Windows、Python 3.11、cryptography 和 pywin32。签名工具位于 [sign_release.py](../../scripts/sign_release.py)，本机存取由 [windows_signing.py](../../scripts/windows_signing.py) 实现。私钥由 cryptography 的 Ed25519 生成器产生。主副本和恢复副本分别由 Windows DPAPI 当前用户作用域加密，保存在仓库外本机用户的 LocalAppData 专用目录。目录访问控制仅允许当前账户。生产密钥与隔离演练密钥分别生成。构建、客户端、CI 均只使用公钥。

Windows 打包应用可能将 LocalAppData 重定向到应用包的 LocalCache。当前两份文件已确认位于同一应用的缓存目录，重置或卸载该应用前务必完成离线导出。若普通终端找不到密钥，使用原签名环境核实存储位置，避免重新生成。

登录原签名账户，在仓库根目录运行下列命令。它逐个解密并核对两个副本的公钥，只输出 ID 和状态。DPAPI 的保护范围是此 Windows 用户，能在该账户下执行的程序也可能调用 DPAPI。只在受控环境运行经过审阅的签名代码。

```powershell
python -P -B scripts/sign_release.py status-local
```

## 私钥备份与恢复

**当前已有同机加密恢复副本。跨设备备份还需要负责人亲自设定口令并保管离线介质。** 两个同机副本依赖同一用户凭据。换机、重装或重置账户前先完成离线导出。

1. 准备仓库与发布目录之外的离线加密介质。以下以 `X:\RHODES-Signing` 为例，替换为已经创建的实际受控目录。使用交互式 PowerShell，保持屏幕录制、终端转录和调试跟踪关闭。
2. 输入两次至少 16 个字符的高强度独立口令，建议使用密码管理器生成并与备份介质分开保管。命令从本机恢复副本读取，核对公钥，独占创建口令加密的 PKCS#8 PEM，再解密回读并比较公钥。文件已存在时拒绝覆盖。口令只在交互终端输入。
3. 收到 `encrypted backup verified` 后安全弹出介质，异地保管。严禁将私钥文件、口令或 DPAPI 文件复制进仓库、安装包、日志、文档或 CI。恢复时在新签名机上使用经过审核且包含上述公钥的源码，安装 cryptography、pywin32。确认没有同 ID 本地密钥再恢复。工具拒绝不匹配公钥和覆盖旧密钥。

```powershell
# 原签名机导出
python -P -B scripts/sign_release.py backup-local --key X:\RHODES-Signing\release-backup.pem

# 新签名机恢复
python -P -B scripts/sign_release.py restore-local --key X:\RHODES-Signing\release-backup.pem
python -P -B scripts/sign_release.py status-local
```

导出恢复路径已用临时测试密钥验证加密 PEM 读写和错误身份拒绝。正式生产口令由负责人设置。若本机主副本损坏而恢复副本可用，先按上面的备份步骤导出，再在干净账户下恢复。若全部丢失，需要通过独立可信渠道分发内置新公钥的安装包。

## 后续版本构建与签名

1. 修改唯一版本源 `src/ets2_greenlight/__init__.py`，同步版本断言、变更说明和发布标签。保留当前公钥与 ID，常规升级沿用同一密钥。先在有受控音频和随包 DLL 的独立干净源码副本中回归。打包前清点发行目录，确保没有同名历史包。
2. 只构建一次。核对 ZIP、SHA-256、包内外文件清单与预期公钥。签名机从审核过的源版本运行签名工具，`--dist` 指向待签文件夹。签名前核对全部受管文件、信任集合及 ZIP 摘要。签名后复验，分发时复用相同字节。
3. 在只有公钥的环境执行 verify，或把包解压到独立目录，调用其 EXE 验证同一版本的四个附件。有效时退出码 0，报告中 `verified=true`。验签失败即停止；签名命令仅补同内容缺件，已有不同签名材料会拒绝覆盖。
4. 按[双平台手册](DUAL_PLATFORM_RELEASE.md)在另行获准发布后使用 `--skip-build --dist-dir`。同步工作流只需公开验签依赖。无需给发布平台配置签名私钥。

```powershell
# 在独立构建副本运行
python -B -X utf8 scripts/build_portable_release.py

# 在签名机运行，按实际位置设置发行目录
$releaseDir = (Resolve-Path .\dist).Path
python -P -B scripts/sign_release.py status-local
python -P -B scripts/sign_release.py sign-local --dist $releaseDir
python -P -B scripts/sign_release.py verify --dist $releaseDir

# 在独立验证机，从已解压的便携目录运行，替换附件目录
Start-Process -FilePath .\RHODES_NAV.exe -WindowStyle Hidden -Wait -PassThru -ArgumentList '--verify-release "D:\Release Files" --report-file verify.json'
Get-Content -Encoding UTF8 .\verify.json
```

本次交付附件可直接离线复验。

```powershell
python -P -B scripts/sign_release.py verify --dist dist/candidate-20270101-v150-signed-6fed6323
```

## 轮换与事故

先由当前受信的旧密钥签署一个同时内置新、旧公钥的过渡构建，保持旧 ID 为签名 ID。待玩家完成过渡后再切换签名 ID。跨过过渡包的旧客户端无法接受仅由新密钥签名的最新版，需要手动安装可信版本。退役密钥从后续可信集合移除，历史签名可用对应受审源码离线复核。密钥疑似泄露时暂停发行，通过独立可信渠道重新确认公钥和安装包并手动迁移。单一旧密钥无法独立完成安全撤销。

确需轮换时，在受控机器用 `python -P -B scripts/sign_release.py generate-local --id <新的唯一ID>` 生成新密钥，记录工具打印的公钥。在公钥表中保留旧公钥并增加新公钥，再按上面的过渡顺序逐步切换。每个新的签名 ID 都要独立完成备份与恢复演练。
