"""Static SVG line charts for reports. Pure, no plotting dependency.

Lines are named at their right end, with a leader line where ends are too close, so
nothing depends on colour alone. The same input always gives the same file.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from xml.sax.saxutils import escape

SURFACE, INK, MUTED, GRID = "#ffffff", "#191919", "#666666", "#e4e4e4"
# Categorical order; a series keeps its colour in every chart
COLOURS = ("#257de0", "#f47230", "#00b894", "#f2a600")
WIDTH, HEIGHT = 920, 420
LEFT, RIGHT, TOP, BOTTOM = 64, 220, 72, 36
LABEL_GAP = 18
FONT = "font-family=\"system-ui, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif\""


@dataclass(frozen=True)
class Line:
    name: str
    colour: str
    points: tuple[tuple[date, float], ...]


def nice_ticks(low: float, high: float, count: int = 5) -> list[float]:
    """Round tick values that cover `low` to `high`."""
    if high <= low:
        high = low + 1
    raw = (high - low) / count
    size = 10.0 ** math.floor(math.log10(raw))
    step = next(m * size for m in (1, 2, 5, 10) if m * size >= raw)
    first, last = math.floor(low / step), math.ceil(high / step)
    return [i * step for i in range(first, last + 1)]


def spread(positions: Sequence[float], gap: float, low: float, high: float) -> list[float]:
    """Move labels apart to at least `gap`, keeping their order, within low..high."""
    order = sorted(range(len(positions)), key=lambda i: positions[i])
    out = [0.0] * len(positions)
    last = low - gap
    for i in order:
        last = max(positions[i], last + gap)
        out[i] = last
    limit = high
    for i in reversed(order):
        out[i] = min(out[i], limit)
        limit = out[i] - gap
    return out


def line_chart(
    title: str,
    subtitle: str,
    lines: Sequence[Line],
    fmt: Callable[[float], str],
    *,
    baseline: float | None = None,
) -> str:
    """An SVG line chart. `fmt` writes axis and end values. `baseline` draws a dashed
    reference line at that value."""
    days = [d for ln in lines for d, _ in ln.points]
    values = [v for ln in lines for _, v in ln.points]
    if not days:
        raise ValueError("no points to plot")
    if baseline is not None:
        values.append(baseline)
    ticks = nice_ticks(min(values), max(values))
    x0, x1 = min(days).toordinal(), max(days).toordinal()
    plot_r, plot_b = WIDTH - RIGHT, HEIGHT - BOTTOM

    def x(d: date) -> float:
        return LEFT + (d.toordinal() - x0) / max(1, x1 - x0) * (plot_r - LEFT)

    def y(v: float) -> float:
        return plot_b - (v - ticks[0]) / (ticks[-1] - ticks[0]) * (plot_b - TOP)

    def text(tx: float, ty: float, s: str, size: int, fill: str, anchor: str = "start") -> str:
        return (
            f'<text x="{tx:.1f}" y="{ty:.1f}" font-size="{size}" fill="{fill}" '
            f'text-anchor="{anchor}">{escape(s)}</text>'
        )

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'width="{WIDTH}" height="{HEIGHT}" role="img" aria-label="{escape(title)}" {FONT}>',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{SURFACE}"/>',
        text(16, 28, title, 17, INK),
        text(16, 48, subtitle, 12, MUTED),
    ]
    for t in ticks:
        out.append(
            f'<line x1="{LEFT}" y1="{y(t):.1f}" x2="{plot_r}" y2="{y(t):.1f}" stroke="{GRID}"/>'
        )
        out.append(text(LEFT - 8, y(t) + 4, fmt(t), 12, MUTED, "end"))
    first, last = min(days), max(days)
    for year in range(first.year, last.year + 1):
        d = max(date(year, 1, 1), first)
        if d == first and (date(year + 1, 1, 1) - first).days < 150:
            continue  # its label would touch the next one
        out.append(text(x(d), plot_b + 20, str(year), 12, MUTED, "middle"))
    if baseline is not None:
        out.append(
            f'<line x1="{LEFT}" y1="{y(baseline):.1f}" x2="{plot_r}" y2="{y(baseline):.1f}" '
            f'stroke="{MUTED}" stroke-width="1.5" stroke-dasharray="6 4"/>'
        )
    for ln in lines:
        path = " ".join(f"{x(d):.1f},{y(v):.1f}" for d, v in ln.points)
        out.append(
            f'<polyline points="{path}" fill="none" stroke="{ln.colour}" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
        )
    ends = [y(ln.points[-1][1]) for ln in lines]
    for ln, end, label in zip(lines, ends, spread(ends, LABEL_GAP, TOP, plot_b), strict=True):
        out.append(
            f'<polyline points="{plot_r + 2},{end:.1f} {plot_r + 12},{label:.1f} '
            f'{plot_r + 24},{label:.1f}" fill="none" stroke="{ln.colour}" stroke-width="2"/>'
        )
        out.append(text(plot_r + 30, label + 4, f"{ln.name} {fmt(ln.points[-1][1])}", 12, INK))
    return "\n".join([*out, "</svg>"]) + "\n"
