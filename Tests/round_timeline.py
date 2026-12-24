#!/usr/bin/env python3
"""Draw cumulative, verified completions on one clock per 20-client trial."""

import argparse
import math
import xml.etree.ElementTree as ET
from pathlib import Path

from check_rounds import check, read


def draw(path, output):
    if not __debug__:
        raise RuntimeError("Run without -O so the evidence is verified.")
    modes = {
        "native": ("Codevisor", "#526276", ""),
        "full": ("Peckish full", "#125fb6", "12 4"),
        "affected": ("Affected tests", "#007c65", "3 4"),
    }
    stats = {r["mode"]: r for r in check(path) if r["phase"] == "all"}
    raw = read(path / "attempts.csv")
    assert set(stats) == set(modes)
    assert {r["layout"] for r in raw} == {"stream"}
    intervals = {}
    for mode in modes:
        rows = [r for r in raw if r["mode"] == mode and not r["problems"]]
        series = sorted(float(r["finish_s"]) for r in rows)
        assert len(series) == len({(r["agent"], r["round"]) for r in rows}) == 80
        assert series[0] > 0 and series[-1] == stats[mode]["elapsed_s"]
        intervals[mode] = [s / 60 for s in series]
    longest = max(values[-1] for values in intervals.values())
    tick = next(
        t
        for t in (1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 360)
        if longest <= 8 * t
    )
    limit = math.ceil(longest / tick) * tick
    width, height = 960, 450
    left, right, top, bottom = 62, width - 34, 118, height - 66

    def x(minute):
        return round(left + (right - left) * minute / limit, 2)

    def y(request):
        return round(bottom - (bottom - top) * request / 80, 2)

    svg = ET.Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": f"0 0 {width} {height}",
            "width": str(width),
            "height": str(height),
            "role": "img",
            "aria-labelledby": "title detail",
            "font-family": "-apple-system, BlinkMacSystemFont, Arial, sans-serif",
        },
    )
    title = "Completed checks with 20 agents working at once"
    ET.SubElement(svg, "title", id="title").text = title
    ET.SubElement(svg, "desc", id="detail").text = (
        "Each step counts a successful build and test request. Retries take time "
        "without adding a completion. All agents begin together in each trial. "
        + " ".join(
            f"{name} finished all 80 in {intervals[mode][-1]:.1f} minutes."
            for mode, (name, _, _) in modes.items()
        )
        + " Affected tests have narrower coverage."
    )

    def element(tag, **attrs):
        return ET.SubElement(
            svg, tag, {k.replace("_", "-"): str(v) for k, v in attrs.items()}
        )

    def text(x, y, value, size=15, anchor="start", color="#415265", weight="400"):
        element(
            "text",
            x=x,
            y=y,
            font_size=size,
            text_anchor=anchor,
            fill=color,
            font_weight=weight,
        ).text = str(value)

    def line(a, b, c, d, color="#e1e8ef", thick=1, dash=""):
        attrs = {"stroke_dasharray": dash} if dash else {}
        element(
            "line", x1=a, y1=b, x2=c, y2=d, stroke=color, stroke_width=thick, **attrs
        )

    element("rect", x=0, y=0, width=width, height=height, fill="#ffffff")
    text(24, 34, title, 23, color="#182b42", weight="600")
    text(
        24,
        58,
        "One initial build and three follow-up edits per agent. Each line starts at submission.",
        15,
    )
    for i, (mode, (name, color, dash)) in enumerate(modes.items()):
        a = 26 + i * 299
        line(a, 86, a + 39, 86, color, 3, dash)
        text(
            a + 49,
            91,
            f"{name}  ·  {intervals[mode][-1]:.1f} min",
            16,
            color=color,
            weight="600",
        )
    for pos in range(0, limit + 1, tick):
        line(x(pos), top, x(pos), bottom)
        text(x(pos), bottom + 24, str(pos), anchor="middle")
    for count in range(0, 81, 20):
        line(left, y(count), right, y(count), "#b9c7d6" if count == 0 else "#e1e8ef")
        text(left - 14, y(count) + 5, count, anchor="end")
    text(
        (left + right) / 2,
        height - 12,
        "Elapsed minutes, including queue time and retries",
        15,
        "middle",
    )
    for mode, (_, color, dash) in modes.items():
        coords = [f"M{left},{bottom}"]
        for i, minute in enumerate(intervals[mode], 1):
            coords.append(f"H{x(minute)}V{y(i)}")
        attrs = {"stroke_dasharray": dash} if dash else {}
        element(
            "path",
            d=" ".join(coords),
            fill="none",
            stroke=color,
            stroke_width=2.7,
            **attrs,
        )
        element("circle", cx=x(intervals[mode][-1]), cy=top, r=4.3, fill=color)
    ET.indent(svg)
    ET.ElementTree(svg).write(output, encoding="utf-8", xml_declaration=True)
    parsed = ET.parse(output)
    lines = parsed.findall("{http://www.w3.org/2000/svg}path")
    assert len(lines) == 3 and all(line.attrib["d"].count("V") == 80 for line in lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="Verified stream evidence directory"
    )
    args = parser.parse_args()
    draw(args.directory, args.directory / "throughput.svg")
