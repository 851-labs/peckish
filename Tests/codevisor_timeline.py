"""Write a static, dependency-free SVG of measured completions for the benchmark report."""

import math


def elapsed(seconds):
    minutes, sec = divmod(round(seconds), 60)
    return f"{minutes}m {sec:02d}s"


def timeline(out, overview, agents):
    step = 5 if max(r["batch_wall_s"] for r in overview) <= 60 * 60 else 10
    end = math.ceil(max(r["batch_wall_s"] for r in overview) / (60 * step)) * step
    width, height = 884, 294

    def x(seconds):
        return round(56 + width * seconds / (60 * end), 2)

    def y(number):
        return round(384 - height * number / 20, 2)

    labels = ["Codevisor", "Peckish · full", "Peckish · affected"]
    shapes = [
        '<circle r="3.6"/>',
        '<rect x="-3.3" y="-3.3" width="6.6" height="6.6"/>',
        '<path d="M 0,-5 4.4,3 -4.4,3 Z"/>',
    ]
    summaries = []
    for label, batch in zip(labels, overview, strict=True):
        summaries.append(f"{label} finished after {elapsed(batch['batch_wall_s'])}")
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 986 452" role="img" '
        'aria-labelledby="title desc">',
        "<title id='title'>Jobs completed since all 20 worktrees requested a build</title>",
        "<desc id='desc'>" + ". ".join(summaries) + ".</desc>",
        """<style>
        svg {font-family:system-ui, Helvetica, sans-serif; font-size:15px; font-variant-numeric:tabular-nums}
        .paper {fill:#fff}
        text {fill:#485761}
        .key {fill:#16212a; font-size:16px; font-weight:600}
        .axis {font-size:13px; font-weight:500; letter-spacing:.15px}
        .grid {stroke:#dce2e4; stroke-width:1}
        .stock {color:#566274}
        .full {color:#1b55b8}
        .affected {color:#00795b}
        .step {fill:none; stroke:currentColor; stroke-width:2.5; stroke-linejoin:round}
        @media (prefers-color-scheme:dark) {
          .paper {fill:#161a20}
          text {fill:#bcc6d1}
          .key {fill:#f6f8fc}
          .grid {stroke:#323e49}
          .stock {color:#c2cbe0}
          .full {color:#8bbdff}
          .affected {color:#5fd9b3}
        }
        </style>""",
        '<rect width="986" height="452" class="paper"/>',
        '<text x="56" y="70" class="axis">Completed jobs</text>',
        '<text x="498" y="438" text-anchor="middle" class="axis">Minutes since submission</text>',
    ]
    for k in range(0, 21, 5):
        svg += [
            f'<path class="grid" d="M 56,{y(k)} h {width}"/>',
            f'<text x="41" y="{y(k) + 5}" text-anchor="end">{k}</text>',
        ]
    for minutes in range(0, end + 1, step):
        pos = x(minutes * 60)
        svg += [
            f'<path class="grid" d="M {pos},90 v {height}"/>',
            f'<text x="{pos}" y="409" text-anchor="middle">{minutes}</text>',
        ]
    for i, row in enumerate(overview):
        color = ["stock", "full", "affected"][i]
        left = [56, 331, 623][i]
        series = sorted(r["completion_s"] for r in agents if r["mode"] == row["mode"])
        assert len(series) == 20 and series[-1] == row["batch_wall_s"]
        line = f"M {x(0)},{y(0)}"
        dots = []
        for count, seconds in enumerate(series, 1):
            line += f" H {x(seconds)} V {y(count)}"
            dots.append(f'<g transform="translate({x(seconds)} {y(count)})">{shapes[i]}</g>')
        svg += [
            f'<g class="{color}" fill="currentColor">',
            f'<g transform="translate({left} 29)">',
            '<path d="M0,0 H30" class="step"/>',
            f'<g transform="translate(15 0)">{shapes[i]}</g>',
            f'<text x="40" y="5" class="key">{labels[i]} · {elapsed(series[-1])}</text></g>',
            f'<path class="step" d="{line}"/>',
            *dots,
            "</g>",
        ]
    svg.append("</svg>")
    out.write_text("\n".join(svg) + "\n")
