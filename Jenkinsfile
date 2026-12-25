// ============================================================================
// AI 接入测试平台 · Jenkins 分支式流水线（v3）
// ----------------------------------------------------------------------------
// 形态：像"应用"一样的多分支图 —— 一个分组 = 图上一条从左到右的分支，
//       分支下每个用例 = 一个独立节点（stage），可单独看成功/失败、单独看日志。
//
// 怎么选：
//   ① 构建时勾选分组（G01~G11 勾选框），或勾 ALL_COMPAT 一次跑全部 30 个兼容节点；
//   ② GROUPS_EXTRA 可临时补跑某个 id（如 G09,G10）；
//   ③ PARALLEL_CASES=true 时同组用例并行展开（图是放射状），false 时组内串行（图上一条链）。
//
// 节点定义两处（改分组必须同步，不一致时 0-Plan 会打印 ⚠️）：
//   ① parameters 里每个分组一条 booleanParam（Declarative 参数块不能循环，只能静态写）
//   ② 下方 groups() 方法里的同 id 条目（执行用）
//   JSON 版镜像：ci/test_groups.json（给人看/给外部脚本读）
//
// 密钥口径不变：永不进命令行，只以环境变量注入（NEWAPI_ADMIN_KEY / API_COMPAT_KEY /
//   NEWAPI_ADMIN_ACCESS_TOKEN / K3_KEY），控制台自动打码。
// 详细口径见 docs/Jenkins-占位与凭据设计.md 与 docs/Jenkins-分支式流水线.md
// ============================================================================

pipeline {
    agent any

    options {
        timestamps()
        buildDiscarder(logRotator(numToKeepStr: '50', artifactNumToKeepStr: '20'))
        disableConcurrentBuilds()
    }

    parameters {
        // ---- ① 分组勾选框：一个分组 = 一条分支 ---------------------------------
        booleanParam(name: 'G01', defaultValue: true,
                description: '对照组 · 3 节点：control.json / control.stream / control.badreq')
        booleanParam(name: 'G02', defaultValue: false,
                description: 'Token 基础 · 7 节点：identical / ids_present / ids_stripped / maxtok1 / maxcompletion_alias / truncate_toolcall / stop')
        booleanParam(name: 'G03', defaultValue: false,
                description: 'Token 反馈 · 4 节点：feedback.short_plain / long_plain / short_tool / long_tool')
        booleanParam(name: 'G04', defaultValue: false,
                description: '参数与流式 · 3 节点：conf.seed / conf.usage_on / conf.usage_empty_opts')
        booleanParam(name: 'G05', defaultValue: false,
                description: '工具调用 · 6 节点：tool_absent / tool_auto / tool_required / tool_nonexistent / tool_empty_list / tool_parallel_off')
        booleanParam(name: 'G06', defaultValue: false,
                description: '工具结果 · 4 节点：tc.single / tc.parallel4 / tc.echo_args / tc.id_history')
        booleanParam(name: 'G07', defaultValue: false,
                description: '结构化输出 · 2 节点：conf.rf_json_object / conf.rf_json_schema')
        booleanParam(name: 'G08', defaultValue: false,
                description: '消息结构 · 1 节点：conf.two_system')
        booleanParam(name: 'G09', defaultValue: false,
                description: '离线自检 · 整组（matrix_tier_runner --self-test，不联网、不需凭据）')
        booleanParam(name: 'G10', defaultValue: false,
                description: '渠道定测 · 整组（pin_channel_suite，需 CHANNELS + PAT + SK）')
        booleanParam(name: 'G11', defaultValue: false,
                description: '全矩阵 · 整组（matrix_tier_runner 多渠道多模型，需 CHANNELS + SK）')
        booleanParam(name: 'PIN_SPLIT_CASES', defaultValue: false,
                description: 'G10 按用例拆分：每个用例一个节点（用例集与 G01~G08 的勾选一致）；关=整组一个节点')

        // ---- ② 选择与展开方式 --------------------------------------------------
        booleanParam(name: 'ALL_COMPAT', defaultValue: false,
                description: '忽略上面 8 个兼容组勾选，全部 8 组一起跑（共 30 个节点）')
        booleanParam(name: 'PARALLEL_CASES', defaultValue: false,
                description: '组内用例并行展开：true=同组用例同时跑（放射状图） false=组内串行（一条链）')
        string(name: 'GROUPS_EXTRA', defaultValue: '',
                description: '额外节点 id，逗号分隔（如 G09,G10），用于勾选框之外的临时补跑')

        // ---- ③ 业务值 ----------------------------------------------------------
        string(name: 'CHANNELS', defaultValue: '',
                description: '渠道号，逗号分隔，如 391 或 391,352；G10/G11 必填，留空该分支记 SKIP')
        string(name: 'MODELS', defaultValue: 'kimi-k3.1-pro',
                description: '模型名，逗号分隔；兼容节点取第一个，G11 全量使用')
        choice(name: 'SITE', choices: ['cn', 'global', 'video'],
                description: 'cn=国内站 | global=国外站 | video=视频站；BASE_URL 留空时按此取默认地址')

        // ---- ④ 判定口径 --------------------------------------------------------
        string(name: 'MIN_PASS_RATE', defaultValue: '90',
                description: '节点通过率门禁百分比，默认 90；低于则整条流水线 FAILURE，高于但有失败则 UNSTABLE')
        string(name: 'TIMEOUT_SEC', defaultValue: '180',
                description: '单请求超时秒数；单个节点另有 timeout 兜底（组内用例数 × 该值 + 120）')
        choice(name: 'MODEL_MATCH', choices: ['exact', 'iexact', 'normalized', 'contains', 'fuzzy', 'any'],
                description: '渠道模型名匹配模式（仅 G10 定渠道用）；写法有偏差时用 normalized / fuzzy')
        choice(name: 'STRATEGY', choices: ['compat', 'smoke', 'full'],
                description: 'smoke=L0预检+L1探活 | compat=兼容回归 | full=含L3日志闭环（G10/G11 用）')
        choice(name: 'CACHE_ONLY', choices: ['mode', 'all', 'field', 'upgrade'],
                description: 'G12 缓存写入的范围：mode=档位区分 | field=字段 | upgrade=升级 | all=全跑（耗时最长）')
        booleanParam(name: 'G13', defaultValue: false,
                description: '去重回归矩阵 · 整组（ci/run_item_matrix.py：按官方能力维度跑去重后的干净集合，出与 119 项验收同款 HTML）')
        booleanParam(name: 'G14', defaultValue: false,
                description: '思考开关 · 整组（admission_suite/m01_thinking_switch.py：45 条 × 非流式/流式，对 166 金基线做断言，报告按测试项→用例号排序）')
        string(name: 'M01_ONLY', defaultValue: '',
                description: 'G14 只跑指定用例号，逗号分隔（如 M01-C01,M01-R02）；留空=全部 45 条')
        string(name: 'M01_CHANNEL', defaultValue: '166',
                description: 'G14 钉哪个渠道（官 Key 后接 <KEY>-<渠道号>）；留空=用裸 Key 不钉渠道')
        string(name: 'M01_TIMEOUT', defaultValue: '3600',
                description: 'G14 整组超时秒数（45 条 × 2 模式 ≈ 90 请求，并发 2 约 6~8 分钟，留足余量）')
        booleanParam(name: 'G15', defaultValue: false,
                description: '上下文缓存 · 整组（admission_suite/m02_cache.py：94 条 × 块大小/行为变体/多轮/非法参数/跨协议边界/写入侧矩阵（含 8 路并发抢写），196 请求，报告按测试项→用例号排序）')
        string(name: 'M02_ONLY', defaultValue: '',
                description: 'G15 只跑指定用例号，逗号分隔（如 M02-C01,M02-C09）；留空=全部 50 条')
        string(name: 'M02_CHANNEL', defaultValue: '166',
                description: 'G15 钉哪个渠道（官 Key 后接 <KEY>-<渠道号>）；留空=用裸 Key 不钉渠道')
        string(name: 'M02_TIMEOUT', defaultValue: '2700',
                description: 'G15 整组超时秒数（82 请求，含 32k 前缀，并发 2 约 20~30 分钟）')
        string(name: 'ITEM_DIM', defaultValue: 'A9',
                description: 'G13 跑哪些官方子能力，逗号分隔：A1 思考 A2 推理强度 A4 流式 A9 缓存 B1 Chat C2 tool_choice …；留空=全部 416 项')
        choice(name: 'ITEM_KIND', choices: ['all', 'case', 'script'],
                description: 'G13 执行粒度：case=只跑能按用例号单跑的 220 项 | script=整脚本 164 项 | all=两档都跑')
        string(name: 'ITEM_LIMIT', defaultValue: '0',
                description: 'G13 最多跑多少个执行单元（0=不限；先小批量验证链路时填 5）')
        string(name: 'ITEM_TIMEOUT', defaultValue: '7200',
                description: 'G13 整组超时秒数（默认 7200；416 项全跑 ≈ 304 个单元，别用单节点那套 180s×n 口径）')

        // ---- ⑤ 凭据占位 --------------------------------------------------------
        choice(name: 'KEY_MODE', choices: ['credential', 'file', 'none'],
                description: 'SK 来源：credential=Jenkins凭据库(推荐) | file=读 env 文件 | none=用 agent 自身环境变量')
        string(name: 'CRED_ID_KEY', defaultValue: 'newapi-admin-key',
                description: 'KEY_MODE=credential 时的凭据 ID（Secret text）')
        choice(name: 'PAT_MODE', choices: ['credential', 'file', 'none'],
                description: 'PAT 来源：同上；none 时 G10 的 L0/L3 会失败，可只用兼容节点')
        string(name: 'CRED_ID_PAT', defaultValue: 'newapi-pat',
                description: 'PAT_MODE=credential 时的凭据 ID（Secret text）')
        string(name: 'ENV_FILE_PATH', defaultValue: '',
                description: 'KEY_MODE/PAT_MODE=file 时的文件路径；留空=${WORKSPACE}/测试参数和key.env')

        // ---- ⑥ 杂项 ------------------------------------------------------------
        string(name: 'BASE_URL', defaultValue: '',
                description: '网关地址；留空=按 SITE 取默认（cn=https://pinducloud.com.cn / global=https://pinducloud.cc / video=http://video.pinducloud.com.cn）')
        string(name: 'PYTHON_PATH', defaultValue: '',
                description: 'python 解释器路径；留空=unix python3 / windows python')
        booleanParam(name: 'DRY_RUN', defaultValue: false,
                description: '只打印将执行的动作、不真正发请求；也不需要凭据（用来先看分支图长什么样）')
    }

    stages {
        // ====================================================================
        stage('0-Plan 节点计划') {
            steps {
                script {
                    def sel = selectedGroups()
                    // 每轮先清空产物目录：否则上一轮的 results/status/*.txt 会混进本轮门禁与归档
                    if (isUnix()) { sh 'rm -rf results' } else { bat 'if exist results rmdir /s /q results' }
                    if (!sel) {
                        error('没有选中任何节点：勾一个分组，或勾 ALL_COMPAT，或在 GROUPS_EXTRA 填 id。')
                    }
                    def plan = plannedNodes(sel)
                    echo """
┌─ 分支（分组）: ${sel.size()} 条 / 节点（测试项）: ${plan.size()} 个
├─ 站点        : ${site()}  →  ${resolveBaseUrl()}
├─ 模型        : ${modelName() ?: '(空)'}
├─ 渠道        : ${val(params.CHANNELS) ?: '(空)'}
├─ 组内并行    : ${parallelCases()}
├─ 门禁        : 通过率 ≥ ${minPassRate()}%   单请求超时 ${timeoutSec()}s
├─ SK 来源     : ${keyMode()}    PAT 来源: ${patMode()}
├─ 解释器      : ${pyExe()}
├─ 运行环境    : ${isUnix() ? sh(returnStdout: true, script: 'uname -srm; printf "uid=%s " "$(id -u)"; for t in docker python3 python pip3 apt-get sudo; do printf "%s=%s " "$t" "$(command -v $t || echo none)"; done').trim() : "${env.OS ?: 'windows'}"}
└─ DRY_RUN     : ${isTrue(params.DRY_RUN)}
"""
                    echo '分支图预览：'
                    sel.each { g ->
                        if (g.type == 'compat') {
                            echo "  ├─ ${g.id} ${g.name}"
                            g.cases.each { cid -> echo "  │    └─ ${cid}" }
                        } else {
                            echo "  ├─ ${g.id} ${g.name}  [type=${g.type}]"
                        }
                    }
                    // 与 JSON 镜像做一致性体检（id 少一个就提示）
                    if (fileExists('ci/test_groups.json')) {
                        def json = readFile('ci/test_groups.json')
                        def missing = groups().findAll { !json.contains("\"${it.id}\"") }.collect { it.id }
                        if (missing) {
                            echo "⚠️ ci/test_groups.json 缺少分组：${missing.join(',')}（不影响执行，但镜像已漂移，请同步）"
                        }
                    }
                    writeFile file: 'results/plan.txt',
                            text: sel.collect { g -> "${g.id}\t${g.type}\t${g.name}\t${g.cases.join(',')}" }.join('\n') + '\n'
                }
            }
        }

        // ====================================================================
        stage('1-Nodes 分支执行') {
            steps {
                script {
                    def sel = selectedGroups()
                    def bindings = []
                    // DRY_RUN 不碰凭据：不想先建凭据、只想看分支图时也能跑
                    if (!isTrue(params.DRY_RUN)) {
                        if (keyMode() == 'credential') {
                            bindings << string(credentialsId: credIdKey(), variable: 'BOUND_KEY')
                        }
                        if (patMode() == 'credential') {
                            bindings << string(credentialsId: credIdPat(), variable: 'BOUND_PAT')
                        }
                    }
                    def body = {
                        withEnv(placeholderEnv() + credentialEnv()) {
                            def branches = [:]
                            sel.each { g ->
                                def gg = g
                                branches["${gg.id} ${gg.name}"] = { runGroup(gg) }
                            }
                            parallel branches
                        }
                    }
                    if (bindings) {
                        withCredentials(bindings) { body() }
                    } else {
                        body()
                    }
                }
            }
        }

        // ====================================================================
        stage('2-Gate 汇总门禁') {
            steps {
                script {
                    def sel = selectedGroups()
                    def rows = []
                    sel.each { g ->
                        nodesOf(g).each { n -> rows << [g.id, n, readNodeStatus(g.id, n)] }
                    }
                    def counted = rows.findAll { it[2] != 'SKIP' }
                    def pass = counted.count { it[2] == 'PASS' }
                    def fail = counted.size() - pass
                    def rate = counted ? (pass * 100.0 / counted.size()) : 0.0

                    def lines = ['| 分组 | 节点 | 结果 |', '| :--- | :--- | :--- |']
                    rows.each { r -> lines << "| ${r[0]} | ${r[1]} | ${r[2]} |" }
                    def report = """# 测试节点结果

- 分支数：${sel.size()}
- 节点数：${rows.size()}（SKIP ${rows.findAll { it[2] == 'SKIP' }.size()}）
- 通过：${pass}   失败：${fail}   通过率：${String.format('%.1f', rate)}%
- 门禁线：${minPassRate()}%   站点：${resolveBaseUrl()}   模型：${modelName()}

${lines.join('\n')}
"""
                    writeFile file: 'results/summary.md', text: report
                    echo report

                    def gate = "PASS=${pass} FAIL=${fail} TOTAL=${counted.size()} RATE=${String.format('%.1f', rate)} MIN=${minPassRate()}"
                    writeFile file: 'results/gate.txt', text: gate + '\n'

                    if (fail > 0 && rate < minPassRate()) {
                        currentBuild.result = 'FAILURE'
                        error("❌ 门禁未通过：${pass}/${counted.size()} = ${String.format('%.1f', rate)}% < ${minPassRate()}%")
                    } else if (fail > 0) {
                        currentBuild.result = 'UNSTABLE'
                        echo "⚠️ 有 ${fail} 个节点失败，但通过率 ${String.format('%.1f', rate)}% 达到门禁 ${minPassRate()}%"
                    } else {
                        echo "✅ 全部 ${pass} 个节点通过（通过率 100%）"
                    }
                }
            }
        }

        // ====================================================================
        stage('3-Report 归档') {
            steps {
                archiveArtifacts artifacts: 'results/**', allowEmptyArchive: true, fingerprint: true
                script {
                    if (fileExists('results/G10/index.html')) {
                        publishHTML(target: [
                            allowMissing: true, alwaysLinkToLastBuild: true, keepAll: true,
                            reportDir: 'results/G10', reportFiles: 'index.html', reportName: '渠道定测报告'
                        ])
                    }
                    if (fileExists('results/G11/matrix_report.html')) {
                        publishHTML(target: [
                            allowMissing: true, alwaysLinkToLastBuild: true, keepAll: true,
                            reportDir: 'results/G11', reportFiles: 'matrix_report.html', reportName: '矩阵分级报告'
                        ])
                    }
                    if (fileExists('results/G13/item_matrix.html')) {
                        publishHTML(target: [
                            allowMissing: true, alwaysLinkToLastBuild: true, keepAll: true,
                            reportDir: 'results/G13', reportFiles: 'item_matrix.html', reportName: '去重回归矩阵'
                        ])
                    }
                    if (fileExists('results/G14/m01_thinking.html')) {
                        publishHTML(target: [
                            allowMissing: true, alwaysLinkToLastBuild: true, keepAll: true,
                            reportDir: 'results/G14', reportFiles: 'm01_thinking.html', reportName: '模块01 思考开关'
                        ])
                    }
                    if (fileExists('results/G15/m02_cache.html')) {
                        publishHTML(target: [
                            allowMissing: true, alwaysLinkToLastBuild: true, keepAll: true,
                            reportDir: 'results/G15', reportFiles: 'm02_cache.html', reportName: '模块02 上下文缓存'
                        ])
                    }
                    // 模块 01+02 合并页：明细折叠，写入侧收成三协议矩阵；两份回执都在才出
                    def m01r = 'results/G14/m01/m01_thinking_result.json'
                    def m02r = 'results/G15/m02/m02_cache_result.json'
                    if (fileExists(m01r) && fileExists(m02r)) {
                        runCapture("\"${pyExe()}\" ci/render_modules_html.py --m01 \"${m01r}\" " +
                                   "--m02 \"${m02r}\" --m02-spec ci/cases/m02_cache.json " +
                                   "-o \"results/modules_0102.html\"",
                                   'results/modules_0102.log')
                        publishHTML(target: [
                            allowMissing: true, alwaysLinkToLastBuild: true, keepAll: true,
                            reportDir: 'results', reportFiles: 'modules_0102.html',
                            reportName: '模块01+02 接入验收'
                        ])
                    }
                }
            }
        }
    }

    post {
        always {
            script {
                def gate = fileExists('results/gate.txt') ? readFile('results/gate.txt').trim() : 'n/a'
                echo "构建结束：${gate} 结果=${currentBuild.currentResult}"
            }
        }
        failure {
            echo '❌ 失败。排查：① 看红节点的日志（每个节点独立日志在 results/<分组>/<节点>.log）② 凭据是否取到（0-Plan 打印了 SK/PAT 来源）③ 门禁线是否设太高。'
        }
    }
}

// ============================ 节点定义（改分组改这里）========================

def groups() {
    return [
        [id: 'G01', name: '对照组 · 3 节点', type: 'compat',
         cases: ['control.json', 'control.stream', 'control.badreq']],
        [id: 'G02', name: 'Token 基础 · 7 节点', type: 'compat',
         cases: ['tokens.identical', 'tokens.ids_present', 'tokens.ids_stripped', 'tokens.maxtok1',
                 'tokens.maxcompletion_alias', 'tokens.truncate_toolcall', 'tokens.stop']],
        [id: 'G03', name: 'Token 反馈 · 4 节点', type: 'compat',
         cases: ['tokens.feedback.short_plain', 'tokens.feedback.long_plain',
                 'tokens.feedback.short_tool', 'tokens.feedback.long_tool']],
        [id: 'G04', name: '参数与流式 · 3 节点', type: 'compat',
         cases: ['conf.seed', 'conf.usage_on', 'conf.usage_empty_opts']],
        [id: 'G05', name: '工具调用 · 6 节点', type: 'compat',
         cases: ['conf.tool_absent', 'conf.tool_auto', 'conf.tool_required',
                 'conf.tool_nonexistent', 'conf.tool_empty_list', 'conf.tool_parallel_off']],
        [id: 'G06', name: '工具结果 · 4 节点', type: 'compat',
         cases: ['tc.single', 'tc.parallel4', 'tc.echo_args', 'tc.id_history']],
        [id: 'G07', name: '结构化输出 · 2 节点', type: 'compat',
         cases: ['conf.rf_json_object', 'conf.rf_json_schema']],
        [id: 'G08', name: '消息结构 · 1 节点', type: 'compat',
         cases: ['conf.two_system']],
        [id: 'G09', name: '离线自检 · 整组', type: 'self-test', cases: []],
        [id: 'G10', name: '渠道定测 · 整组', type: 'pin', cases: []],
        [id: 'G11', name: '全矩阵 · 整组', type: 'matrix', cases: []],
        [id: 'G12', name: '缓存写入 · 整组', type: 'cache', cases: []],
        [id: 'G13', name: '去重回归矩阵 · 整组', type: 'items', cases: []],
        [id: 'G14', name: '思考开关 · 整组', type: 'm01', cases: []],
        [id: 'G15', name: '上下文缓存 · 整组', type: 'm02', cases: []]
    ]
}

// ============================ 节点执行 ======================================

def selectedGroups() {
    def all = groups()
    def extra = val(params.GROUPS_EXTRA).split(',').collect { it.trim().toUpperCase() }.findAll { it }
    def allCompat = isTrue(params.ALL_COMPAT)
    def sel = all.findAll { g ->
        if (extra.contains(g.id)) { return true }
        if (allCompat && g.type == 'compat') { return true }
        return isTrue(params[g.id])
    }
    if (!sel) {
        // 第一次跑（Jenkins 还没解析出新参数）或全没勾时，退到最小的一组，别让链路断在参数上
        echo 'ℹ️ 未勾选任何分组（或 Jenkins 尚未解析出 G01~G11 参数），默认先跑 G01 对照组 3 个节点。'
        sel = all.findAll { it.type == 'compat' }.take(1)
    }
    return sel
}

def plannedNodes(List sel) {
    def out = []
    sel.each { g ->
        if (g.type == 'compat') { g.cases.each { cid -> out << [g.id, cid] } }
        else { out << [g.id, g.type] }
    }
    return out
}

// 一组分支并行跑，但同时最多 4 个：小内存机器上 30 个进程齐开会把机器打满
def runBranches(Map branches) {
    def cap = 4
    def items = branches.entrySet().toList()
    for (int i = 0; i < items.size(); i += cap) {
        def chunk = [:]
        items.subList(i, Math.min(i + cap, items.size())).each { e -> chunk[e.key] = e.value }
        parallel chunk
    }
}

// 一个分组 = 一条分支；分支里每个用例 = 一个节点
def runGroup(Map g) {
    stage(g.name) {
        timeout(time: groupTimeoutSec(g), unit: 'SECONDS') {
            if (g.type == 'compat') {
                if (parallelCases()) {
                    def branches = [:]
                    g.cases.each { cid ->
                        def c = cid
                        branches[c] = { runCompatNode(g, c) }
                    }
                    runBranches(branches)
                } else {
                    g.cases.each { cid -> runCompatNode(g, cid) }
                }
            } else {
                runGroupNode(g)
            }
        }
    }
}

// 兼容性单例节点
def runCompatNode(Map g, String cid) {
    stage(cid) {
        def outDir = "results/${g.id}/${cid}"
        def cmd = "\"${pyExe()}\" compatibility_suite/api_compat_probe.py"
        cmd += " --url \"${resolveBaseUrl()}\""
        cmd += " --model \"${modelName()}\""
        cmd += " --case \"${cid}\""
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --out \"${outDir}\""
        if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
        def rc = runCapture(cmd, "results/${g.id}/${cid}.log")
        recordStatus(g.id, cid, rc)
    }
}

// 非 compat 的整组节点（self-test / pin / matrix）
def runGroupNode(Map g) {
    def outDir = "results/${g.id}"
    String cmd = null
    if (g.type == 'self-test') {
        cmd = "\"${pyExe()}\" matrix_tier_runner.py --self-test --out-dir \"${outDir}\""
    } else if (g.type == 'pin') {
        if (!val(params.CHANNELS)) {
            echo "⏭️ ${g.id} 跳过：G10 渠道定测需要 CHANNELS（渠道号）"
            recordStatusRaw(g.id, g.type, 'SKIP', 0)
            return
        }
        // 按用例拆分：每个用例一个节点，用例集与勾选的兼容组一致
        if (isTrue(params.PIN_SPLIT_CASES)) {
            def cases = pinCases()
            echo "🔀 ${g.id} 按用例拆分：渠道 ${val(params.CHANNELS)} × ${cases.size()} 个用例 = ${cases.size()} 个节点"
            if (parallelCases()) {
                def branches = [:]
                cases.each { cid -> branches[cid] = { runPinCaseNode(g, cid) } }
                runBranches(branches)
            } else {
                cases.each { cid -> runPinCaseNode(g, cid) }
            }
            return
        }
        cmd = "\"${pyExe()}\" pin_channel_suite.py -c \"${val(params.CHANNELS)}\""
        if (val(params.MODELS)) { cmd += " -m \"${val(params.MODELS)}\"" }
        cmd += " --strategy ${strategy()}"
        cmd += " --base-url \"${resolveBaseUrl()}\""
        cmd += " --min-pass-rate ${minPassRate()}"
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --model-match ${val(params.MODEL_MATCH) ?: 'exact'}"
        cmd += " --out-dir \"${outDir}\""
        if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
    } else if (g.type == 'matrix') {
        if (!val(params.CHANNELS)) {
            echo "⏭️ ${g.id} 跳过：G11 全矩阵需要 CHANNELS（渠道号）"
            recordStatusRaw(g.id, g.type, 'SKIP', 0)
            return
        }
        cmd = "\"${pyExe()}\" matrix_tier_runner.py"
        cmd += " --channels \"${val(params.CHANNELS)}\""
        cmd += " --models \"${val(params.MODELS) ?: 'kimi-k3'}\""
        cmd += " --strategy ${strategy()}"
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --min-pass-rate ${minPassRate()}"
        cmd += " --out-dir \"${outDir}\" --fail-on-error"
    } else if (g.type == 'cache') {
        if (!val(params.CHANNELS)) {
            echo "⏭️ ${g.id} 跳过：G12 缓存写入需要 CHANNELS（渠道号）"
            recordStatusRaw(g.id, g.type, 'SKIP', 0)
            return
        }
        def chans = val(params.CHANNELS).split(',').collect { it.trim() }.findAll { it }.join(' ')
        cmd = "\"${pyExe()}\" scripts/pindu_cache_write_test.py --channels ${chans}"
        cmd += " --only ${val(params.CACHE_ONLY) ?: 'mode'}"
        cmd += " --gateway \"${resolveBaseUrl()}\""
        if (val(params.MODELS)) { cmd += " --model \"${val(params.MODELS)}\"" }
        if (isTrue(params.DRY_RUN)) { cmd += ' --self-test' } else { cmd += ' --workers 8' }
    } else if (g.type == 'items') {
        // 去重回归矩阵：跑 ci/item_matrix.json 里的干净集合，回执 + HTML 都落在 results/G13
        cmd = "\"${pyExe()}\" ci/run_item_matrix.py"
        cmd += " --url \"${resolveBaseUrl()}\""
        cmd += " --model \"${modelName() ?: 'kimi-k3.1-pro'}\""
        if (val(params.CHANNELS)) { cmd += " --channel \"${val(params.CHANNELS).split(',')[0].trim()}\"" }
        if (val(params.ITEM_DIM)) { cmd += " --dim \"${val(params.ITEM_DIM)}\"" }
        if (val(params.ITEM_KIND) && val(params.ITEM_KIND) != 'all') { cmd += " --kind ${val(params.ITEM_KIND)}" }
        if (val(params.ITEM_LIMIT) && val(params.ITEM_LIMIT) != '0') { cmd += " --limit ${val(params.ITEM_LIMIT)}" }
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --out-dir \"${outDir}\""
        cmd += " --out \"${outDir}/item_matrix.json\""
        if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
    } else if (g.type == 'm01') {
        // 思考开关：45 条 × 非流式/流式，对 166 金基线做签名断言；报告按「测试项 → 用例号」排序
        cmd = "\"${pyExe()}\" admission_suite/m01_thinking_switch.py"
        cmd += " --url \"${apiBaseUrl()}\""
        cmd += " --model \"${modelName() ?: 'kimi-k3.1-pro'}\""
        cmd += " --concurrency 2"
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --max-tokens 2048 --think-budget 1024"
        cmd += " --baseline ci/baselines/m01_channel166_kimi-k3.1-pro.json"
        cmd += " --out \"${outDir}/m01_thinking_result.json\""
        if (val(params.M01_ONLY)) { cmd += " --only \"${val(params.M01_ONLY)}\"" }
        if (val(params.M01_CHANNEL)) { cmd += " --channel ${val(params.M01_CHANNEL)}" }
        if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
        def rcM01 = runCapture(cmd, "results/${g.id}/m01_thinking.log")
        // 报告：即使有用例 FAIL 也要出（失败恰恰是最需要看的），所以单独一步、不串在 && 里
        if (fileExists("${outDir}/m01_thinking_result.json")) {
            def rcmd = "\"${pyExe()}\" ci/render_m01_report.py"
            rcmd += " --result \"${outDir}/m01_thinking_result.json\""
            rcmd += " --baseline ci/baselines/m01_channel166_kimi-k3.1-pro.json"
            rcmd += " --out \"${outDir}/m01_thinking.html\""
            runCapture(rcmd, "results/${g.id}/report.log")
        }
        recordStatusRaw(g.id, g.type, rcM01 == 0 ? 'PASS' : 'FAIL', rcM01)
        return
    } else if (g.type == 'm02') {
        // 上下文缓存：50 条 × 82 请求，对官方口径（mode=implicit / ttl=5m|1h / breakpoint 未实现）做断言
        cmd = "\"${pyExe()}\" admission_suite/m02_cache.py"
        cmd += " --url \"${apiBaseUrl()}\""
        cmd += " --model \"${modelName() ?: 'kimi-k3.1-pro'}\""
        cmd += " --concurrency 2"
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --max-tokens 1024"
        cmd += " --out \"${outDir}/m02_cache_result.json\""
        if (val(params.M02_ONLY)) { cmd += " --only \"${val(params.M02_ONLY)}\"" }
        if (val(params.M02_CHANNEL)) { cmd += " --channel ${val(params.M02_CHANNEL)}" }
        if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
        def rcM02 = runCapture(cmd, "results/${g.id}/m02_cache.log")
        if (fileExists("${outDir}/m02_cache_result.json")) {
            def rcmd = "\"${pyExe()}\" ci/render_m02_report.py"
            rcmd += " --spec ci/cases/m02_cache.json"
            rcmd += " --result \"${outDir}/m02_cache_result.json\""
            rcmd += " --out \"${outDir}/m02_cache.html\""
            runCapture(rcmd, "results/${g.id}/report.log")
        }
        recordStatusRaw(g.id, g.type, rcM02 == 0 ? 'PASS' : 'FAIL', rcM02)
        return
    } else {
        echo "⏭️ 未知节点类型 ${g.type}，跳过 ${g.id}"
        recordStatusRaw(g.id, g.type, 'SKIP', 0)
        return
    }

    def rc = runCapture(cmd, "results/${g.id}/${g.type}.log")
    recordStatusRaw(g.id, g.type, rc == 0 ? 'PASS' : 'FAIL', rc)
}

def groupTimeoutSec(Map g) {
    if (g.type == 'items') { return (val(params.ITEM_TIMEOUT) ?: '7200') as int }
    if (g.type == 'm01') { return (val(params.M01_TIMEOUT) ?: '3600') as int }
    if (g.type == 'm02') { return (val(params.M02_TIMEOUT) ?: '2700') as int }
    int n = (g.type == 'compat') ? Math.max(1, g.cases.size()) : 1
    return timeoutSec() * n + 120
}

// G10 按用例拆分时的用例集：取自已勾选的兼容组；一个都没勾则取第一组
// 一个分组实际展开的节点名列表（门禁与预览共用同一口径）
def nodesOf(Map g) {
    if (g.type == 'compat') { return g.cases }
    if (g.type == 'pin' && isTrue(params.PIN_SPLIT_CASES)) { return pinCases() }
    return [g.type]
}

def pinCases() {
    def sel = selectedGroups().findAll { it.type == 'compat' }
    if (sel.isEmpty()) { sel = [groups().find { it.type == 'compat' }] }
    def out = []
    sel.each { s -> s.cases.each { cid -> if (!out.contains(cid)) { out.add(cid) } } }
    return out
}

// 单用例 × 单渠道：L0 预检 + L1 探活 + L2 该用例（跳过 L3 日志闭环，省时间）
def runPinCaseNode(Map g, String cid) {
    stage(cid) {
        def outDir = "results/${g.id}/${cid.replace('-', '_').replace('.', '_')}"
        echo "${g.id} / ${cid} · 渠道=${val(params.CHANNELS)} 模型=${modelName()}"
        String cmd = "\"${pyExe()}\" pin_channel_suite.py -c \"${val(params.CHANNELS)}\""
        if (val(params.MODELS)) { cmd += " -m \"${val(params.MODELS)}\"" }
        cmd += " --cases ${cid}"
        cmd += " --strategy compat"
        cmd += " --base-url \"${resolveBaseUrl()}\""
        cmd += " --min-pass-rate ${minPassRate()}"
        cmd += " --timeout ${timeoutSec()}"
        cmd += " --model-match ${val(params.MODEL_MATCH) ?: 'exact'}"
        cmd += " --out-dir \"${outDir}\""
        if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
        def rc = runCapture(cmd, "${outDir}/pin.log")
        recordStatus(g.id, cid, rc)
    }
}

// 执行并把输出落到独立日志；返回退出码（失败不抛出，交给 2-Gate 统一判定）
def runCapture(String cmd, String logPath) {
    def dir = logPath.contains('/') ? logPath.substring(0, logPath.lastIndexOf('/')) : '.'
    echo "▶ ${cmd}"
    def rc
    if (isUnix()) {
        rc = sh(returnStatus: true, script: """
set +e
mkdir -p "${dir}"
${cmd} > "${logPath}" 2>&1
RC=\$?
tail -n 40 "${logPath}"
exit \$RC
""")
    } else {
        // cmd 的 type 不认正斜杠（"results/G01/x.log" 会被当成开关），Windows 下一律换反斜杠
        def winLog = logPath.replace('/', '\\')
        def winDir = dir.replace('/', '\\')
        rc = bat(returnStatus: true, script: """
@echo off
if not exist "${winDir}" mkdir "${winDir}"
${cmd} > "${winLog}" 2>&1
set "RC=%ERRORLEVEL%"
if exist "${winLog}" type "${winLog}"
exit /b %RC%
""")
    }
    echo "◀ 退出码 ${rc}"
    return rc
}

def recordStatus(String gid, String node, int rc) {
    recordStatusRaw(gid, node, rc == 0 ? 'PASS' : 'FAIL', rc)
}

def recordStatusRaw(String gid, String node, String result, int rc) {
    writeFile file: "results/status/${gid}__${node}.txt", text: "${result} exit=${rc}\n"
}

def readNodeStatus(String gid, String node) {
    def p = "results/status/${gid}__${node}.txt"
    if (!fileExists(p)) { return 'MISSING' }
    def t = readFile(p).trim()
    return t ? t.split(' ')[0] : 'MISSING'
}

// ============================ 参数与占位层 ==================================

def site() {
    return val(params.SITE) ?: 'cn'
}

def keyMode() {
    return val(params.KEY_MODE) ?: 'none'
}

def patMode() {
    return val(params.PAT_MODE) ?: 'none'
}

def credIdKey() {
    return val(params.CRED_ID_KEY) ?: 'newapi-admin-key'
}

def credIdPat() {
    return val(params.CRED_ID_PAT) ?: 'newapi-pat'
}

def strategy() {
    return val(params.STRATEGY) ?: 'compat'
}

def minPassRate() {
    def v = val(params.MIN_PASS_RATE)
    return v ? (v as Double) : 90.0
}

def timeoutSec() {
    def v = val(params.TIMEOUT_SEC)
    return v ? (v as Integer) : 180
}

def parallelCases() {
    return isTrue(params.PARALLEL_CASES)
}

def modelName() {
    return firstItem(params.MODELS) ?: 'kimi-k3.1-pro'
}

def pyExe() {
    def p = val(params.PYTHON_PATH)
    if (p) { return p }
    if (isUnix()) {
        // agent 镜像差异很大（有的只装 python3、有的只装 python、有的在 /usr/local/bin），
        // 现场探一轮，把命中的第一个当解释器；全都没有就退回 python3 并在 0-Plan 里亮出来
        def found = sh(returnStdout: true, script: '''
JH="${JENKINS_HOME:-/var/jenkins_home}"
for c in python3 python "$JH/tools/python/bin/python3" /var/jenkins_home/tools/python/bin/python3 \
         /usr/local/bin/python3 /usr/bin/python3 /opt/conda/bin/python /opt/venv/bin/python; do
  if command -v "$c" >/dev/null 2>&1; then echo "$c"; break; fi
done''').trim()
        return found ?: 'python3'
    }
    return 'python'
}

def resolveBaseUrl() {
    def explicit = val(params.BASE_URL)
    if (explicit) { return explicit }
    switch (site()) {
        case 'global': return 'https://pinducloud.cc'
        case 'video':  return 'http://video.pinducloud.com.cn'
        default:       return 'https://pinducloud.com.cn'
    }
}

def apiBaseUrl() {
    // _common.py 的 url() 是 base + '/' + path，path 不带 v1，所以 base 必须以 /v1 结尾
    def b = resolveBaseUrl().replaceAll('/+$', '')
    return b.endsWith('/v1') ? b : b + '/v1'
}

def envFilePath() {
    def p = val(params.ENV_FILE_PATH)
    return p ? p : "${env.WORKSPACE}/测试参数和key.env"
}

// 参数 → 环境变量（脚本本来就支持这些变量名，源码零改动）
def placeholderEnv() {
    return [
        "TARGET_CHANNEL_ID=${val(params.CHANNELS)}",
        "CHANNEL_ID=${val(params.CHANNELS)}",
        "MODEL_NAME=${modelName()}",
        "MODELS=${val(params.MODELS)}",
        "STRATEGY=${strategy()}",
        "MIN_PASS_RATE=${val(params.MIN_PASS_RATE)}",
        "TEST_TIMEOUT=${timeoutSec()}",
        "MODEL_MATCH=${val(params.MODEL_MATCH) ?: 'exact'}",
        "GATEWAY_URL=${resolveBaseUrl()}",
        "PINDU_CN_BASE_URL=${resolveBaseUrl()}",
        "PYTHONIOENCODING=utf-8"
    ]
}

// 凭据 → 脚本认识的变量名（凭据变量本身只在 withCredentials 闭包内可见）
def credentialEnv() {
    def extra = []
    def k = (keyMode() == 'credential') ? val(env.BOUND_KEY)
                                        : (keyMode() == 'file' ? firstMatch(envFilePath(), ~/sk-[A-Za-z0-9_\-]{10,}/) : '')
    def p = (patMode() == 'credential') ? val(env.BOUND_PAT)
                                        : (patMode() == 'file' ? firstEnvValue(envFilePath(), ['PINDU_CN_PAT', 'NEWAPI_ADMIN_ACCESS_TOKEN', 'PINDU_PAT', 'PAT']) : '')
    if (k) {
        extra += ["NEWAPI_ADMIN_KEY=${k}", "API_COMPAT_KEY=${k}", "K3_KEY=${k}"]
    }
    if (p) {
        extra += ["NEWAPI_ADMIN_ACCESS_TOKEN=${p}"]
    }
    if (keyMode() == 'file' && !k) { echo "⚠️ ${envFilePath()} 里没找到 sk- 令牌，SK 为空。" }
    if (patMode() == 'file' && !p) { echo "⚠️ ${envFilePath()} 里没找到 PAT 字段，PAT 为空。" }
    return extra
}

// ---- 小工具 ----------------------------------------------------------------

def val(Object o) {
    return o == null ? '' : o.toString().trim()
}

def firstItem(Object o) {
    def s = val(o)
    if (!s) { return '' }
    return s.split(',')[0].trim()
}

def isTrue(Object o) {
    return val(o).toLowerCase() == 'true'
}

def firstMatch(String path, java.util.regex.Pattern p) {
    try {
        def txt = readFile(path)
        def m = txt =~ p
        if (m.find()) { return m.group() }
    } catch (e) {
        echo "读取 ${path} 失败或不存在：${e.message}"
    }
    return ''
}

def firstEnvValue(String path, List names) {
    try {
        for (line in readFile(path).split('\n')) {
            def t = line.trim()
            if (!t || t.startsWith('#')) { continue }
            def idx = t.indexOf('=')
            if (idx <= 0) { continue }
            def k = t.substring(0, idx).trim()
            def v = t.substring(idx + 1).trim().replaceAll(/^["']|["']$/, '')
            if (names.contains(k) && v) { return v }
        }
    } catch (e) {
        echo "读取 ${path} 失败或不存在：${e.message}"
    }
    return ''
}


