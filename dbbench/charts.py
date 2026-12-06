"""由 benchmark_results.json 生成自包含的 results/charts.html（内联 SVG + 悬停提示）。

配色遵循 dataviz 参考调色板：三个策略固定使用 categorical 前三个槽位
（bypass=蓝 / residency=橙 / lru= aqua），跨图一致；百分位等序数量用蓝色单色系。
"""
from __future__ import annotations

import json
import math
import os
import html as html_mod

MODE_COLORS = {
    "bypass": "#2a78d6",
    "residency": "#eb6834",
    "lru": "#1baf7a",
}
MODE_COLORS_DARK = {
    "bypass": "#3987e5",
    "residency": "#d95926",
    "lru": "#199e70",
}
BLUE_SEQ = {"p50": "#86b6ef", "p95": "#2a78d6", "p99": "#104281"}
GRID = "#e1e0d9"
AXIS = "#c3c2b7"
INK = "#0b0b0b"
MUTED = "#898781"
SURFACE = "#fcfcfb"


def _esc(s) -> str:
    return html_mod.escape(str(s), quote=True)


class Svg:
    def __init__(self, w: int, h: int, title: str, subtitle: str = ""):
        self.w, self.h = w, h
        self.parts: list[str] = []
        self.title = title
        self.subtitle = subtitle

    def text(self, x, y, s, size=12, fill=INK, anchor="start", weight=400, cls=""):
        self.parts.append(
            f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" text-anchor="{anchor}" '
            f'font-weight="{weight}" class="{cls}">{_esc(s)}</text>')

    def rect(self, x, y, w, h, fill="none", stroke="none", rx=0, opacity=1, tip="", cls=""):
        t = f' data-tip="{_esc(tip)}"' if tip else ""
        self.parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" '
            f'fill="{fill}" stroke="{stroke}" opacity="{opacity}" class="{cls}"{t}/>')

    def line(self, x1, y1, x2, y2, stroke=AXIS, sw=1, dash=""):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                          f'stroke="{stroke}" stroke-width="{sw}"{d}/>')

    def circle(self, x, y, r, fill, tip="", stroke="none"):
        t = f' data-tip="{_esc(tip)}"' if tip else ""
        self.parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{fill}" stroke="{stroke}"{t}/>')

    def path(self, d, stroke, sw=2, fill="none", tip=""):
        t = f' data-tip="{_esc(tip)}"' if tip else ""
        self.parts.append(f'<path d="{d}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}" '
                          f'stroke-linejoin="round" stroke-linecap="round"{t}/>')

    def render(self) -> str:
        head = (f'<svg viewBox="0 0 {self.w} {self.h}" role="img" '
                f'font-family="system-ui,-apple-system,\'Segoe UI\',sans-serif">')
        title = f'<text x="16" y="26" font-size="15" font-weight="700" fill="var(--ink)">{_esc(self.title)}</text>'
        sub = (f'<text x="16" y="44" font-size="11.5" fill="var(--muted)">{_esc(self.subtitle)}</text>'
               if self.subtitle else "")
        return head + title + sub + "".join(self.parts) + "</svg>"


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    import math
    step = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * step:
            return m * step
    return 10 * step


def _nice_count_scale(v: float) -> tuple[float, int]:
    """计数轴（帧/页等整数度量）：返回 (整数上限, 整数步长)，网格刻度不出现小数。"""
    if v <= 0:
        return 1.0, 1
    for step in (1, 2, 5, 10, 20, 25, 50, 100, 200):
        top = math.ceil(v / step) * step
        if top / step <= 5:  # 至多 5 个间隔
            return float(top), step
    top = math.ceil(v / 100) * 100
    return float(top), 100


def grouped_bar_chart(title: str, subtitle: str, categories: list[str],
                      series: list[dict], y_unit: str, fmt="{:.1f}",
                      w=720, h=300, y_max=None) -> str:
    """series: [{name, color, values:[float per category]}]；每组内多根柱。"""
    sv = Svg(w, h, title, subtitle)
    ml, mr, mt, mb = 52, 16, 64, 42
    pw, ph = w - ml - mr, h - mt - mb
    allv = [v for s in series for v in s["values"]]
    ymax = y_max or _nice_max(max(allv) if allv else 1)
    ncat, nser = len(categories), len(series)
    group_w = pw / ncat
    bar_gap = 3
    bar_w = min(34, (group_w * 0.62 - bar_gap * (nser - 1)) / nser)
    # 网格 + y 轴刻度
    for i in range(5):
        v = ymax * i / 4
        y = mt + ph - ph * i / 4
        sv.line(ml, y, w - mr, y, stroke="var(--grid)", sw=1)
        sv.text(ml - 8, y + 4, fmt.format(v) if y_unit == "" else f"{fmt.format(v)}{y_unit}",
                size=10.5, fill="var(--muted)", anchor="end", cls="num")
    sv.line(ml, mt + ph, w - mr, mt + ph, stroke="var(--axis)", sw=1.2)
    for ci, cat in enumerate(categories):
        cx = ml + group_w * ci + group_w / 2
        total_bars_w = nser * bar_w + (nser - 1) * bar_gap
        x0 = cx - total_bars_w / 2
        sv.text(cx, mt + ph + 20, cat, size=12, fill="var(--ink)", anchor="middle", weight=600)
        for si, s in enumerate(series):
            v = s["values"][ci]
            bh = ph * (v / ymax) if ymax else 0
            x = x0 + si * (bar_w + bar_gap)
            y = mt + ph - bh
            tip = f"{cat} · {s['name']}: {fmt.format(v)}{y_unit}"
            sv.rect(x, y, bar_w, max(1.5, bh), fill=s["color"], rx=3, tip=tip,
                    cls="bar")
            # 直接标签（每根柱顶，值不大时）
            if bh > 16:
                sv.text(x + bar_w / 2, y - 5, fmt.format(v), size=10,
                        fill="var(--ink)", anchor="middle", cls="num")
    # 图例
    lx = ml
    ly = h - 8
    for s in series:
        sv.rect(lx, ly - 10, 11, 11, fill=s["color"], rx=2)
        sv.text(lx + 16, ly, s["name"], size=11.5, fill="var(--ink)")
        lx += 20 + len(s["name"]) * 7.2 + 26
    return sv.render()


def metric_bar_chart(title: str, subtitle: str, labels: list[str], values: list[float],
                     colors: list[str], y_unit: str, fmt="{:.1f}", w=720, h=250,
                     y_max=None) -> str:
    """单度量 × 多个实体：每根柱一个实体颜色（颜色跨图按策略固定），柱顶直接标签。"""
    sv = Svg(w, h, title, subtitle)
    ml, mr, mt, mb = 52, 16, 64, 42
    pw, ph = w - ml - mr, h - mt - mb
    ymax = y_max or _nice_max(max(values) if values else 1)
    n = len(labels)
    slot = pw / n
    bar_w = min(72, slot * 0.5)
    for i in range(5):
        v = ymax * i / 4
        y = mt + ph - ph * i / 4
        sv.line(ml, y, w - mr, y, stroke="var(--grid)", sw=1)
        sv.text(ml - 8, y + 4, f"{fmt.format(v)}{y_unit}", size=10.5,
                fill="var(--muted)", anchor="end", cls="num")
    sv.line(ml, mt + ph, w - mr, mt + ph, stroke="var(--axis)", sw=1.2)
    for i, (lab, v, col) in enumerate(zip(labels, values, colors)):
        cx = ml + slot * i + slot / 2
        bh = ph * (v / ymax) if ymax else 0
        x, y = cx - bar_w / 2, mt + ph - bh
        tip = f"{lab}: {fmt.format(v)}{y_unit}"
        sv.rect(x, y, bar_w, max(1.5, bh), fill=col, rx=3, tip=tip, cls="bar")
        if bh > 14:
            sv.text(cx, y - 6, fmt.format(v), size=11, fill="var(--ink)",
                    anchor="middle", weight=700, cls="num")
        sv.text(cx, mt + ph + 20, lab, size=12, fill="var(--ink)",
                anchor="middle", weight=600)
    # 实体图例（与其它图的策略色一致）
    lx = ml
    ly = h - 8
    for lab, col in zip(labels, colors):
        sv.rect(lx, ly - 10, 11, 11, fill=col, rx=2)
        sv.text(lx + 16, ly, lab, size=11.5, fill="var(--ink)")
        lx += 20 + len(lab) * 7.4 + 26
    return sv.render()


def timeline_panel(mode: str, ticks: list[dict], block_at: float, block_dur: float,
                   color: str, w=720, h=220) -> str:
    sv = Svg(w, h, f"写盘调度时间轴 · {mode}",
             "细柱=脏页积压(帧)，折线=本轮额度(页/批)；阴影=写阻塞闸门窗口；悬停看数值")
    ml, mr, mt, mb = 46, 16, 52, 34
    pw, ph = w - ml - mr, h - mt - mb
    t0 = block_at - 1.0
    t1 = block_at + block_dur + 1.8
    sel = [t for t in ticks if t0 <= t["t_rel"] <= t1]
    if not sel:
        sv.text(w / 2, h / 2, "无时间轴数据", size=12, fill="var(--muted)", anchor="middle")
        return sv.render()
    raw_max = max([t["backlog"] for t in sel] + [t["quota"] for t in sel] + [1])
    ymax, ystep = _nice_count_scale(raw_max)

    def X(t):
        return ml + pw * (t - t0) / (t1 - t0)

    def Y(v):
        return mt + ph - ph * min(v, ymax) / ymax

    # 阻塞窗口阴影
    bx0, bx1 = X(block_at), X(block_at + block_dur)
    sv.rect(bx0, mt, max(2, bx1 - bx0), ph, fill="var(--blockwash)", rx=2)
    sv.text((bx0 + bx1) / 2, mt + 14, "写阻塞", size=10, fill="var(--serious)", anchor="middle", weight=700)
    v = 0
    while v <= ymax + 1e-9:
        y = Y(v)
        sv.line(ml, y, w - mr, y, stroke="var(--grid)", sw=1)
        sv.text(ml - 7, y + 4, f"{v:.0f}", size=10, fill="var(--muted)", anchor="end", cls="num")
        v += ystep
    sv.line(ml, mt + ph, w - mr, mt + ph, stroke="var(--axis)", sw=1.2)
    # x 轴刻度：只画落在缩放窗口内的整数秒，避免标签坐标越界被 SVG 裁切
    for t in range(math.ceil(t0), math.floor(t1) + 1):
        x = X(t)
        sv.text(x, mt + ph + 18, f"{t}s", size=10, fill="var(--muted)", anchor="middle", cls="num")
    # 积压细柱
    step = max(1.0, pw / max(1, len(sel)))
    bw = max(1.5, min(6, step * 0.7))
    for t in sel:
        x = X(t["t_rel"]) - bw / 2
        bh = mt + ph - Y(t["backlog"])
        tip = (f"t={t['t_rel']}s 积压={t['backlog']} 可刷={t['flushable']} "
               f"额度={t['quota']} 区间刷={t['flushed']} 批耗时={t['batch_s']*1000:.1f}ms")
        sv.rect(x, Y(t["backlog"]), bw, max(1, bh), fill=color, opacity=0.35, rx=1, tip=tip)
    # 额度折线 + 命中点
    d = "M " + " L ".join(f"{X(t['t_rel']):.1f},{Y(t['quota']):.1f}" for t in sel)
    sv.path(d, stroke="var(--ink)", sw=2, tip="")
    for t in sel[::4]:
        sv.circle(X(t["t_rel"]), Y(t["quota"]), 3.2, fill="var(--ink)",
                  tip=f"t={t['t_rel']}s 额度={t['quota']}")
    # 图例
    sv.rect(ml, h - 10, 10, 10, fill=color, opacity=0.35, rx=2)
    sv.text(ml + 15, h - 1, "脏页积压", size=11, fill="var(--ink)")
    sv.line(ml + 92, h - 5, ml + 112, h - 5, stroke="var(--ink)", sw=2)
    sv.text(ml + 118, h - 1, "自适应额度", size=11, fill="var(--ink)")
    return sv.render()


def recovery_table(results: list[dict]) -> str:
    rows = []
    for r in results:
        rv = r["recovery_visible"]
        ok = rv["all_visible_correct"]
        chip = ('<span class="chip ok">✅ 全部正确</span>' if ok
                else '<span class="chip bad">❌ 不一致</span>')
        rows.append(
            "<tr>"
            f"<td class='mode'>{_esc(r['mode'])}</td>"
            f"<td>{rv['committed_verify_ok']}/{rv['committed_verify_total']}</td>"
            f"<td>{'✅' if rv['uncommitted_reverted'] else '❌'}</td>"
            f"<td>{rv['hot_final_ok']}/{rv['hot_final_total']}</td>"
            f"<td>{rv['cold_final_ok']}/{rv['cold_final_total']}</td>"
            f"<td>{'✅' if rv['row_count_ok'] else '❌'}</td>"
            f"<td>{'✅' if rv['checksum_ok'] else '❌'}</td>"
            f"<td>{r['recovery_wal'].get('records_redone')}/{r['recovery_wal'].get('pages_rewritten')}</td>"
            f"<td>{chip}</td>"
            "</tr>")
    return (
        "<table class='rec'><thead><tr><th>策略</th><th>已提交标记键</th><th>未提交回退</th>"
        "<th>热点最终值</th><th>冷键最终值</th><th>行数</th><th>校验和</th>"
        "<th>WAL redo 记录/页</th><th>结论</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>")


def build_html(results: list[dict]) -> str:
    modes = [r["mode"] for r in results]
    by_mode = {r["mode"]: r for r in results}
    cfg = results[0]["config"] if results else {}

    # 图1：WAL 刷日志延迟百分位（序数量 → 蓝色单色系），x=模式
    pct_series = [
        {"name": "p50", "color": BLUE_SEQ["p50"],
         "values": [by_mode[m]["timing"]["commit_log_flush_ms"].get("p50", 0) for m in modes]},
        {"name": "p95", "color": BLUE_SEQ["p95"],
         "values": [by_mode[m]["timing"]["commit_log_flush_ms"].get("p95", 0) for m in modes]},
        {"name": "p99", "color": BLUE_SEQ["p99"],
         "values": [by_mode[m]["timing"]["commit_log_flush_ms"].get("p99", 0) for m in modes]},
    ]
    chart1 = grouped_bar_chart(
        "前台提交刷日志延迟（Txn.commit = WAL 追加 + fsync + 日志锁排队）",
        "单位 ms，柱顶为数值；p50/p95/p99 为同一度量的序数分位，用蓝色由浅到深",
        modes, pct_series, "ms", "{:.1f}")

    # 图2：扰动窗口内端到端事务 p99，x=窗口，系列=策略（固定分类色）
    wins = ["normal", "stall", "post"]
    win_label = {"normal": "正常窗口", "stall": "写延迟+阻塞窗口", "post": "窗口后"}
    win_series = [
        {"name": m, "color": MODE_COLORS[m],
         "values": [by_mode[m]["timing"]["txn_by_window_ms"][w].get("p99", 0) for w in wins]}
        for m in modes
    ]
    chart2 = grouped_bar_chart(
        "提交端到端延迟 p99 随写盘扰动窗口变化",
        f"窗口划分：正常 t<{cfg.get('stall_start_s',5)}s；扰动 "
        f"{cfg.get('stall_start_s',5)}–{cfg.get('stall_start_s',5)+cfg.get('stall_duration_s',4)}s"
        f"（含 {cfg.get('block_at_s',7.5)}s 起 {cfg.get('block_duration_s',0.35)}s 写闸门）；之后为恢复窗口",
        [win_label[w] for w in wins], win_series, "ms", "{:.1f}")

    # 图3：缓存保护三个度量（每个度量一张，柱按策略固定色 + 直接标签）
    mode_colors = [MODE_COLORS[m] for m in modes]

    def point_hit(r):
        cs = r["cache"]["pool_stats_phase_end"]
        ph, pm = cs.get("point_hits", 0), cs.get("point_misses", 0)
        return ph / max(1, ph + pm) * 100

    def hot_hit(r):
        cs = r["cache"]["pool_stats_phase_end"]
        wh, wm = cs.get("watched_hits", 0), cs.get("watched_misses", 0)
        return wh / max(1, wh + wm) * 100

    def hot_res(r):
        mon = r["cache"]["monitor"]
        return sum(x["hot_resident"] / max(1, x["hot_total"]) for x in mon) / max(1, len(mon)) * 100

    chart3a = metric_bar_chart(
        "前台点查缓存命中率（只统计点查/写访问，不含扫描装载）",
        "单位 %；颜色在全部图表中按策略固定", modes,
        [point_hit(by_mode[m]) for m in modes], mode_colors, "%", "{:.2f}", y_max=100)
    chart3b = metric_bar_chart(
        "主键热点页点查命中率（热点 64 键集中在 pid 1、2）",
        "单位 %；命中口径为 watched_hits / (watched_hits + watched_misses)", modes,
        [hot_hit(by_mode[m]) for m in modes], mode_colors, "%", "{:.2f}", y_max=100)
    chart3c = metric_bar_chart(
        "热点页平均驻留比例（50ms 监控采样中两个热点页在池的比例）",
        "单位 %；采样瞬时可能为 0（淘汰与重载之间），平均值反映保护效果", modes,
        [hot_res(by_mode[m]) for m in modes], mode_colors, "%", "{:.1f}", y_max=100)

    # 图4：每模式写盘时间轴小倍数
    timelines = "".join(
        timeline_panel(m, by_mode[m]["writer"]["ticks"],
                      cfg.get("block_at_s", 7.5), cfg.get("block_duration_s", 0.35),
                      MODE_COLORS[m])
        for m in modes)

    rec = recovery_table(results)
    now = __import__("time").strftime("%Y-%m-%d %H:%M:%S")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>缓存与写盘调度对比 · dbbench</title>
<style>
:root {{ color-scheme: light; }}
.viz-root {{
  --surface-1: #fcfcfb; --page: #f9f9f7; --ink: #0b0b0b; --muted: #898781;
  --grid: #e1e0d9; --axis: #c3c2b7; --blockwash: rgba(236,131,90,0.16);
  --serious: #d03b3b; --border: rgba(11,11,11,0.10);
}}
@media (prefers-color-scheme: dark) {{
  :root {{ color-scheme: dark; }}
  .viz-root {{
    --surface-1: #1a1a19; --page: #0d0d0d; --ink: #f0efec; --muted: #898781;
    --grid: #2c2c2a; --axis: #383835; --blockwash: rgba(230,103,103,0.18);
    --serious: #e66767; --border: rgba(255,255,255,0.10);
  }}
}}
* {{ box-sizing: border-box; }}
body {{ margin:0; background: var(--page); color: var(--ink);
  font-family: system-ui,-apple-system,"Segoe UI",sans-serif; line-height:1.5; }}
.viz-root {{ max-width: 860px; margin: 0 auto; padding: 28px 20px 60px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
.lead {{ color: var(--muted); font-size: 13px; margin: 0 0 22px; }}
.card {{ background: var(--surface-1); border: 1px solid var(--border);
  border-radius: 12px; padding: 14px 16px 8px; margin: 18px 0; }}
.card h2 {{ font-size: 15px; margin: 2px 0 10px; }}
svg {{ width: 100%; height: auto; display: block; }}
.num {{ font-variant-numeric: tabular-nums; }}
/* 兜底：个别渲染器对 SVG 表现属性中的 var() 解析不一致，用样式表规则显式接管角色色 */
svg [fill="var(--ink)"] {{ fill: var(--ink); }}
svg [fill="var(--muted)"] {{ fill: var(--muted); }}
svg [fill="var(--serious)"] {{ fill: var(--serious); }}
svg [fill="var(--blockwash)"] {{ fill: var(--blockwash); }}
svg [stroke="var(--grid)"] {{ stroke: var(--grid); }}
svg [stroke="var(--axis)"] {{ stroke: var(--axis); }}
svg [stroke="var(--ink)"] {{ stroke: var(--ink); }}
.bar {{ cursor: crosshair; }}
table.rec {{ width:100%; border-collapse: collapse; font-size: 12.5px; margin: 8px 0 12px; }}
table.rec th, table.rec td {{ padding: 7px 8px; border-bottom: 1px solid var(--grid);
  text-align: center; font-variant-numeric: tabular-nums; }}
table.rec th {{ color: var(--muted); font-weight: 600; text-align: center; }}
table.rec td.mode {{ font-weight: 700; text-align: left; }}
.chip {{ padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
.chip.ok {{ background: rgba(12,163,12,0.12); color: #006300; }}
.chip.bad {{ background: rgba(208,59,59,0.12); color: #d03b3b; }}
@media (prefers-color-scheme: dark) {{ .chip.ok {{ color:#0ca30c; }} }}
#tip {{ position: fixed; pointer-events: none; z-index: 99; display: none;
  background: rgba(11,11,11,0.92); color: #fff; font-size: 12px; padding: 6px 9px;
  border-radius: 7px; max-width: 320px; white-space: pre-line; box-shadow: 0 4px 14px rgba(0,0,0,.25); }}
a {{ color: #2a78d6; }}
.foot {{ color: var(--muted); font-size: 12px; margin-top: 18px; }}
</style>
</head>
<body>
<div class="viz-root">
  <h1>页式数据库缓存与写盘调度：扫描策略对比</h1>
  <p class="lead">生成于 {now} · 负载 {cfg.get('num_rows')} 行 / {cfg.get('cache_pages')} 帧缓存 /
     阶段 {cfg.get('phase_seconds')}s · 三种策略各跑一次独立目录并做崩溃恢复核对。
     完整数字见 <code>benchmark_results.json</code> 与 <code>REPORT.md</code>。</p>

  <div class="card">{chart1}</div>
  <div class="card">{chart2}</div>
  <div class="card">{chart3a}</div>
  <div class="card">{chart3b}</div>
  <div class="card">{chart3c}</div>
  <div class="card"><h2>写盘线程按积压调整额度（阻塞窗口前后）</h2>{timelines}</div>
  <div class="card"><h2>崩溃恢复后实际可见数据核对</h2>{rec}</div>
  <p class="foot">图表为内联 SVG，悬停柱/点可看数值；颜色在三种策略间固定一致
     （bypass 蓝 / residency 橙 / lru 绿），并跟随系统深色模式。</p>
</div>
<div id="tip"></div>
<script>
(function () {{
  var tip = document.getElementById('tip');
  function show(e) {{
    var t = e.target.closest ? e.target.closest('[data-tip]') : null;
    if (!t || !t.getAttribute('data-tip')) {{ tip.style.display = 'none'; return; }}
    tip.textContent = t.getAttribute('data-tip');
    tip.style.display = 'block';
    var x = e.clientX + 14, y = e.clientY + 14;
    if (x + 260 > window.innerWidth) x = e.clientX - 270;
    if (y + 80 > window.innerHeight) y = e.clientY - 60;
    tip.style.left = x + 'px'; tip.style.top = y + 'px';
  }}
  document.addEventListener('mouseover', show);
  document.addEventListener('mousemove', function (e) {{
    if (tip.style.display === 'block') show(e);
  }});
  document.addEventListener('mouseout', function (e) {{
    if (e.target && e.target.hasAttribute && e.target.hasAttribute('data-tip')) tip.style.display = 'none';
  }});
}})();
</script>
</body>
</html>
"""


def write_charts(results: list[dict], path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(build_html(results))
    return path


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="从 benchmark_results.json 生成 charts.html")
    ap.add_argument("--json", default="/workspace/results/benchmark_results.json")
    ap.add_argument("--out", default="/workspace/results/charts.html")
    args = ap.parse_args(argv)
    with open(args.json, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    path = write_charts(data["results"], args.out)
    print(f"charts -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
