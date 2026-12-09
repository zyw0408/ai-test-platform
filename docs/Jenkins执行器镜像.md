---
title: Jenkins 执行器镜像（python3 / git-lfs）
tags: [jenkins, ci, 准入, 环境]
updated: 2026-12-09
---

# Jenkins 执行器镜像

## 1. 现象（2026-12-09 实测）

| 构建 | 结果 | 报错 |
| :--- | :--- | :--- |
| #23（2026-12-05） | SUCCESS | 解释器 `python`，3 条 dry-run 全 PASS |
| #24 | FAILURE | `script.sh.copy: 4: python3: not found` |
| #25 | FAILURE | 同上，rc 127，门禁 0/1 = 0.0% |
| #26 | FAILURE | 加了候选探测仍 `python3: not found` |
| #27 / #28 | FAILURE | 0-Plan 打印环境后确认：**容器里没有任何 Python** |

0-Plan 实测环境（build #28）：

```
运行环境 : Linux 6.1.0-33-amd64 x86_64
uid=1000  docker=none  python3=none  python=none  pip3=none
apt-get=/usr/bin/apt-get   sudo=none
```

结论：老镜像（2026-12-05 前）里 `python` 是有的；现在的控制器镜像换过，**没有 Python**，
而执行用户是非 root（uid=1000）且没有 sudo、没有 docker CLI —— 流水线内部**无法自救**，
只能在镜像层解决。

## 2. 需要什么

| 依赖 | 版本 | 说明 |
| :--- | :--- | :--- |
| python3 | ≥ 3.9 | `admission_suite/`、`ci/` 下脚本**只用标准库**（json / urllib / threading），无需 numpy/pandas |
| git-lfs | ≥ 3.0 | 仓库里有 LFS 指针文件，checkout 需要 |
| git | ≥ 2.30 | 现有 2.47.3，够用 |

不需要：docker CLI、sudo、pip 包（模板里装 pip3 只是留给以后可能加的依赖）。

## 3. 怎么做

仓库里已经放了 `ci/docker/Dockerfile.jenkins`，在 Jenkins 主机上：

```bash
# 1) 构建（tag 按现场命名习惯改）
docker build -t ai-test-platform-jenkins:py311 -f ci/docker/Dockerfile.jenkins .

# 2) 确认 JENKINS_HOME 卷名（务必挂回原卷，否则凭据/任务/构建历史全丢）
docker inspect <当前 jenkins 容器> --format '{{range .Mounts}}{{.Type}} {{.Name}} -> {{.Destination}}{{"\n"}}{{end}}'

# 3) 重建容器（端口/挂载/网络照抄原容器）
docker stop <当前 jenkins 容器>
docker rename <当前 jenkins 容器> jenkins-old
docker run -d --name jenkins -p 8080:8080 -p 50000:50000 \
  -v <原卷名>:/var/jenkins_home ai-test-platform-jenkins:py311
```

回退：`docker rm -f jenkins && docker rename jenkins-old jenkins && docker start jenkins`。

## 4. 验收

镜像起来后，任意一次流水线构建的 `0-Plan 节点计划` 里应看到：

```
├─ 解释器      : python3
├─ 运行环境    : Linux ... x86_64
uid=1000 docker=none python3=/usr/bin/python3 python=/usr/local/bin/python python3 ...
```

然后先跑 `DRY_RUN=true + G09` 验自检，再跑 `G14`（思考开关 45 条用例）。
若解释器装在非标准路径，不用改代码 —— 直接用参数 `PYTHON_PATH=/opt/xxx/bin/python3` 指定。

## 5. 备用路径

- **Windows agent**：`agent node` / `sss` 两个节点当前 offline（`sss` 报 Connection was broken）。
  它们上线后，Jenkinsfile 已有的 `bat` 分支可直接跑，不依赖本镜像。
- **PYTHON_PATH 参数**：临时指向任意可执行解释器（例如挂载进来的自带 Python）。

## 相关

- 流水线：`Jenkinsfile`（`pyExe()`、`0-Plan 节点计划`、`runGroup` 的 `m01` 分支）
- 分组表：`ci/test_groups.json`（G14 = 思考开关 45 条）
- 模块脚本：`admission_suite/m01_thinking_switch.py`
