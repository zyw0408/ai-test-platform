"""把「模块 01 思考开关」+「模块 02 上下文缓存」两份回执渲染成一张页，
版式沿用 119 项验收的官方基线报告（`ci/render_vendor119_html.py`）：同一个 CSS、
同一套顶部卡片 + 编号/分级/本次/断言与观测四列表。

用法：
    python ci/render_modules_html.py \
        --m01 reports/2026-12/166_m01_thinking_result.json \
        --m02 temp/_m02_mock.json \
        -o reports/2026-12/166_模块01+02_接入验收.html
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_vendor119_html import CSS  # noqa: E402  同一套样式，保证与基线报告长得一样

VERDICT_ZH = {"PASS": "达标", "FAIL": "未达标", "REC": "已记录", "RECORD": "已记录",
              "GATED": "闸门未开", "SKIP": "跳过", "ERROR": "异常"}
CLS = {"PASS": "PASS", "FAIL": "FAIL", "REC": "REC", "RECORD": "REC",
       "GATED": "GATED", "SKIP": "SKIP", "ERROR": "ERROR"}
PROTO_ZH = {"chat": "Chat", "messages": "Messages", "responses": "Responses"}


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def tag(verdict: str) -> str:
    v = CLS.get(verdict or "REC", "REC")
    return f'<span class="tag t-{v}">{esc(VERDICT_ZH.get(v, v))}</span>'


def short(v, n=160) -> str:
    s = "" if v is None else str(v)
    s = s.replace("\n", " ")
    return s[:n] + ("…" if len(s) > n else "")


def m01_detail(case: dict) -> str:
    """模块 01：每个模式一行「非流式 达标 · 观测」，再补档位顺序。"""
    rows = []
    for mode, label in (("ns", "非流式"), ("s", "流式")):
        m = (case.get("modes") or {}).get(mode)
        if not m:
            continue
        v = m.get("verdict")
        detail = str(m.get("detail") or "")
        if detail.startswith(label):                 # 脚本里已带「非流式/流式」字样，别重复
            detail = detail[len(label):].lstrip(" ·")
        rows.append(f'<div class="{"same" if v in ("PASS", "RECORD") else "diff"}">'
                    f'{tag(v)} <span class="same">{esc(label)}</span> · {esc(short(detail, 130))}</div>')
    tiers = case.get("tiers") if isinstance(case.get("tiers"), dict) else {}
    if tiers.get("order"):
        rows.append(f'<div class="same">档位观测顺序 <code>{esc(" → ".join(tiers["order"]))}</code>'
                    f'（按字符数，只记录）</div>')
    return "".join(rows) or '<span class="same">（无观测）</span>'


def m02_detail(case: dict) -> str:
    """模块 02：把每步压成「写→读」小片，再补一句判定依据。"""
    chips = []
    for o in case.get("obs") or []:
        if o.get("status") is None:
            continue
        if (o.get("n") or 1) > 1:
            chips.append(f'<code>{esc(o.get("label"))} {o["n"]}路 写{o.get("writeN")}'
                         f'/读{o.get("readN")}</code>')
            continue
        bits = [esc(o.get("label")), esc(o.get("status"))]
        if o.get("writ") is not None:
            bits.append(f'写{o.get("writ")}')
        if o.get("cached") is not None:
            bits.append(f'读{o.get("cached")}')
        chips.append("<code>" + " ".join(bits) + "</code>")
    detail = (case.get("detail") or "").split("｜")[0]
    return ("".join(f'<span class="same">{c}</span> ' for c in chips)
            + f'<div class="same">{esc(short(detail, 150))}</div>')


def rows_for(cases: list[dict], fn) -> str:
    out = []
    for c in cases:
        out.append(
            f"<tr><td class='id'>{esc(c.get('id'))}</td>"
            f"<td class='mono'>{esc(PROTO_ZH.get(c.get('proto'), c.get('proto')))}</td>"
            f"<td class='mono'>{esc(c.get('level'))}</td>"
            f"<td>{tag(c.get('verdict'))}</td>"
            f"<td>{fn(c)}</td></tr>"
        )
    return "".join(out)


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="模块 01+02 → 一张基线风格报告")
    ap.add_argument("--m01", required=True, help="模块 01 回执 JSON")
    ap.add_argument("--m02", required=True, help="模块 02 回执 JSON")
    ap.add_argument("-o", "--out", required=True, help="输出 HTML")
    ap.add_argument("--title", default="", help="标题前缀，默认「渠道 x · 模型」")
    args = ap.parse_args()

    d1, d2 = load(args.m01), load(args.m02)
    c1 = d1.get("counts") or {}
    c2 = d2.get("counts") or {}
    cases1, cases2 = d1.get("cases") or [], d2.get("cases") or []
    channel = "166"
    import re as _re
    hit = _re.search(r"(\d{2,4})", Path(args.m01).name)
    if hit:
        channel = hit.group(1)
    model = d1.get("model") or d2.get("model") or "?"
    base = d1.get("base") or d2.get("base") or ""
    title = args.title or f"渠道 {channel} · {model}"

    parts = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        f"<title>{esc(title)} · 模块 01+02 接入验收</title>"
        f"<link rel='stylesheet' href='{esc(Path(args.out).with_suffix('.css').name)}'></head><body>",
        "<header>",
        f"<h1>{esc(title)} · 模块 01+02 接入验收</h1>",
        f"<div class='sub'>思考开关 + 上下文缓存 · 目标 {esc(base)}"
        f"{' ｜ <b style=\"color:#e08b00\">模块 02 为模拟网关回执，非真实渠道</b>' if '127.0.0.1' in str(d2.get('base')) else ''} · 生成自 "
        f"<code>{esc(Path(args.m01).name)}</code> + "
        f"<code>{esc(Path(args.m02).name)}</code></div>",
        "</header><div class='cards'>",
    ]
    for name, c in (("模块 01 思考", c1), ("模块 02 缓存", c2)):
        parts.append(f"<div class='card'><div class='k'>{name} · 用例</div>"
                     f"<div class='v'>{len(cases1) if c is c1 else len(cases2)}</div></div>")
        parts.append(f"<div class='card'><div class='k'>{name} · 达标</div>"
                     f"<div class='v'>{esc(c.get('PASS', 0))}</div></div>")
        parts.append(f"<div class='card'><div class='k'>{name} · 已记录</div>"
                     f"<div class='v'>{esc(c.get('RECORD', 0))}</div></div>")
        if c.get("FAIL"):
            parts.append(f"<div class='card'><div class='k'>{name} · 未达标</div>"
                         f"<div class='v'>{esc(c['FAIL'])}</div></div>")
    parts.append(f"<div class='card'><div class='k'>请求总数</div>"
                 f"<div class='v'>{esc((d1.get('requests') or 0) + (d2.get('requests') or 0))}</div></div>")
    parts.append("</div><div class='wrap'>")

    for idx, (name, cases, fn, note) in enumerate((
            ("一、模块 01 · 思考开关（9 项官方能力）", cases1, m01_detail,
             f"默认 / 三档强度 / 非法参数降级 / 四组组合 / 官方能力面；"
             f"{d1.get('requests')} 请求，用时 {d1.get('elapsed_sec')}s"),
            ("二、模块 02 · 上下文缓存（256 块 + 五个维度）", cases2, m02_detail,
             f"300 token 块大小 / 行为变体 / 多轮 / 工具 / 参数容错 / 写入侧矩阵；"
             f"{d2.get('requests')} 请求，用时 {d2.get('elapsed_sec')}s"),
    ), 1):
        parts.append(f"<h2>{esc(name)}</h2>")
        parts.append(f"<div class='sub' style='margin:-4px 0 10px'>{esc(note)}</div>")
        parts.append("<table><thead><tr><th style='width:110px'>编号</th>"
                     "<th style='width:96px'>协议</th><th style='width:64px'>分级</th>"
                     "<th style='width:96px'>本次</th><th>断言与观测</th></tr></thead><tbody>")
        parts.append(rows_for(cases, fn))
        parts.append("</tbody></table>")

    parts.append(f"<footer>由 ci/render_modules_html.py 生成 · 版式同 119 项基线报告 · "
                 f"{esc(Path(args.m01).as_posix())} / {esc(Path(args.m02).as_posix())}</footer>")
    parts.append("</body></html>")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".css").write_text(CSS.strip() + "\n", encoding="utf-8")
    out.write_text("\n".join(parts), encoding="utf-8")
    print(f"HTML {out}  ({out.stat().st_size} B, 用例 {len(cases1)}+{len(cases2)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
