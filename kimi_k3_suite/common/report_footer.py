"""HTML 测试报告落款（用途说明 + 免责声明 + 运行 ID / 生成时间）。"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

DISCLAIMER = (
    "免责声明：本报告为基于公开接口协议的本地自测结果整理，仅供参考，"
    "不构成官方认证、官方测评或任何形式的合规/准入背书；"
    "测试环境、参数与样本可能影响结果，请以实际业务验证为准。"
)


def purpose_for(subject: str) -> str:
    return f"本报告用于 {subject} 能力验收与对外沟通。"


def format_generated_at(value: datetime | str | None = None) -> str:
    if value is None:
        value = datetime.now()
    if isinstance(value, str):
        text = value.strip()
        return text if text else format_generated_at(datetime.now())
    return value.strftime("%Y-%m-%d %H:%M")


def collect_run_id(*sources: Any) -> str:
    """从 result / summary 中收集原始运行 ID；多个时保留前几个并标注总数。"""
    ids: list[str] = []
    seen: set[str] = set()

    def add(raw: Any) -> None:
        rid = str(raw or "").strip()
        if not rid or rid == "-":
            return
        if rid not in seen:
            seen.add(rid)
            ids.append(rid)

    def walk(obj: Any) -> None:
        if obj is None:
            return
        if isinstance(obj, str):
            add(obj)
            return
        if isinstance(obj, dict):
            add(obj.get("run_id"))
            nested = obj.get("results")
            if isinstance(nested, list):
                for item in nested:
                    walk(item)
            return
        if isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item)

    for src in sources:
        walk(src)
    if not ids:
        return "—"
    if len(ids) == 1:
        return ids[0]
    if len(ids) <= 3:
        return " · ".join(ids)
    return f"{ids[0]} 等共 {len(ids)} 个"


def html_report_footer(
    *,
    purpose: str,
    run_id: str | None = None,
    generated_at: datetime | str | None = None,
) -> str:
    rid = str(run_id or "").strip() or "—"
    when = format_generated_at(generated_at)
    return (
        '<footer class="report-disclaimer" style="'
        "margin-top:32px;padding-top:16px;border-top:1px solid #e6e1da;"
        'color:#555;font-size:13px;line-height:1.7">'
        f"<p>{html.escape(purpose)}</p>"
        f"<p>{html.escape(DISCLAIMER)}</p>"
        f"<p>原始运行 ID：{html.escape(rid)}"
        f"　·　生成时间：{html.escape(when)}</p>"
        "</footer>"
    )
