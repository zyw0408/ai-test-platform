---
name: mtest-forgejo-collab
description: 接入 mtest Forgejo（https://git.mtest.andrue.asia）协同开发：凭据装载、三段验证、命名空间分支 PR、issue 回写、个人仓自管。已在 Windows + DSH 沙箱实测适配（含 schannel、credential helper、0600 闸门的等价替代方案）。
---

# mtest Forgejo 协同开发（Windows 实测适配版）

原包：`mtest-forgejo-collab v2.0.0`（author: Andrue / Hermes Agent，MIT）。
本文件为该 skill 在本工作区（Windows + DSH 沙箱）落地的**实测修正版**：原包 `platforms: [linux, macos]`，
其 §1 的 `stat = 600` 闸门与 §3.1 的 `git credential approve` 在 Windows 上**实测失效**，此处给出等价实现。

- 实例：`https://git.mtest.andrue.asia`（Forgejo `15.0.11+gitea-1.22.0`）
- 授权范围：`mtest` 组织内仓库协作 + 个人名下仓库自行独立管理
- 令牌 scope（实测）：`write:issue` / `write:repository` / `write:user`

---

## 一、凭据装载（Windows 等价实现）★

**唯一落点**：`D:\AI接入测试平台\.secrets\forgejo.env`（已在 `.gitignore` 中隔离，勿移出勿提交）。

原包的 0600 权限闸门在 Windows 上不可用 —— 实测 `stat.S_IMODE(p.stat().st_mode)` 恒返回 `0o666`，
`os.chmod(0o600)` 后仍读回 `0o666`，闸门会把合法凭据与 0644 一并拒答（fail-closed 到不可用）。
**替代方案**：私有目录 `.secrets/` + `.gitignore` 第 36 行 `.secrets/` 隔离 + 不打印值。

```powershell
# 标准入口：装载 + 三段验证一步到位（不回显令牌）
python .agents\skills\mtest-forgejo-collab\scripts\forgejo_api.py verify
# 期望末行 VERIFY=PASS，首行形如 CREDS=ready user=zhangyaowen token=***ec99
```

环境变量 `FORGEJO_TOKEN` / `FORGEJO_USER` / `FORGEJO_URL` 若已设则优先级高于文件。

### 输出纪律（不可放宽）
- 只允许输出「变量名 + 掩码后 4 位」。
- 禁止 `cat` / `head` / `grep` 打印含值行；禁止 `printenv` / `env` / `export -p`；禁止 `set -x`。
- 令牌不得进：命令行 argv、`.git/config`、remote URL、日志、报告、issue/PR 正文、聊天、子进程参数。

---

## 二、接入三段验证

```powershell
python .agents\skills\mtest-forgejo-collab\scripts\forgejo_api.py verify
```

| 段 | 请求 | 实测期望 |
|---|---|---|
| ① 实例可达（匿名） | `GET /api/v1/version` | 200 `{"version":"15.0.11+gitea-1.22.0"}` |
| ② 令牌有效且身份一致 | `GET /api/v1/user` | 200，`login` == `$FORGEJO_USER`（= zhangyaowen, id=16） |
| ③ 组织仓写权限 | `GET /repos/mtest/<repo>/collaborators/$FORGEJO_USER/permission` | 200 `{"permission":"write"}` |

判据与处置：

| 观测 | 含义 | 动作 |
|---|---|---|
| ① 非 200 | 出网 / DNS / 实例挂了 | 停，报管理员，别重试成瘾 |
| ② 401 | 令牌无效、被吊销、或少了 `token ` 前缀 | 停，换令牌 |
| ② 200 但 login 不符 | 拿错令牌（拿到别人的） | 停，报管理员 |
| ③ 404 | 私有仓未带凭据，或仓确实不存在 | 先确认凭据再定性 |
| ③ permission 非 write | scope 不足 | 停，报管理员 |

> 实测补充：三种官方认证方式在本实例**完全等价**——`Authorization: token <T>` / `Authorization: Bearer <T>` / HTTP Basic 均返回 200。
> 篡改令牌返回 `401 {"message":"access token does not exist [sha: ...]"}`。

---

## 三、Windows 网络通道：为什么不能用 pwsh / curl ★

实测本机 PowerShell `Invoke-WebRequest` 与 `curl.exe` 走 schannel **全部失败**：

```
schannel: AcquireCredentialsHandle failed: SEC_E_NO_CREDENTIALS (0x8009030E)   # HTTP=000
```

**唯一可用通道是 python `urllib` + `certifi`**：

```python
import ssl, urllib.request, certifi
ctx = ssl.create_default_context(cafile=certifi.where())
```

本 skill 的 `scripts/forgejo_api.py` 已内置该通道，无需另行处理。**不要改用 IWR/curl 试错**。

---

## 四、git 端到端：extraHeader 注入（Windows 唯一可行路径）★

原包 §3.1 的 `git credential approve` + `store --file` 在本机**不可用**：

```
D:\Git\usr\bin\sh.exe: *** fatal error - couldn't create signal pipe, Win32 error 5
```

（Git Bash 在 DSH 沙箱内无法 fork，`store` helper 与自定义 `.bat` helper 全部失效。）

**等价实现**（`scripts/git_with_creds.ps1` 已封装）：令牌经 `GIT_CONFIG_*` 环境变量走 `http.extraHeader`，
不进 argv、不进 `.git/config`、不进 remote URL。

```powershell
$S = ".agents\skills\mtest-forgejo-collab\scripts"
pwsh -File "$S\git_with_creds.ps1" -Command "clone https://git.mtest.andrue.asia/mtest/<repo>.git <dir>"
pwsh -File "$S\git_with_creds.ps1" -WorkDir <dir> -Command "checkout -b zhangyaowen/<topic> origin/main"
pwsh -File "$S\git_with_creds.ps1" -WorkDir <dir> -Command "push -u origin zhangyaowen/<topic>"
```

脚本内部注入的三项配置（本机环境陷阱，缺一不可）：

| 变量 | 值 | 原因 |
|---|---|---|
| `http.sslBackend` | `openssl` | 全局 gitconfig 写死 `schannel`，同样报 SEC_E_NO_CREDENTIALS |
| `http.proxy` | 空 | 全局 `file:.git/config` 有死代理 `http://127.0.0.1:7890` |
| `http.extraHeader` | `Authorization: token <T>` | 唯一不让令牌落盘的认证方式 |

另加 `GIT_SSL_CAINFO=<certifi cacert.pem>` 与 `GIT_TERMINAL_PROMPT=0`。脚本退出时清除含令牌的环境变量。

### 提交身份
`git_with_creds.ps1` 已自动设 `GIT_AUTHOR_*` / `GIT_COMMITTER_*` 为 `$FORGEJO_USER`，无需另配
（缺了会 `Author identity unknown` exit 128）。

> ⚠️ **实测坑（git 基本功能回归发现）**：本机**全局 `user.name` / `user.email` 均为空**。
> 任何**绕过包装器**直接执行的 `git` 写操作都会因身份缺失失败，且报错文案不同：
>
> | 操作 | 直接执行 | 原因 |
> |---|---|---|
> | `git commit` | `Author identity unknown` exit 128 | 缺 Author |
> | `git tag -a`（附注标签） | **`Committer identity unknown`** exit 128 | 附注标签要 Committer，与 commit 报的不是同一个 |
> | `git tag <name>`（轻量标签） | 正常 exit 0 | 不写 tagger 对象，无需身份 |
>
> **结论**：`commit` / `tag -a` / `merge` 等写操作一律走 `git_with_creds.ps1`；只读操作
> （`status` / `log` / `diff` / `show` / `branch -r` / `tag` 列表 / `rev-parse`）可直接 `git`。
> 轻量标签无需身份，但为统一口径仍建议走包装器。


---

## 五、日常操作（全部走脚本，不手拼 curl）

```powershell
$S = ".agents\skills\mtest-forgejo-collab\scripts\forgejo_api.py"

python $S whoami                       # 身份与 id
python $S scopes                       # 令牌 scope 逐项
python $S repos                        # 个人仓列表 + X-Total-Count
python $S branches mtest/<repo>        # 分支列表
python $S issues   mtest/<repo>        # issue 列表
python $S pulls    mtest/<repo>        # PR 列表
python $S get /repos/mtest/<repo>      # 任意 GET 直通

# PR（head 必须是自己的命名空间分支，base 主干）
python $S pr-create mtest/<repo> --head zhangyaowen/<topic> --base main --title "..." --body "..."

# issue 回写
python $S issue-create mtest/<repo> --title "..." --body "..."

# 个人仓自管（无需管理员）
python $S repo-create <name>           # 201
python $S repo-delete <name>           # 204，脚本自动回读验证 404
```

PR 完成判据：`GET /repos/{owner}/{repo}/pulls/{n}` 的 `head.sha` == 本地 `git rev-parse HEAD`。
作者 ≠ 批准者，自己不要合自己的 PR。

---

## 六、实测偏差与能力边界（必读）★

原包个别表述与本实例实测不符，按实测为准：

| # | 原包表述 | 实测结果 | 影响 |
|---|---|---|---|
| 1 | 列组织仓 `GET /orgs/{org}/repos` 可用 | **403**，缺 `read:organization` scope | 组织仓列表**不可用**；改用 `GET /repos/{owner}/{repo}` 逐个取 |
| 2 | 组织仓内 `POST /contents` 可写 | **403** `user cannot commit to repo [user: zhangyaowen]` | 组织仓**不能**用 API 直写文件，必须走 git push 分支 + PR |
| 3 | 红线 5：非规范 owner 路径 301 会把 POST 降级 GET | `/repos/Mtest/...`、`/repos/MTEST/...`、尾斜杠**均直接 200，无 301** | 本实例无此观测；但规范 owner 仍强制遵守（跨实例迁移时成立） |
| 4 | 发令牌端点用令牌调回 401 `auth method not allowed` | 返回 **422** `{"message":"[Name]: Required"}`（先过认证到参数校验） | 该端点为管理员动作，协作令牌仍做不了，结论不变 |
| 5 | `platforms: [linux, macos]` | Windows 已适配（本文件） | §1/§3.1 已替换为等价实现 |
| 6 | `selfcheck.py` 期望 8/8 PASS | 本机 **5/8 FAIL**（bash 不可 fork + 临时目录 PermissionError） | 属环境不适配，非包损坏；内容类 5 项全 PASS |

组织仓**写能力实测边界**：`pulls` / `issues` / `branches` 权限通过（未触发 403 闸），仅 `contents` 被拒。

---

## 七、红线（不可逾越）

1. 令牌只在 `.secrets/forgejo.env`；出现第二处（git、共享盘、聊天、issue、日志）即视为泄漏 → 吊销轮换。
2. 只推 `$FORGEJO_USER/*` 分支；**不直推 `main`** —— 本实例部分组织仓 `main` 未受保护，直推会真落主线且不可自动回滚。
3. 推送探针只用自己的命名空间分支，验完 `git push origin --delete` 或删仓。
4. 管理员动作（建组织、改他人账号、改分支保护、发令牌）一律上报，不自助：协作 scope 不含 `write:organization` / `write:admin`。
5. API base 一律用规范 owner `mtest/`（本轮虽未观测到 301，仍作为强制纪律）。
6. 令牌用途不越界：只用于本实例协作，不挪作压测、探针、换站点。

---

## 八、端点速查

`/api/v1` 前缀，认证头 `Authorization: token <令牌>`，机器可读 `https://git.mtest.andrue.asia/swagger.v1.json`
（实测 314 条 path，`basePath: /api/v1`，`securityDefinitions: AuthorizationHeaderToken / BasicAuth / SudoHeader / SudoParam / TOTPHeader`）。

| 动作 | 方法 + 路径 | 实测 |
|---|---|---|
| 版本 / 自查 | `GET /version` · `GET /user` | 200 / 200（匿名 401） |
| 列组织仓 | `GET /orgs/{org}/repos` | **403 缺 scope** |
| 个人仓列表 | `GET /user/repos?limit=&page=` | 200，带 `Link` + `X-Total-Count` |
| 个人仓增删改 | `POST /user/repos` · `GET/PATCH/DELETE /repos/{owner}/{repo}` | 201 / 200 / 200 / 204（删后 404） |
| 查权限 | `GET /repos/{owner}/{repo}/collaborators/{user}/permission` | 200 `{"permission":"write"}` |
| 分支 | `GET/POST/DELETE /repos/{owner}/{repo}/branches` | 200 / 201 / 204 |
| 文件内容 | `GET/POST/PUT /repos/{owner}/{repo}/contents/{path}` | 个人仓可写；**组织仓 403** |
| PR | `GET/POST /repos/{owner}/{repo}/pulls` | 200 / 201 |
| issue | `GET/POST /repos/{owner}/{repo}/issues` | 200 / 201 |
| 列令牌（`sha1` 恒空） | `GET /users/{user}/tokens` | 200，含 scopes |

分页上限：`GET /settings/api` → `max_response_items: 50`、`default_paging_num: 30`、`default_max_blob_size: 10485760`。

---

## 九、本工作区落地清单

| 项目 | 位置 |
|---|---|
| 凭据 | `.secrets/forgejo.env`（`.gitignore` 已隔离） |
| API 客户端 | `scripts/forgejo_api.py`（12 个子命令，含 verify） |
| git 凭据注入 | `scripts/git_with_creds.ps1` |
| 原始接入包存档 | `_forgejo_kit/`（含 SHA256SUMS.txt，五项校验全 MATCH） |

> ⚠️ **安全提示**：接入包原地址 `https://cp.andrue.asia/y/ctn2y4okvx7q/identity.env` 实测**匿名可下载**
> （HTTP=200，含令牌真值），同目录匿名列举亦 200。这与 README「仅 Andrue 账号可读，匿名 403」自述矛盾。
> 建议令牌所有者本人核实并吊销轮换该令牌。`tar.gz` 已确认不含 `identity.env`，可安全转发。
