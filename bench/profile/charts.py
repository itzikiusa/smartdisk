#!/usr/bin/env python3
"""Generate the README figures from the reviewed benchmark bundle.

Run python3 -B bench/profile/charts.py to refresh the SVGs, or add --check
to verify the committed files without rewriting them. No network or fonts
outside the reader's system are needed.
"""
import argparse
from dataclasses import dataclass
from html import escape
from math import isclose, isfinite
from pathlib import Path
from statistics import median

from publish import load_snapshot


HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parents[1] / "docs" / "benchmarks"
# Group the engines in the same order for each codec, independent of trial order.
LAYOUTS = ("APFS", "Rust · LZMesh", "Blood · LZMesh", "Rust · LZBitmap", "Blood · LZBitmap")
WIDTH = 720
LIMIT = 5
# Light and dark inks on opaque backgrounds, including when embedded as images.
PALETTE = {
    "paper": ("#ffffff", "#121b25"), "line": ("#dce3ea", "#344353"),
    "ink": ("#15283c", "#f4f7fb"), "muted": ("#506478", "#b1c2d2"),
    "native": ("#53677c", "#a9bed2"), "rust": ("#007464", "#60dfc1"),
    "blood": ("#285dbc", "#91baff"), "over": ("#a63d11", "#ffb586"),
    "shade": ("#fff5ed", "#30221e"), "track": ("#e3eaf0", "#304153"),
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


@dataclass(frozen=True)
class Layout:
    name: str
    color: str
    host: float
    ratio: float
    seconds: float
    edits: tuple
    changes: tuple


def layouts(data):
    """Check the dashboard figures against the independent per-edit display."""
    require(data["live"] is False and not data.get("warnings"), "expected completed measurements")
    times, storage, _, pairs = data["joint"]
    names = pairs["columns"][1:]
    require(len(names) == len(LAYOUTS) and set(names) == set(LAYOUTS) and
            [s["label"] for s in data["day"]] == [s[0] for s in times["rows"]] ==
            [s[0] for s in storage["rows"]] == names and
            [r[0] for r in pairs["rows"]] == [str(i) for i in range(1, 11)] and
            all(len(r) == 6 for r in pairs["rows"]), "incomplete matched layouts")
    result = []
    for key in LAYOUTS:
        i = names.index(key)
        plan, size, timing = data["day"][i], storage["rows"][i], times["rows"][i]
        host, gain, total = float(size[3]), plan["ratio"], plan["total"]
        rows = [tuple(map(float, r[i + 1].split(" · "))) for r in pairs["rows"]]
        require(all(len(row) == 2 and all(isfinite(x) and x > 0 for x in row) for row in rows)
                and all(type(x) in (int, float) and isfinite(x) and x > 0 for x in (host, gain, total)),
                "invalid allocation or duration")
        edits, hits = zip(*rows)
        require(size[4] == f"{gain:.2f}×" and timing[7] == f"{total:.2f}" and
                isclose(total, 10 * (plan["edit"] + plan["warm"])) and
                abs(sum(edits) + sum(hits) - total) <= .010001 and
                abs(median(edits) - float(timing[2])) <= .001001, "inconsistent build totals")
        native = result[0] if result else None
        reference = native.edits if native else edits
        changes = tuple(100 * (value / base - 1) for value, base in zip(edits, reference))
        # Per-edit seconds are published to milliseconds, store sizes to 0.01 GB.
        # Do not infer a threshold crossing if that rounding could reverse it.
        require(all(abs(value - (1 + LIMIT / 100) * base) > .001025 for value, base in zip(edits, reference)),
                "rounded pair is too close to the limit")
        misses = [index for index, x in enumerate(changes, 1) if x > LIMIT]
        require([r["index"] for r in plan["slow"]] == misses and
                all(abs(r["native"] - reference[r["index"] - 1]) <= .000501 and
                    abs(r["seconds"] - edits[r["index"] - 1]) <= .000501 for r in plan["slow"]) and
                (not native or timing[4] == f"{10 - len(misses)}/10") and
                (not native or abs(median(changes) - float(timing[3][:-1])) <= .07),
                "inconsistent matched edit measurements")
        if native:
            require(abs(gain * host - native.host) <= .005001 * (gain + 1), "inconsistent space gain")
        else:
            require(gain == 1, "wrong storage reference")
        result.append(Layout("Native APFS" if not native else key, key.split()[0].lower() if native else "native",
                             host, gain, total, edits, changes))
    return result


class Figure:
    def __init__(self, height, heading, description, subtitle):
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="{height * 1.25:g}" '
            f'viewBox="0 0 {WIDTH} {height}" role="img" aria-labelledby="title desc">',
            f'<title id="title">{escape(heading)}</title>',
            f'<desc id="desc">{escape(description)}</desc>',
            '<style>',
            'text{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;'
            'font-variant-numeric:tabular-nums}',
            '@media (max-width:550px){text{font-size:21px}text[font-size="27"]{font-size:30px}'
            'text[font-size="15"]{font-size:18px}}',
            '@media (prefers-color-scheme:dark){',
            *(f'.{key}{{fill:{dark}}}' for key, (_, dark) in PALETTE.items()),
            '}',
            '</style>',
        ]
        self.rect(0, 0, WIDTH, height, "line", 16)
        self.rect(1, 1, WIDTH - 2, height - 2, "paper", 15)
        self.text(26, 41, heading, 27, 700)
        self.text(26, 70, subtitle, 18, 400, "muted")

    @staticmethod
    def paint(color):
        return f'class="{color}" fill="{PALETTE[color][0]}"'

    def text(self, x, y, value, size=18, weight=500, color="ink", anchor="start"):
        self.parts.append(f'<text x="{x:g}" y="{y:g}" font-size="{size:g}" font-weight="{weight}" '
                          f'text-anchor="{anchor}" {self.paint(color)}>{escape(value)}</text>')

    def rect(self, x, y, w, h, color, radius=0):
        self.parts.append(f'<rect x="{x:g}" y="{y:g}" width="{w:.3f}" height="{h:g}" rx="{radius:g}" '
                          f'{self.paint(color)}/>')

    def marker(self, x, y, color, title):
        if color == "over":
            shape = f'path d="M{x:g} {y-6.5:g}l6.5 6.5 -6.5 6.5 -6.5 -6.5Z"'
        else:
            shape = f'circle cx="{x:g}" cy="{y:g}" r="4.25"'
        self.parts.append(f'<{shape} {self.paint(color)}><title>{escape(title)}</title></{shape.split()[0]}>')

    def svg(self):
        return "\n".join([*self.parts, "</svg>", ""])


def change(value):
    return f"{value:+.1f}%".replace("-", "−")


def builds(rows):
    details = " ".join(f"{r.name} used {r.host:.2f} GB and took {r.seconds:.2f} seconds." for r in rows)
    chart = Figure(436, "Disk use and build time", details,
                   "10 Rust edits and 10 unchanged builds. Cold build excluded.")
    for x, title, anchor in ((26, "Setup", "start"), (222, "Host disk", "start"), (428, "Gain", "end"),
                             (467, "Total wait", "start"), (694, "Change", "end")):
        chart.text(x, 111, title, 16, 600, "muted", anchor)
    chart.rect(26, 123, 668, 1, "line")
    for i, row in enumerate(rows):
        y = 153 + i * 51
        chart.text(26, y + 5, row.name, 19, 600)
        relative = change(100 * (row.seconds / rows[0].seconds - 1)) if i else "Baseline"
        for x, w, value, top, label, note in (
            (222, 206, row.host, max(r.host for r in rows), f"{row.host:.2f} GB", f"{row.ratio:.2f}×"),
            (467, 227, row.seconds, max(r.seconds for r in rows), f"{row.seconds:.2f} s", relative)
        ):
            chart.text(x, y, label, 19, 600)
            chart.text(x + w, y, note, 17, 600, row.color, "end")
            chart.rect(x, y + 9, w, 9, "track", 3)
            chart.rect(x, y + 9, w * value / top, 9, row.color, 3)
    chart.rect(26, 391, 668, 1, "line")
    chart.text(26, 419, "The active package and its incremental files stayed on APFS.", 17, 400, "muted")
    return chart.svg()


def packed_points(values):
    """Stagger coincident dots vertically. Preserve the horizontal measurement."""
    occupied = []
    for position in values:
        for offset in (0, -10, 10, -20, 20):
            if all((x - position)**2 + (offset - y)**2 >= 100 for x, y in occupied):
                occupied.append((position, offset))
                break
        else:
            raise ValueError("edit markers need more room")
    return occupied


def edits(rows):
    details = "Each point compares one edit with its native APFS time. Changes by edit in order. " + " ".join(
        f'{row.name} ' + ", ".join(map(change, row.changes)) + "." for row in rows[1:])
    counts = {sum(x <= LIMIT for x in row.changes) for row in rows[1:]}
    require(len(counts) == 1, "the layouts need separate threshold summaries")
    chart = Figure(436, "Edit time relative to native APFS", details,
                   f"Each setup met the +{LIMIT}% time limit on {counts.pop()} of 10 matched edits.")
    left, right, top, bottom = 215, 681, 128, 376

    def x(pct):
        require(-25 <= pct <= 40, "adjust the displayed change range")
        return left + (right - left) * (pct + 25) / 65

    chart.rect(x(LIMIT), top, right - x(LIMIT), bottom - top, "shade")
    for tick in (-20, -10, 0, 20, 30, 40):
        chart.rect(x(tick) - .6, top, 1.2, bottom - top, "native" if not tick else "line")
        label = f"{tick:+d}%".replace("-", "−") if tick else "0%"
        chart.text(x(tick) if tick else x(0) - 5, 114, label, 15, 500, "muted", "middle")
    chart.text(x(LIMIT) + 5, 114, f"+{LIMIT}%", 15, 700, "over", "middle")
    for y in range(top, bottom, 9):
        chart.rect(x(LIMIT) - 1, y, 2, min(5, bottom - y), "over")
    for j in range(5):
        chart.rect(26, top + 62 * j, 668, 1, "line")
    for i, row in enumerate(rows[1:]):
        y = top + 31 + 62 * i
        chart.text(26, y - 6, row.name, 19, 600)
        chart.text(26, y + 20, change(median(row.changes)) + " median", 16, 500, "muted")
        dots = packed_points(map(x, row.changes))
        for n, ((cx, dy), delta) in enumerate(zip(dots, row.changes)):
            tooltip = (f"{row.name}, edit {n + 1}. {row.edits[n]:.3f} s vs {rows[0].edits[n]:.3f} s "
                       f"on native APFS ({change(delta)}).")
            chart.marker(cx, y + dy, "over" if delta > LIMIT else row.color, tooltip)
            if delta > LIMIT:
                flip = delta > 28
                chart.text(cx + (-12 if flip else 12), y + dy + 6, change(delta), 17, 650, "over",
                           "end" if flip else "start")
    chart.marker(32, 407, "native", "Within the time limit")
    chart.text(46, 413, "Within limit", 17)
    chart.marker(182, 407, "over", "Above the time limit")
    chart.text(196, 413, "Over limit", 17)
    chart.text(694, 413, "Negative values mean faster builds.", 17, 400, "muted", "end")
    return chart.svg()


def savings(data):
    """Build panels give rounded allocations. The media panel also gives signed savings."""
    tables = {t["title"]: t for t in data["tables"]}
    engines = ("Rust", "Blood")
    real = []
    for label, name, field, precision in (
        ("Go tools cache", "Go standard library and tools across six rotations", "Host MB", .1),
        ("15 Rust builds kept", "Space and CPU across 15 checkouts", "Host GB", .01),
        ("1 Rust build + tests", "Retained space and helper cost for one checkout", "Tested GB", .01),
    ):
        columns, rows = tables[name]["columns"], tables[name]["rows"]
        require([r[0] for r in rows] == ["APFS", *engines], "unexpected build storage rows")
        native, *stores = [float(r[columns.index(field)]) for r in rows]
        require(native > 0 and all(host > 0 for host in stores), "invalid build allocation")
        for row, host in zip(rows[1:], stores):
            gain = float(row[columns.index("Gain")].removesuffix("×"))
            # The allocations and the independently calculated ratio are rounded.
            require(abs(native - gain * host) <= .005 * host + precision * (1 + gain) / 2 + .00001,
                    "inconsistent build storage ratio")
        real.append((label, *(100 * (1 - host / native) for host in stores)))

    panel = data["media"][0]
    require(panel["columns"][:6] == ["Sample", "Engine", "APFS MB", "Store MB", "Gain", "Saved"],
            "unexpected media table")
    samples, sizes = [], []
    for label in ("H.264 video", "JPEG images", "PNG images", "ZIP game assets"):
        rows = [r for r in panel["rows"] if r[0] == label]
        require([r[1] for r in rows] == list(engines) and rows[0][2] == rows[1][2],
                "unpaired synthetic samples")
        native = float(rows[0][2])
        require(10 <= native <= 53, "expected small media samples")
        sizes.append(native)
        values = []
        for row in rows:
            host = float(row[3])
            saved = float(row[5].removesuffix("%"))
            # Preserve savings calculated before rounding the two MB columns.
            lower = 100 * (1 - (host + .005) / (native - .005))
            upper = 100 * (1 - (host - .005) / (native + .005))
            require(host > 0 and lower - .05 <= saved <= upper + .05, "inconsistent media savings")
            values.append(saved)
        samples.append((label, *values))
    return real, samples, f"{min(sizes):.0f}–{max(sizes):.0f} MB"


def workloads(data):
    real, samples, size = savings(data)
    description = "Positive values are savings and negative values mean extra disk use. " + " ".join(
        f"{title}. " + " ".join(f"{label} measured {change(a)} for Rust and {change(b)} for Blood."
                               for label, a, b in rows)
        for title, rows in (("Real builds including 15 retained Rust builds", real),
                            ("Small synthetic media samples", samples)))
    chart = Figure(468, "Disk space saved vs native APFS", description,
                   "Rust is the top bar. Negative values mean extra disk use.")
    zero, scale = 268, 3.1
    chart.text(26, 109, "Real builds", 18, 700)
    chart.text(26, 263, "Small synthetic samples · " + size + " on APFS", 18, 700)
    for x, engine in ((602, "Rust"), (694, "Blood")):
        chart.text(x, 109, engine, 18, 700, engine.lower(), "end")
    for tick in (-10, 0, 20, 40, 60, 80):
        chart.text(zero + tick * scale, 109, f"{tick}%".replace("-", "−"),
                   15, 500, "muted", "end" if tick < 0 else "middle")
    for top, rows in ((121, real), (275, samples)):
        height = len(rows) * 38
        chart.rect(zero - 10 * scale, top, 10 * scale, height, "shade")
        for tick in (-10, 0, 20, 40, 60, 80):
            chart.rect(zero + tick * scale - .65, top, 1.3, height, "line" if tick else "native")
        for i, (name, rust, blood) in enumerate(rows):
            y = top + i * 38
            chart.rect(26, y, 668, 1, "line")
            chart.text(26, y + 26, name, 18, 500)
            for value, color, offset, x in ((rust, "rust", 8, 602), (blood, "blood", 21, 694)):
                require(-10 <= value <= 80, "adjust the savings chart range")
                chart.rect(zero + min(0, value) * scale, y + offset, abs(value) * scale, 10, color, 1)
                chart.text(x, y + 26, change(value), 18, 600, color, "end")
        chart.rect(26, top + height, 668, 1, "line")
    chart.text(26, 454, "Whole stores at checkpoint. Each sample used a fresh volume.", 17, 400, "muted")
    return chart.svg()


def figures(data):
    rows = layouts(data)
    return {"rust-builds.svg": builds(rows), "rust-edits.svg": edits(rows), "workloads.svg": workloads(data)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if checked-in charts differ")
    args = parser.parse_args()
    charts = figures(load_snapshot(HERE / "results.json.gz"))
    if not args.check:
        OUTPUT.mkdir(parents=True, exist_ok=True)
    for name, svg in charts.items():
        path = OUTPUT / name
        if args.check:
            require(path.read_bytes() == svg.encode("utf-8"), f"regenerate {name}")
        elif not path.exists() or path.read_bytes() != svg.encode("utf-8"):
            path.write_text(svg, encoding="utf-8")
        print(("Verified " if args.check else "Generated ") + name)


if __name__ == "__main__":
    main()
