// ============================================================================
// AI 接入测试平台 · Jenkins 占位式流水线（v2 骨架）
// ----------------------------------------------------------------------------
// 设计原则
//   1. 密钥永不进命令行：只以环境变量注入（NEWAPI_ADMIN_KEY / NEWAPI_ADMIN_ACCESS_TOKEN /
//      API_COMPAT_KEY / K3_KEY），脚本源码零改动、控制台自动打码。
//   2. 参数只做「选模式 + 选站点 + 三个业务值」，其余全部由占位层翻译成环境变量。
//   3. MODELS 留空 = 由脚本查渠道元数据自动取首个模型（预填充模型）。
//   4. 没有 PAT 时不硬跑定渠道：改 RUN_MODE=raw-key（裸 Key 直连，跑兼容性 30 例）。
// 详细口径见 docs/Jenkins-占位与凭据设计.md
// ============================================================================

pipeline {
    agent any

    options {
        timestamps()
        buildDiscarder(logRotator(numToKeepStr: '30', artifactNumToKeepStr: '10'))
        disableConcurrentBuilds()
    }

    parameters {
        // ---- 模式与站点 --------------------------------------------------------
        choice(name: 'RUN_MODE',
                choices: ['self-test', 'pin-channel', 'raw-key', 'matrix'],
                description: '''self-test=离线自测(无凭据/不联网) | pin-channel=定渠道测试(PAT+渠道号,需L0/L3) | raw-key=无PAT降级(裸Key直连) | matrix=多渠道多模型矩阵''')
        choice(name: 'SITE', choices: ['cn', 'global', 'video'],
                description: 'cn=国内站(默认) | global=国外站 | video=视频站；BASE_URL 留空时按此取默认地址')

        // ---- 三个业务值（新渠道/新模型只改这里） --------------------------------
        string(name: 'CHANNELS', defaultValue: '',
                description: '渠道号，逗号分隔，如 391 或 391,352；pin-channel 必填，留空将 exit 10')
        string(name: 'MODELS', defaultValue: '',
                description: '模型名，逗号分隔，如 kimi-k3.1-pro,glm-5.3；【留空=自动取渠道首个模型】')
        string(name: 'TEST_CASES', defaultValue: '',
                description: '用例号，逗号分隔，如 control.json,control.stream,tokens.maxtok1；留空=全部 30 例')

        // ---- 判定口径 ----------------------------------------------------------
        choice(name: 'STRATEGY', choices: ['compat', 'smoke', 'full'],
                description: 'smoke=L0预检+L1探活(<10s) | compat=兼容回归 | full=全量含L3日志闭环')
        string(name: 'MIN_PASS_RATE', defaultValue: '90', description: '兼容通过率门禁百分比，默认 90')
        string(name: 'TIMEOUT_SEC', defaultValue: '180', description: '单请求超时秒数，默认 180')
        choice(name: 'MODEL_MATCH', choices: ['exact', 'iexact', 'normalized', 'contains', 'fuzzy', 'any'],
                description: '渠道模型名匹配模式；名称写法有偏差时用 normalized / fuzzy')

        // ---- 密钥占位（Key=推理令牌 SK，PAT=管理接口凭证） ----------------------
        choice(name: 'KEY_MODE', choices: ['credential', 'file', 'none'],
                description: 'SK 来源：credential=Jenkins凭据库(推荐) | file=读 env 文件 | none=用 agent 自身环境变量')
        string(name: 'CRED_ID_KEY', defaultValue: 'newapi-admin-key',
                description: 'KEY_MODE=credential 时使用的凭据 ID（Secret text）')
        choice(name: 'PAT_MODE', choices: ['credential', 'file', 'none'],
                description: 'PAT 来源：同上；none 时 pin-channel 的 L0/L3 会失败，请改用 RUN_MODE=raw-key')
        string(name: 'CRED_ID_PAT', defaultValue: 'newapi-pat',
                description: 'PAT_MODE=credential 时使用的凭据 ID（Secret text）')
        string(name: 'ENV_FILE_PATH', defaultValue: '',
                description: 'KEY_MODE/PAT_MODE=file 时的文件路径；留空=${WORKSPACE}/测试参数和key.env')

        // ---- 杂项 --------------------------------------------------------------
        string(name: 'BASE_URL', defaultValue: '',
                description: '网关地址；留空=按 SITE 取默认（cn=https://pinducloud.com.cn / global=https://pinducloud.cc / video=http://video.pinducloud.com.cn）')
        string(name: 'PYTHON_PATH', defaultValue: '',
                description: 'python 解释器路径；留空=unix python3 / windows python（本机可填 D:\\python\\python.exe）')
        booleanParam(name: 'PRECHECK_ONLY', defaultValue: false, description: '只跑 L0 预检（不消耗 Token，仅 pin-channel 有效）')
        booleanParam(name: 'DRY_RUN', defaultValue: false, description: '只打印将执行的动作，不真正发请求')
    }

    stages {
        stage('0-Prepare 参数解析') {
            steps {
                script {
                    def m = runMode()
                    echo """
┌─ 运行模式 : ${m}
├─ 站点     : ${site()}  →  ${resolveBaseUrl()}
├─ 渠道号   : ${val(params.CHANNELS) ?: '(空)'}
├─ 模型名   : ${val(params.MODELS) ?: '(空 → 自动探测渠道首个模型)'}
├─ 用例号   : ${val(params.TEST_CASES) ?: '(空 → 全部 30 例)'}
├─ 策略     : ${val(params.STRATEGY) ?: 'compat'}   门禁 ${val(params.MIN_PASS_RATE) ?: '90'}%   超时 ${val(params.TIMEOUT_SEC) ?: '180'}s
├─ SK 来源  : ${keyMode()}   ${keyMode() == 'credential' ? "(${credIdKey()})" : ''}
├─ PAT 来源 : ${patMode()}  ${patMode() == 'credential' ? "(${credIdPat()})" : ''}
└─ 解释器   : ${pyExe()}
"""
                    if (m in ['pin-channel', 'matrix'] && !val(params.CHANNELS)) {
                        error("RUN_MODE=${m} 必须给 CHANNELS（渠道号），否则脚本会以 exit 10 结束。")
                    }
                    if (m == 'raw-key' && !val(params.MODELS)) {
                        error('RUN_MODE=raw-key 必须给 MODELS：裸 Key 模式拿不到渠道元数据，无法自动探测模型名。')
                    }
                    if (m == 'pin-channel' && patMode() == 'none') {
                        echo '⚠️ PAT_MODE=none：定渠道测试的 L0 预检与 L3 日志闭环会失败（exit 2）。无 PAT 场景请改用 RUN_MODE=raw-key。'
                    }
                    if (m != 'self-test' && keyMode() == 'none' && patMode() == 'none') {
                        echo 'ℹ️ KEY_MODE=none 且 PAT_MODE=none：将使用 agent 自身的用户环境变量（NEWAPI_ADMIN_KEY 等），取不到则脚本报 exit 2。'
                    }
                }
            }
        }

        stage('1-Run 执行') {
            steps {
                script {
                    def bindings = []
                    // 离线自测不碰任何凭据：即使 KEY_MODE/PAT_MODE 选了 credential 也不绑定，
                    // 这样"凭据还没建、只想先验链路"时不会被 Could not find credentials entry 卡住
                    if (runMode() != 'self-test') {
                        if (keyMode() == 'credential') {
                            bindings << string(credentialsId: credIdKey(), variable: 'BOUND_KEY')
                        }
                        if (patMode() == 'credential') {
                            bindings << string(credentialsId: credIdPat(), variable: 'BOUND_PAT')
                        }
                    }
                    def body = {
                        // 凭据变量只在此闭包内可见：先取到 Groovy 变量，再统一下发成脚本认识的变量名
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
                        withEnv(placeholderEnv() + extra) {
                            execute()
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

        stage('2-Gate 门禁判定') {
            steps {
                script {
                    def code = 0
                    if (fileExists('run_exit_code.txt')) {
                        code = readFile('run_exit_code.txt').trim() as Integer
                    }
                    def meaning = exitMeaning(code)
                    writeFile file: 'gate_verdict.txt', text: "EXIT=${code} ${meaning}\n"
                    if (code == 0) {
                        echo "✅ 门禁通过：exit 0 ${meaning}"
                    } else {
                        currentBuild.result = 'FAILURE'
                        error("❌ 门禁未通过：exit ${code} ${meaning}")
                    }
                }
            }
        }

        stage('3-Report 产物归档') {
            steps {
                archiveArtifacts artifacts: 'results/**', allowEmptyArchive: true, fingerprint: true
                archiveArtifacts artifacts: 'run.log, run_exit_code.txt, gate_verdict.txt', allowEmptyArchive: true
                script {
                    if (fileExists('results/pin')) {
                        publishHTML(target: [
                            allowMissing: true,
                            alwaysLinkToLastBuild: true,
                            keepAll: true,
                            reportDir: 'results/pin',
                            reportFiles: 'index.html',
                            reportName: '定渠道测试报告'
                        ])
                    }
                    if (fileExists('results/matrix_results/matrix_report.html')) {
                        publishHTML(target: [
                            allowMissing: true,
                            alwaysLinkToLastBuild: true,
                            keepAll: true,
                            reportDir: 'results/matrix_results',
                            reportFiles: 'matrix_report.html',
                            reportName: '矩阵分级报告'
                        ])
                    }
                }
            }
        }
    }

    post {
        always {
            script {
                def code = fileExists('run_exit_code.txt') ? readFile('run_exit_code.txt').trim() : 'n/a'
                echo "构建结束：模式=${runMode()} exit=${code} 结果=${currentBuild.currentResult}"
            }
        }
        success {
            echo '✅ 全部通过。产物见 results/ 与侧边栏报告。'
        }
        failure {
            echo '❌ 失败。排查顺序：① exit 码含义见 docs/Jenkins-占位与凭据设计.md 第四节 ② 看 run.log ③ 凭据是否取到（打印里 SK/PAT 来源）。'
        }
    }
}

// ============================ 辅助方法 ======================================

def runMode() {
    return val(params.RUN_MODE) ?: 'self-test'
}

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

def pyExe() {
    def p = val(params.PYTHON_PATH)
    if (p) { return p }
    return isUnix() ? 'python3' : 'python'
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

def envFilePath() {
    def p = val(params.ENV_FILE_PATH)
    return p ? p : "${env.WORKSPACE}/测试参数和key.env"
}

// 参数 → 环境变量（脚本本来就支持这些变量名，源码零改动）
def placeholderEnv() {
    def e = [
        "TARGET_CHANNEL_ID=${val(params.CHANNELS)}",
        "CHANNEL_ID=${val(params.CHANNELS)}",
        "MODEL_NAME=${firstItem(params.MODELS)}",
        "MODELS=${val(params.MODELS)}",
        "TEST_CASES=${val(params.TEST_CASES)}",
        "STRATEGY=${val(params.STRATEGY) ?: 'compat'}",
        "MIN_PASS_RATE=${val(params.MIN_PASS_RATE) ?: '90'}",
        "TEST_TIMEOUT=${val(params.TIMEOUT_SEC) ?: '180'}",
        "MODEL_MATCH=${val(params.MODEL_MATCH) ?: 'exact'}",
        "GATEWAY_URL=${resolveBaseUrl()}",
        "PINDU_CN_BASE_URL=${resolveBaseUrl()}",
        "PYTHONIOENCODING=utf-8"
    ]
    return e
}

def execute() {
    def py = pyExe()
    def cmd = ''
    switch (runMode()) {
        case 'self-test':
            cmd = "\"${py}\" matrix_tier_runner.py --self-test --out-dir results/matrix_results"
            break

        case 'pin-channel':
            cmd = "\"${py}\" pin_channel_suite.py -c \"${val(params.CHANNELS)}\""
            if (val(params.MODELS))    { cmd += " -m \"${val(params.MODELS)}\"" }
            if (val(params.TEST_CASES)){ cmd += " --cases \"${val(params.TEST_CASES)}\"" }
            cmd += " --strategy ${val(params.STRATEGY) ?: 'compat'}"
            cmd += " --base-url \"${resolveBaseUrl()}\""
            cmd += " --min-pass-rate ${val(params.MIN_PASS_RATE) ?: '90'}"
            cmd += " --timeout ${val(params.TIMEOUT_SEC) ?: '180'}"
            cmd += " --model-match ${val(params.MODEL_MATCH) ?: 'exact'}"
            cmd += ' --out-dir results/pin'
            if (isTrue(params.PRECHECK_ONLY)) { cmd += ' --precheck-only' }
            if (isTrue(params.DRY_RUN))       { cmd += ' --dry-run' }
            break

        case 'raw-key':
            // 无 PAT 降级路径：只打推理接口，--key 不传（由 API_COMPAT_KEY 环境变量提供）
            cmd = "\"${py}\" compatibility_suite/api_compat_probe.py"
            cmd += " --url \"${resolveBaseUrl()}\""
            cmd += " --model \"${val(params.MODELS)}\""
            cmd += " --timeout ${val(params.TIMEOUT_SEC) ?: '180'}"
            cmd += ' --out results/compat'
            val(params.TEST_CASES).split(',').each { c ->
                if (c.trim()) { cmd += " --case \"${c.trim()}\"" }
            }
            if (isTrue(params.DRY_RUN)) { cmd += ' --dry-run' }
            break

        case 'matrix':
            cmd = "\"${py}\" matrix_tier_runner.py"
            cmd += " --channels \"${val(params.CHANNELS)}\""
            cmd += " --models \"${val(params.MODELS) ?: 'kimi-k3'}\""
            cmd += " --strategy ${val(params.STRATEGY) ?: 'compat'}"
            cmd += " --timeout ${val(params.TIMEOUT_SEC) ?: '180'}"
            cmd += " --min-pass-rate ${val(params.MIN_PASS_RATE) ?: '90'}"
            cmd += ' --out-dir results/matrix_results --fail-on-error'
            break

        default:
            error("未知 RUN_MODE=${runMode()}")
    }

    echo "执行：${cmd}"
    def rc
    if (isUnix()) {
        rc = sh(returnStatus: true, script: """
set +e
${cmd} > run.log 2>&1
RC=\$?
cat run.log
exit \$RC
""")
    } else {
        rc = bat(returnStatus: true, script: """
@echo off
${cmd} > run.log 2>&1
set "RC=%ERRORLEVEL%"
type run.log
exit /b %RC%
""")
    }
    writeFile file: 'run_exit_code.txt', text: "${rc}"
    echo "退出码：${rc} → ${exitMeaning(rc)}"
}

def exitMeaning(int code) {
    switch (code) {
        case 0:  return '全部通过'
        case 2:  return '前置条件失败（缺 PAT/SK、鉴权错、渠道不存在）'
        case 4:  return '渠道被禁用'
        case 5:  return '渠道号与模型名对不上（试 MODEL_MATCH=normalized/fuzzy）'
        case 6:  return '定渠道探活失败（上游不可用）'
        case 7:  return '兼容通过率未达门禁'
        case 10: return '未指定渠道号/目标名'
        default: return '未知退出码（看 run.log）'
    }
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
