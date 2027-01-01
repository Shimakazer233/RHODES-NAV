# RHODES-NAV 双平台发布与镜像维护手册（GitHub + Gitee）

本文档面向项目维护者及后续接手的 Agent，规范 RHODES-NAV 在 **GitHub（主仓库）** 与 **Gitee（国内镜像仓库）** 的双平台代码同步、自动发布、单平台失败重试与安全红线。

---

## 1. 仓库定位与远程配置

| 平台 | 角色 | 仓库地址 | 本地 Git 远程名 | 本地推送认证方式 |
|---|---|---|---|---|
| **GitHub** | 主仓库（唯一真实源） | `https://github.com/Shimakazer233/RHODES-NAV` | `origin` | HTTPS + Windows Git Credential Manager / `gh` CLI |
| **Gitee** | 国内镜像仓库（公开只读镜像） | `https://gitee.com/Shimakazer233/RHODES-NAV` | `gitee` | 专用 Ed25519 SSH 密钥（`~/.ssh/id_ed25519_gitee`） |

### 本地 SSH 隔离配置（不影响 GitHub）

本机在 `~/.ssh/config` 中为 `gitee.com` 单独指定专用密钥：

```sshconfig
Host gitee.com
    HostName gitee.com
    User git
    IdentityFile ~/.ssh/id_ed25519_gitee
    IdentitiesOnly yes
```

- 验证 SSH 连通性：`ssh -T git@gitee.com`（应返回 `Hi pebbles(@Shimakazer233)! You've successfully authenticated...`）。
- 保留 `origin` 为 GitHub HTTPS 不变，禁止在远程 URL 中写入任何密码或 Access Token。

---

## 2. 安全与合规红线

1. **严禁提交凭据**：任何密码、SSH 私钥、Gitee 私人令牌（`GITEE_TOKEN`）严禁写入源码、配置文件、Git 提交历史、远程仓库 URL 或运行日志。
2. **最小权限原则**：Gitee 私人令牌仅勾选 **`projects`** 权限（满足 HTTPS 推送与 OpenAPI v5 Release/附件操作），通过 GitHub 仓库 **Settings → Secrets and variables → Actions → `GITEE_TOKEN`** 安全托管。
3. **禁止破坏性推送**：所有脚本与 GitHub Actions 均严禁使用 `git push --force`、覆盖已有提交或删除远程分支。
4. **仅构建一次安装包**：每个版本只构建一次 Windows 绿色便携版 ZIP 与 `.sha256`，GitHub 与 Gitee 上传完全相同的二进制文件。
5. **不提前发布未验收版本**：严禁将本地开发或待实机验收的工作区改动提前打标或同步至公开仓库。

---

## 3. 自动同步机制（GitHub Actions 优先）

工作流文件：[`.github/workflows/sync-gitee-release.yml`](../../.github/workflows/sync-gitee-release.yml)
核心实现脚本：[`scripts/release_dual_platform.py`](../../scripts/release_dual_platform.py)（Python 3.10+，验签需要 cryptography，使用 Gitee 官方 OpenAPI v5：`POST/PATCH /v5/repos/{owner}/{repo}/releases` 与 `POST/GET/DELETE /v5/repos/{owner}/{repo}/releases/{release_id}/attach_files`）。

### 3.1 自动触发流程

发布脚本先创建 GitHub 草稿并上传该标签要求的全部附件，再公开发行版。已有发行版也先同步附件再更新说明。GitHub 发布（`published`）或编辑（`edited`）事件会触发以下步骤。
1. 完整检出仓库历史与全部标签（`fetch-depth: 0`）。
2. 从 GitHub Release 读取元数据（`tag_name`、`name`、`body`、`prerelease`、`target_commitish`）并下载对应发行附件，v1.5 起还需 `.zip.manifest.json` 和 `.zip.sig`。
3. 仅在文件大小与 GitHub 提供的 SHA-256 均匹配时复用本地附件。缺摘要或不一致时从 GitHub 获取对应文件。v1.5 起对临时目录中的整套附件核对签名、发行元数据及包内公钥声明，上传同一份已核验的副本。
4. 通过临时 `GIT_ASKPASS`（Token 仅经环境变量传递、不入 URL/日志）以非强制方式推送 `main` 分支和目标标签到 Gitee。
5. 幂等创建或更新 Gitee Release（按 `tag_name` 查重，存在则 `PATCH` 更新，绝不重复创建）。
6. 幂等上传该版本全部附件（同名且字节大小一致时跳过；大小不一致时先删旧附件再上传，绝不产生重复附件）。
7. 核验提交 SHA、版本标签、标题、正文和预发布状态，通过认证 API 和匿名直链分别回读附件，并将结果写入 GitHub Actions Summary。跳过上传的同名文件也要回读。v1.5 起对匿名回读得到的四件套再次验签，成功时验证报告包含 `signature_verified=true`。

脚本按六个阶段实时输出进度。JSON 请求超时 20 秒，Git 命令超时 90 秒，文件传输单次网络操作超时 45 秒。上传循环限 15 分钟，下载循环限 5 分钟，长传输每约 20 秒记录字节数。临时网络故障和 HTTP 408、429、500、502、503、504 只做有限重试。上传最多尝试两次，重试前重新查询服务端，避免重复写入。整个作业限 45 分钟。

### 3.2 首次配置 Gitee Token（最小权限）

1. 登录 Gitee，前往 **个人设置 → 安全设置 → 私人令牌**（`https://gitee.com/profile/personal_access_tokens`）。
2. 点击 **生成新令牌**，描述填写如 `RHODES-NAV GitHub Actions Sync`，**仅勾选 `projects`**，提交验证后复制一次性明文 Token。
3. 将 Token 写入 GitHub Actions Secrets（推荐直接在本地终端使用 `gh` CLI，避免经过聊天记录）：
   ```powershell
   gh secret set GITEE_TOKEN --repo Shimakazer233/RHODES-NAV
   ```
   或在 GitHub 网页端进入 **Settings → Secrets and variables → Actions → New repository secret**，名称填 `GITEE_TOKEN`。
4. （可选）如需更改镜像仓库属主或仓库名，可在 Repository Variables 中设置 `GITEE_OWNER` 与 `GITEE_REPO`（默认 `Shimakazer233` / `RHODES-NAV`）。

---

## 4. 标准发版操作步骤（后续版本）

v1.5 起按[签名操作](UPDATER_SIGNING.md)构建一次、签名并在独立环境验签。下列示例仅用于验收通过且获准发布后，要求源版本、附注标签、包内版本和签名版本一致。当前 v1.5.0-beta 已完成本地生产签名。只发布 ZIP、同名 .sha256、.manifest.json 和 .sig，保留 .files.json 供本地审计。发布机和工作流只负责核验公钥签名。

### 方式 A：推荐（本地构建并发布 GitHub，由 GitHub Actions 自动同步 Gitee）

```powershell
python scripts/release_dual_platform.py publish `
  --tag v1.5.0-beta `
  --title "RHODES-NAV v1.5.0-beta ｜<版本主题>" `
  --notes-file .\release-notes.md --skip-build `
  --dist-dir dist/candidate-20270101-v150-signed-6fed6323 `
  --target github
```

GitHub Release 发布成功后，`.github/workflows/sync-gitee-release.yml` 会自动触发同步至 Gitee；随后可运行验证命令确认双平台一致：

```powershell
python scripts/release_dual_platform.py verify --tag v1.5.0-beta
```

### 方式 B：本地直接双平台发布（需要当前终端临时设置 `$env:GITEE_TOKEN`）

```powershell
python scripts/release_dual_platform.py publish `
  --tag v1.5.0-beta `
  --title "RHODES-NAV v1.5.0-beta ｜<版本主题>" `
  --notes-file .\release-notes.md --skip-build `
  --dist-dir dist/candidate-20270101-v150-signed-6fed6323 `
  --target both `
  --gitee-push-mode ssh
```

---

## 5. 单平台失败独立重试

对 v1.5 标签复用同一份已签四件套，缺件重跑对应同步作业。若同名同大小但回读摘要不同，先调查来源、确认受信原件及同步任务结束，再用工作流 `replace_attachments` 替换并重新回读。下面的旧版命令仅展示历史流程，历史标签继续按两件套查询。

所有操作均具备幂等保护，失败后可单独重试某一平台，不会重复创建 Release 或重复上传附件：

- **通过 GitHub Actions 重试 Gitee 同步（推荐，无需本地 Token）**：
  ```powershell
  gh workflow run sync-gitee-release.yml -f tag_name=v1.3.1-beta -f sync_branch=main
  ```
  或在 GitHub 网页端进入 **Actions → Sync GitHub Release to Gitee → Run workflow**，填入目标 Tag 即可。
- **在本地仅重试 Gitee 同步**（需临时设置 `$env:GITEE_TOKEN`）：
  ```powershell
  python scripts/release_dual_platform.py sync-from-github --tag v1.3.1-beta --local-dist-dir dist
  ```
- **在本地仅重试 GitHub 发布（复用已有构建产物，跳过测试与重复打包）**：
  ```powershell
  python scripts/release_dual_platform.py publish `
    --tag v1.3.1-beta `
    --title "RHODES-NAV v1.3.1-beta ｜故障诊断增强、加密模组识别与兼容性保护" `
    --notes-file <发布说明.md> `
    --target github --skip-tests --skip-build
  ```

---

## 6. 跨平台验收命令与 Gitee 平台已知限制

执行验收命令：

```powershell
python scripts/release_dual_platform.py verify --tag v1.5.0-beta
```

核验项目：
1. GitHub 与 Gitee 上目标 Tag 指向的 Commit SHA 完全一致。
2. Release 标题与预发布状态（`prerelease`）一致。
3. 该标签全部发行附件在两平台均存在、字节大小一致，且下载后的 SHA-256 校验值完全一致。
4. Gitee 仓库主页与 Release 页面支持未登录用户直接公开浏览。
5. 从 Gitee 发行版公开直链发起无 Cookie、无认证的 GET，跟随 CDN 跳转，最终 HTTP 200，所有附件的下载字节数、SHA-256 均与 GitHub 一致。
6. v1.5 起验收要求 `signature_verified=true`，Actions 摘要中 `Public Ed25519 signature` 为 `PASS`。

2026-12-31 已在本机实测 v1.3.2-beta 和 v1.3.3-beta 匿名下载成功。遇到登录跳转、缺件或校验失败，按本次实际响应排查。若远端上传停滞，先确认同标签任务已结束，再用已登录的 Gitee 发行版编辑页补传已核验原件中缺失的附件。保存后重跑该标签的 `verify` 和工作流，保留下载结果。
