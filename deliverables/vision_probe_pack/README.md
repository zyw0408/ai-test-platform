# vision_probe_pack —— 视觉请求 token 计量测试包

自包含、只依赖 Python 标准库。用于验证 **不同尺寸 / 不同像素 / 不同压缩体积** 的图片以 base64 内嵌进 JSON 后，
各渠道解析出的 `prompt_tokens` 是否一致，以及 token 究竟随什么变化。

---

## 1. 包里有什么

```
vision_probe_pack/
├── vision_probe.py       探针脚本（打包 + 发送 + 汇总，单文件）
├── manifest.json         本批 8 个变体的清单（尺寸/像素/png字节/base64字节/sha256）
├── images/               8 张 PNG 原始文件
│   ├── sq256.png        256×256   65,536 px    569 B
│   ├── sq512.png        512×512  262,144 px  1,496 B
│   ├── sq1024.png      1024×1024 1,048,576 px 4,555 B
│   ├── sq2048.png      2048×2048 4,194,304 px 15,411 B
│   ├── sq256_z1.png     256×256   65,536 px  1,322 B   ← 同像素、同图，只压得松
│   ├── sq256_z6.png     256×256   65,536 px    761 B   ← 同上，中间档
│   ├── noise256.png     256×256   65,536 px 196,992 B  ← 同像素，随机噪点，几乎不可压
│   └── rect1024x512.png 1024×512 524,288 px  2,322 B
├── payloads/             8 个可直接发送的 JSON 请求体（图片以 data URI 内嵌）
├── run.ps1               Windows 一键示例
└── README.md            本文件
```

## 2. 变体设计（三条对照轴，互相独立）

| 轴 | 变体 | 对照什么 |
| :--- | :--- | :--- |
| **像素面积** | sq256 → sq512 → sq1024 → sq2048 | 面积 ×4 时 token 是否 ×4 |
| **压缩体积**（像素恒定 65,536） | sq256(569 B) / sq256_z6(761 B) / sq256_z1(1,322 B) / noise256(196,992 B) | b64 体积差 **346 倍** 时 token 是否变化 |
| **形状**（面积恒定 524,288） | rect1024x512 vs sq1024 的一半 | 非正方形是否加价 |

## 3. 三种用法

```powershell
# ① 只打包（不发请求）——重新生成本目录的 images/ payloads/ manifest.json
python vision_probe.py --emit-pack .

# ② 用包里现成的 payload 打渠道
python vision_probe.py --send-pack . --channels 252,481 --model glm-5.3-flash

# ③ 现生成现测（不落盘）
python vision_probe.py --channels 252,481 --model glm-5.3-flash --sizes 256,512,1024,2048

# ④ 发送任意外部 JSON
python vision_probe.py --send-json payloads/sq512.json --channels 252 --model glm-5.3-flash
```

## 4. 凭据与渠道穿透

脚本按优先级取 Key，**任何分支都不回显 Key**，只打印来源与长度：

| 顺序 | 来源 | 说明 |
| :--- | :--- | :--- |
| 1 | 环境变量 `NEWAPI_ADMIN_KEY` / `NEWAPI_ADMIN_TOKEN` / `NEWAPI_KEY` | 推荐 |
| 2 | Windows 注册表 `HKCU\Environment` 同名变量 | 环境变量未刷新时的回退 |
| 3 | `.secrets/sites.env` | 本地脱敏文件 |

**只接受 `sk-` 开头的推理 Key。** `PINDU_CN_PAT` 这类 PAT（28 字符、`vLE` 前缀）拿去拼渠道只会得到
`401 Invalid token`，脚本直接拒绝并列出候选来源与长度，不做猜测。

渠道穿透靠 NewAPI 的 Key Pin 机制：

```
sk-<管理员Key主体>-<渠道号>
例：管理员 Key = sk-abc...xyz  →  渠道 252 → sk-abc...xyz-252
```

## 5. 复现单个 payload（不依赖本脚本）

`payloads/sq512.json` 就是完整请求体，用任意客户端发即可：

```bash
curl -s https://pinducloud.com.cn/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-<管理员Key主体>-252" \
  --data-binary @payloads/sq512.json
```

## 6. 判读方法

看返回的 `usage` 字段：

- `prompt_tokens` —— 本包要对照的核心指标（含提示词文本 + 图片 + 图标记，是**合计值**）
- `completion_tokens` / `reasoning_tokens` —— 默认 `max_tokens=16` 会被思考占满，正文为空属正常
- `cached_tokens` —— 应为 0

结论口径：

- 同一变体在不同渠道的 `prompt_tokens` **相同** → 该渠道的图片分词与计费口径与原厂一致
- 同像素、不同字节的四个变体 token **相同** → 计费只看解码后的像素，与压缩率无关
- 面积 ×4 时 token 近似 ×4（略次线性，约 `1 token / 765 px`，另有约 20–35 token 固定开销）

## 7. 已验证结果（2026-12-09，glm-5.3-flash）

**本包 8 个 payload 在渠道 252 实发 8/8 全 200**，四张同像素图（569 B / 761 B / 1,322 B / 196,992 B，
b64 782 B ~ 262,678 B，体积差 **346 倍**）`prompt_tokens` 全为 119：

| 变体 | 像素 | png 字节 | b64 字节 | 252 |
| :--- | ---: | ---: | ---: | ---: |
| sq256 | 65,536 | 569 | 782 | 119 |
| sq256_z6 | 65,536 | 761 | 1,038 | 119 |
| sq256_z1 | 65,536 | 1,322 | 1,786 | 119 |
| noise256 | 65,536 | 196,992 | 262,678 | 119 |
| sq512 | 262,144 | 1,496 | 2,018 | 380 |
| rect1024x512 | 524,288 | 2,322 | 3,118 | 722 |
| sq1024 | 1,048,576 | 4,555 | 6,098 | 1,388 |
| sq2048 | 4,194,304 | 15,411 | 20,570 | 5,495 |

早前 6 变体版曾跨三渠道对照，`prompt_tokens` 亦逐项相同：

| 变体 | 像素 | 316（官方直连） | 252 | 481 |
| :--- | ---: | ---: | ---: | ---: |
| sq256 | 65,536 | 119 | 119 | 119 |
| sq512 | 262,144 | 380 | 380 | 380 |
| sq1024 | 1,048,576 | 1,388 | 1,388 | 1,388 |
| sq2048 | 4,194,304 | 5,495 | 5,495 | 5,495 |
| noise256 | 65,536 | 119 | 119 | 119 |
| rect1024x512 | 524,288 | 722 | 722 | 722 |

完整报告：`reports/2026-12/channel_252_316_481_vision_token.html`
