"""报告延迟指标（TTFT / TTFB / E2E）。供各族准入脚本 import，不是可执行测试。

约定：
  - E2E  = 请求发出到完整结束（elapsed_ms）
  - TTFB = 收到 HTTP 响应头（首字节）；若未测到则为 None
  - TTFT = 流式首个可见 token（content / reasoning / text_delta）；非流式为 None
"""

from __future__ import annotations

import html
from typing import Any


def sample_e2e_ms(sample: dict[str, Any] | None) -> float | None:
    if not isinstance(sample, dict):
        return None
    for key in ("elapsed_ms", "e2e_ms", "latency_ms"):
        if sample.get(key) is not None:
            try:
                return float(sample[key])
            except (TypeError, ValueError):
                pass
    return None


def sample_ttft_ms(sample: dict[str, Any] | None) -> float | None:
    if not isinstance(sample, dict):
        return None
    if sample.get("ttft_ms") is not None:
        try:
            return float(sample["ttft_ms"])
        except (TypeError, ValueError):
            pass
    meta = sample.get("stream_meta") or {}
    if isinstance(meta, dict) and meta.get("ttft_ms") is not None:
        try:
            return float(meta["ttft_ms"])
        except (TypeError, ValueError):
            pass
    body = ((sample.get("response") or {}).get("body")) if sample.get("response") else None
    if isinstance(body, dict) and body.get("ttft_ms") is not None:
        try:
            return float(body["ttft_ms"])
        except (TypeError, ValueError):
            pass
    return None


def sample_ttfb_ms(sample: dict[str, Any] | None) -> float | None:
    if not isinstance(sample, dict):
        return None
    if sample.get("ttfb_ms") is not None:
        try:
            return float(sample["ttfb_ms"])
        except (TypeError, ValueError):
            pass
    meta = sample.get("stream_meta") or {}
    if isinstance(meta, dict) and meta.get("ttfb_ms") is not None:
        try:
            return float(meta["ttfb_ms"])
        except (TypeError, ValueError):
            pass
    return None


def attach_case_latency(case: dict[str, Any]) -> dict[str, Any]:
    """把 sample 上的延迟扁平写到 case，便于 summary/HTML。"""
    sample = case.get("sample")
    e2e = sample_e2e_ms(sample)
    ttft = sample_ttft_ms(sample)
    ttfb = sample_ttfb_ms(sample)
    if e2e is not None:
        case["latency_ms"] = e2e
        case["e2e_ms"] = e2e
    if ttft is not None:
        case["ttft_ms"] = ttft
    if ttfb is not None:
        case["ttfb_ms"] = ttfb
    return case


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return round(xs[0], 1)
    idx = (len(xs) - 1) * (p / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(xs) - 1)
    frac = idx - lo
    return round(xs[lo] * (1 - frac) + xs[hi] * frac, 1)


def _ms_block(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "avg": None, "p50": None, "p95": None, "min": None, "max": None}
    return {
        "n": len(values),
        "avg": round(sum(values) / len(values), 1),
        "p50": _pct(values, 50),
        "p95": _pct(values, 95),
        "min": round(min(values), 1),
        "max": round(max(values), 1),
    }


def fmt_ms(value: Any) -> str:
    if value is None:
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{v:.0f}" if v >= 100 else f"{v:.1f}"


def summarize_latency(capabilities: list[dict[str, Any]]) -> dict[str, Any]:
    """从用例列表汇总 TTFT / TTFB / E2E。"""
    stream_ttft: list[float] = []
    stream_rows: list[dict[str, Any]] = []
    e2e_all: list[float] = []
    ttfb_all: list[float] = []

    for c in capabilities:
        sample = c.get("sample")
        e2e = c.get("e2e_ms")
        if e2e is None:
            e2e = c.get("latency_ms")
        if e2e is None:
            e2e = sample_e2e_ms(sample)
        ttft = c.get("ttft_ms")
        if ttft is None:
            ttft = sample_ttft_ms(sample)
        ttfb = c.get("ttfb_ms")
        if ttfb is None:
            ttfb = sample_ttfb_ms(sample)

        if e2e is not None:
            try:
                e2e_all.append(float(e2e))
            except (TypeError, ValueError):
                pass
        if ttfb is not None:
            try:
                ttfb_all.append(float(ttfb))
            except (TypeError, ValueError):
                pass
        if ttft is not None:
            try:
                v = float(ttft)
            except (TypeError, ValueError):
                continue
            stream_ttft.append(v)
            stream_rows.append(
                {
                    "case_id": c.get("case_id"),
                    "ttft_ms": v,
                    "ttfb_ms": ttfb,
                    "e2e_ms": e2e,
                }
            )

    ttft_block = _ms_block(stream_ttft)
    e2e_block = _ms_block(e2e_all)
    ttfb_block = _ms_block(ttfb_all)
    if ttft_block["n"]:
        summary = (
            f"TTFT n={ttft_block['n']} avg={fmt_ms(ttft_block['avg'])} "
            f"p50={fmt_ms(ttft_block['p50'])} p95={fmt_ms(ttft_block['p95'])} · "
            f"E2E p50={fmt_ms(e2e_block['p50'])} p95={fmt_ms(e2e_block['p95'])} ms"
        )
    else:
        summary = (
            f"无流式 TTFT · E2E n={e2e_block['n']} "
            f"p50={fmt_ms(e2e_block['p50'])} p95={fmt_ms(e2e_block['p95'])} ms"
        )
    return {
        "ttft_ms": ttft_block,
        "ttfb_ms": ttfb_block,
        "e2e_ms": e2e_block,
        "stream_cases": stream_rows[:40],
        "summary": summary,
        "note": "TTFT=流式首个可见 token；非流式仅有 E2E（及可选 TTFB）",
    }


def html_latency_section(latency: dict[str, Any] | None) -> str:
    lat = latency or {}
    ttft = lat.get("ttft_ms") or {}
    ttfb = lat.get("ttfb_ms") or {}
    e2e = lat.get("e2e_ms") or {}
    stream_rows: list[str] = []
    for item in lat.get("stream_cases") or []:
        stream_rows.append(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('case_id') or ''))}</code></td>"
            f"<td>{html.escape(fmt_ms(item.get('ttft_ms')))}</td>"
            f"<td>{html.escape(fmt_ms(item.get('ttfb_ms')))}</td>"
            f"<td>{html.escape(fmt_ms(item.get('e2e_ms')))}</td>"
            "</tr>"
        )
    if not stream_rows:
        stream_rows.append("<tr><td colspan='4'>无流式 TTFT 样本</td></tr>")
    return f"""
  <h4>延迟 · TTFT / TTFB / E2E</h4>
  <p class="meta">{html.escape(str(lat.get('note') or ''))}
 · {html.escape(str(lat.get('summary') or ''))}</p>
  <table>
    <thead><tr><th>指标</th><th>n</th><th>avg</th><th>p50</th><th>p95</th><th>min</th><th>max</th></tr></thead>
    <tbody>
      <tr><td>TTFT（流式）</td><td>{ttft.get('n', 0)}</td><td>{html.escape(fmt_ms(ttft.get('avg')))}</td>
        <td>{html.escape(fmt_ms(ttft.get('p50')))}</td><td>{html.escape(fmt_ms(ttft.get('p95')))}</td>
        <td>{html.escape(fmt_ms(ttft.get('min')))}</td><td>{html.escape(fmt_ms(ttft.get('max')))}</td></tr>
      <tr><td>TTFB</td><td>{ttfb.get('n', 0)}</td><td>{html.escape(fmt_ms(ttfb.get('avg')))}</td>
        <td>{html.escape(fmt_ms(ttfb.get('p50')))}</td><td>{html.escape(fmt_ms(ttfb.get('p95')))}</td>
        <td>{html.escape(fmt_ms(ttfb.get('min')))}</td><td>{html.escape(fmt_ms(ttfb.get('max')))}</td></tr>
      <tr><td>E2E</td><td>{e2e.get('n', 0)}</td><td>{html.escape(fmt_ms(e2e.get('avg')))}</td>
        <td>{html.escape(fmt_ms(e2e.get('p50')))}</td><td>{html.escape(fmt_ms(e2e.get('p95')))}</td>
        <td>{html.escape(fmt_ms(e2e.get('min')))}</td><td>{html.escape(fmt_ms(e2e.get('max')))}</td></tr>
    </tbody>
  </table>
  <h5>流式用例 TTFT 明细</h5>
  <table><thead><tr><th>Case</th><th>TTFT ms</th><th>TTFB ms</th><th>E2E ms</th></tr></thead>
  <tbody>{''.join(stream_rows)}</tbody></table>
"""
