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

工作流文件：[`.github/workflows/sync-gitee-release.yml`](../.github/workflows/sync-gitee-release.yml)  
核心实现脚本：[`scripts/release_dual_platform.py`](../scripts/release_dual_platform.py)（纯 Python 3.10+ 标准库，使用 Gitee 官方 OpenAPI v5：`POST/PATCH /v5/repos/{owner}/{repo}/releases` 与 `POST/GET/DELETE /v5/repos/{owner}/{repo}/releases/{release_id}/attach_files`）。

### 3.1 自动触发流程

每当在 GitHub 发布（`published`）或编辑（`edited`）一个正式/测试 Release 时，GitHub Actions 会自动执行：
1. 完整检出仓库历史与全部标签（`fetch-depth: 0`）。
2. 从 GitHub Release 读取元数据（`tag_name`、`name`、`body`、`prerelease`、`target_commitish`）并下载对应 `.zip` 与 `.sha256` 附件。
3. 核验下载的 `.zip` 与 `.sha256` 文件及 GitHub 资产摘要（SHA-256）完全一致。
4. 通过临时 `GIT_ASKPASS`（Token 仅经环境变量传递、不入 URL/日志）以非强制方式推送 `main` 分支和目标标签到 Gitee。
5. 幂等创建或更新 Gitee Release（按 `tag_name` 查重，存在则 `PATCH` 更新，绝不重复创建）。
6. 幂等上传 `.zip` 与 `.sha256` 附件（同名且字节大小一致时跳过；大小不一致时先删旧附件再上传，绝不产生重复附件）。
7. 自动执行跨平台一致性核验（提交 SHA、版本标签、标题、预发布状态、附件字节数与认证下载 SHA-256、未登录匿名访问探针），并将汇总表写入 GitHub Actions Summary。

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

完成代码验收、更新版本号与 `CHANGELOG.md`、提交源码并打好附注标签（如 `v1.3.2-beta`）后：

### 方式 A：推荐（本地构建并发布 GitHub，由 GitHub Actions 自动同步 Gitee）

```powershell
python scripts/release_dual_platform.py publish `
  --tag v1.3.2-beta `
  --title "RHODES-NAV v1.3.2-beta ｜<版本主题>" `
  --notes-file <发布说明.md> `
  --target github
```

GitHub Release 发布成功后，`.github/workflows/sync-gitee-release.yml` 会自动触发同步至 Gitee；随后可运行验证命令确认双平台一致：

```powershell
python scripts/release_dual_platform.py verify --tag v1.3.2-beta
```

### 方式 B：本地直接双平台发布（需要当前终端临时设置 `$env:GITEE_TOKEN`）

```powershell
python scripts/release_dual_platform.py publish `
  --tag v1.3.2-beta `
  --title "RHODES-NAV v1.3.2-beta ｜<版本主题>" `
  --notes-file <发布说明.md> `
  --target both `
  --gitee-push-mode ssh
```

---

## 5. 单平台失败独立重试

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
python scripts/release_dual_platform.py verify --tag v1.3.1-beta
```

核验项目：
1. GitHub 与 Gitee 上目标 Tag 指向的 Commit SHA 完全一致。
2. Release 标题与预发布状态（`prerelease`）一致。
3. ZIP 与 `.sha256` 附件在两平台均存在、字节大小一致，且下载后的 SHA-256 校验值完全一致。
4. Gitee 仓库主页与 Release 页面支持未登录用户直接公开浏览。

> **关于 Gitee 未登录用户下载附件的平台规则**：  
> Gitee 官方对 **未登录用户** 下载大于 **1 MB** 的 Release 附件会触发登录跳转（`302 -> /login`），小于 1 MB 的文件（如 `.sha256`）通常可直接访问，但约 20 MB 的绿色便携版 `.zip` 在 Gitee 上需要登录免费 Gitee 账号后方可下载。请在 `README.md` 与发行说明中提前告知国内用户，并由 `verify` 命令如实记录匿名探测结果。
