#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Aggregate the chair's battery logs into run statistics and one HTML report.

    uv run scripts/battery_report.py <logs or dirs>... [-o battery_report.html] [--runs-csv runs.csv]

Reads the daily CSVs scripts/battery_logger.py writes on the Jetson (directories are searched for
*.csv), from any number of days and copies. Duplicate samples, e.g. from two copies of the same day,
are dropped.

A run is a stretch of samples no more than --gap seconds apart: the MIB publishes only while the
chair is on, so a run is the chair being on. Runs shorter than --min-run are counted but left out of
the statistics (a power blip, a reboot). Voltages are medians over a minute, so the sag under a
move doesn't read as the battery: start and end are the first and last minute's medians, low is the
lowest 10 s median. Drop rate is (start - end) per hour, for runs of 15 min or more; the
mean leaves out runs that end higher than they start (on charge).

The report is one self-contained file in Alex's style (assets in scripts/battery_report_assets/):
totals, run time per run, on time per day, every run's voltage, and a table of runs.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from math import ceil, floor
from pathlib import Path
from typing import Iterable, NamedTuple

ASSETS = Path(__file__).resolve().parent / "battery_report_assets"
GAP_S = 120.0
MIN_RUN_S = 120.0
EDGE_S = 60.0  # start and end voltage: median over this much of each end of a run
LOW_WINDOW_S = 10.0  # low voltage: lowest median over windows this long
RATE_MIN_S = 15 * 60.0  # drop rate only for runs at least this long
RISING_V = 0.3  # a run that ends this much above its start is flagged: on charge?
CHART_POINTS = 240
BAR_RUNS = 40  # the run-time bars show this many of the latest runs


class Sample(NamedTuple):
    t: float  # unix seconds, when the Jetson received it
    v: float  # volts
    local: datetime  # t in the Jetson's local time (from time_local)


@dataclass
class Run:
    samples: list[Sample]

    @property
    def start(self) -> datetime:
        return self.samples[0].local

    @property
    def end(self) -> datetime:
        return self.samples[-1].local

    @property
    def duration_s(self) -> float:
        return self.samples[-1].t - self.samples[0].t

    def _median_between(self, t0: float, t1: float) -> float:
        return statistics.median(s.v for s in self.samples if t0 <= s.t <= t1)

    @property
    def v_start(self) -> float:
        t0 = self.samples[0].t
        return self._median_between(t0, t0 + EDGE_S)

    @property
    def v_end(self) -> float:
        t1 = self.samples[-1].t
        return self._median_between(t1 - EDGE_S, t1)

    @property
    def v_low(self) -> float:
        return min(windowed_medians(self.samples, LOW_WINDOW_S))

    @property
    def drop_per_hour(self) -> float | None:
        if self.duration_s < RATE_MIN_S:
            return None
        return (self.v_start - self.v_end) / (self.duration_s / 3600.0)

    @property
    def note(self) -> str:
        if self.v_end - self.v_start > RISING_V:
            return "rising: on charge?"
        return ""


class Loaded(NamedTuple):
    samples: list[Sample]
    files: int
    bad_rows: int
    other_files: int = 0  # CSVs without the logger's columns, e.g. a --runs-csv output


def csv_paths(inputs: Iterable[Path]) -> list[Path]:
    """Every CSV named, and every *.csv under each directory named, sorted and de-duplicated."""
    found: set[Path] = set()
    for p in inputs:
        if p.is_dir():
            found.update(q.resolve() for q in p.rglob("*.csv"))
        elif p.is_file():
            found.add(p.resolve())
        else:
            raise FileNotFoundError(p)
    return sorted(found)


def parse_row(row: dict[str, str]) -> Sample | None:
    """A sample from one CSV row, or None if the row is malformed."""
    try:
        t = float(row["unix_s"])
        v = float(row["voltage_v"])
    except (KeyError, TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    try:
        local = datetime.fromisoformat(row.get("time_local") or "")
        if local.tzinfo is None:
            raise ValueError
    except ValueError:
        local = datetime.fromtimestamp(t).astimezone()
    return Sample(t, v, local)


def load(inputs: Iterable[Path]) -> Loaded:
    by_time: dict[float, Sample] = {}
    bad = files = other = 0
    for path in csv_paths(inputs):
        with open(path, newline="", encoding="ascii", errors="replace") as f:
            reader = csv.DictReader(f)
            if not {"unix_s", "voltage_v"} <= set(reader.fieldnames or ()):
                other += 1
                continue
            files += 1
            for row in reader:
                s = parse_row(row)
                if s is None:
                    bad += 1
                else:
                    by_time.setdefault(s.t, s)
    return Loaded(sorted(by_time.values()), files, bad, other)


def split_runs(samples: list[Sample], gap_s: float = GAP_S) -> list[Run]:
    runs: list[Run] = []
    for s in samples:
        if runs and s.t - runs[-1].samples[-1].t <= gap_s:
            runs[-1].samples.append(s)
        else:
            runs.append(Run([s]))
    return runs


def windowed_medians(samples: list[Sample], window_s: float) -> list[float]:
    """Medians of consecutive windows of `window_s` from the first sample; empty windows skipped."""
    buckets: dict[int, list[float]] = defaultdict(list)
    t0 = samples[0].t
    for s in samples:
        buckets[int((s.t - t0) // window_s)].append(s.v)
    return [statistics.median(buckets[k]) for k in sorted(buckets)]


def on_time_per_day(samples: list[Sample], gap_s: float = GAP_S) -> dict[str, float]:
    """Seconds the chair was on per local calendar day: the gaps of at most gap_s between
    consecutive samples, each counted on the earlier sample's day."""
    days: dict[str, float] = defaultdict(float)
    for a, b in zip(samples, samples[1:]):
        if b.t - a.t <= gap_s:
            days[a.local.strftime("%Y-%m-%d")] += b.t - a.t
    return dict(sorted(days.items()))


def chart_series(run: Run, points: int = CHART_POINTS) -> tuple[list[float], float]:
    """The run's voltage as `points` (or fewer) evenly spaced medians, and the spacing in seconds.
    An empty bucket repeats the one before it."""
    width = max(run.duration_s / points, LOW_WINDOW_S)
    t0 = run.samples[0].t
    buckets: dict[int, list[float]] = defaultdict(list)
    for s in run.samples:
        buckets[int((s.t - t0) // width)].append(s.v)
    values: list[float] = []
    for k in range(max(buckets) + 1):
        values.append(statistics.median(buckets[k]) if k in buckets else values[-1])
    if len(values) == 1:
        values.append(values[0])
    return [round(v, 3) for v in values], width


def nice_ticks(lo: float, hi: float) -> list[float]:
    """3 to 6 round ticks spanning [lo, hi]."""
    if hi - lo < 0.2:
        lo, hi = lo - 0.1, hi + 0.1
    for step in (0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 20):
        if (hi - lo) / step <= 5:
            break
    a, b = floor(lo / step) * step, ceil(hi / step) * step
    n = round((b - a) / step)
    return [round(a + i * step, 2) for i in range(n + 1)]


def fmt_duration(seconds: float) -> str:
    m = round(seconds / 60)
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def fmt_opt(x: float | None) -> str:
    return "-" if x is None else f"{x:.2f}"


def fmt_when(d: datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M")


# ------------------------------------------------------------------ report


def summary(
    runs: list[Run], short: list[Run], days: dict[str, float], loaded: Loaded
) -> dict:
    durations = [r.duration_s for r in runs]
    # A run on charge isn't discharge: leave it out of the mean.
    rates = [
        r.drop_per_hour for r in runs if r.drop_per_hour is not None and not r.note
    ]
    low = min(runs, key=lambda r: r.v_low) if runs else None
    return {
        "runs": len(runs),
        "short_runs": len(short),
        "samples": len(loaded.samples),
        "files": loaded.files,
        "bad_rows": loaded.bad_rows,
        "total_on_s": sum(durations),
        "mean_run_s": statistics.mean(durations) if durations else None,
        "median_run_s": statistics.median(durations) if durations else None,
        "longest_run_s": max(durations) if durations else None,
        "mean_drop_v_per_h": statistics.mean(rates) if rates else None,
        "rate_runs": len(rates),
        "lowest_v": low.v_low if low else None,
        "lowest_when": fmt_when(low.start) if low else None,
        "days": len(days),
    }


def runs_table_rows(runs: list[Run]) -> list[dict]:
    return [
        {
            "run": i + 1,
            "start": fmt_when(r.start),
            "end": fmt_when(r.end),
            "duration_min": round(r.duration_s / 60, 1),
            "v_start": round(r.v_start, 2),
            "v_end": round(r.v_end, 2),
            "v_low": round(r.v_low, 2),
            "drop_v": round(r.v_start - r.v_end, 2),
            "drop_v_per_h": None
            if r.drop_per_hour is None
            else round(r.drop_per_hour, 2),
            "samples": len(r.samples),
            "note": r.note,
        }
        for i, r in enumerate(runs)
    ]


def write_runs_csv(path: Path, runs: list[Run]) -> None:
    rows = runs_table_rows(runs)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["start"])
        w.writeheader()
        w.writerows(rows)


def render_html(
    runs: list[Run], short: list[Run], days: dict[str, float], loaded: Loaded
) -> str:
    s = summary(runs, short, days, loaded)
    esc = html.escape
    first = loaded.samples[0].local if loaded.samples else None
    last = loaded.samples[-1].local if loaded.samples else None
    span = f"{first:%Y-%m-%d} to {last:%Y-%m-%d}" if first else "no samples"

    def tile(label: str, value: str, unit: str, sub: str) -> str:
        return (
            f'<div class="ax-tile"><div class="ax-label">{esc(label)}</div>'
            f'<div class="ax-value">{esc(value)}<small>{esc(unit)}</small></div>'
            f'<div class="ax-sub">{esc(sub)}</div></div>'
        )

    def dur_tile(label: str, secs: float | None, sub: str) -> str:
        if secs is None:
            return tile(label, "-", "", sub)
        if secs >= 3600:
            return tile(label, f"{secs / 3600:.1f}", "h", sub)
        return tile(label, f"{secs / 60:.0f}", "min", sub)

    tiles = "".join(
        [
            tile(
                "Runs",
                str(s["runs"]),
                "",
                f"{s['short_runs']} under {MIN_RUN_S / 60:.0f} min left out",
            ),
            dur_tile(
                "Mean run time",
                s["mean_run_s"],
                "-"
                if s["median_run_s"] is None
                else f"median {fmt_duration(s['median_run_s'])} · longest {fmt_duration(s['longest_run_s'])}",
            ),
            dur_tile("Total on time", s["total_on_s"], f"over {s['days']} days"),
            tile(
                "Mean drop rate",
                "-"
                if s["mean_drop_v_per_h"] is None
                else f"{s['mean_drop_v_per_h']:.2f}",
                "V/h",
                f"{s['rate_runs']} runs of 15 min or more, not on charge",
            ),
            tile(
                "Lowest voltage",
                "-" if s["lowest_v"] is None else f"{s['lowest_v']:.2f}",
                "V",
                s["lowest_when"] or "-",
            ),
        ]
    )

    all_v = [v for r in runs for v in chart_series(r)[0]]
    y_ticks = nice_ticks(min(all_v), max(all_v)) if all_v else [0, 1]
    charts = []
    for i, r in enumerate(runs):
        values, width = chart_series(r)
        charts.append({"id": f"run{i}", "values": values, "step_min": width / 60})
    run_panels = "".join(
        f'<div class="ax-panel"><h2>Run {i + 1} · {esc(fmt_when(r.start))}</h2>'
        f'<div class="ax-cap">{esc(fmt_duration(r.duration_s))} · {r.v_start:.2f} V to {r.v_end:.2f} V'
        f"{' · ' + esc(r.note) if r.note else ''}</div>"
        f'<svg id="run{i}"></svg></div>'
        for i, r in reversed(list(enumerate(runs)))
    )
    # Run numbers, not start times: the chart leaves 78 px for labels. The table has the times.
    bars = [[str(i + 1), round(r.duration_s / 60, 1)] for i, r in enumerate(runs)][
        -BAR_RUNS:
    ]
    day_bars = [[d[5:], round(secs / 3600, 2)] for d, secs in days.items()]
    rows = "".join(
        "<tr>"
        f'<td class="num">{row["run"]}</td><td class="time">{esc(row["start"])}</td><td class="time">{esc(row["end"])}</td>'
        f'<td class="num">{row["duration_min"]:.1f}</td><td class="num">{row["v_start"]:.2f}</td>'
        f'<td class="num">{row["v_end"]:.2f}</td><td class="num">{row["v_low"]:.2f}</td>'
        f'<td class="num">{row["drop_v"]:.2f}</td>'
        f'<td class="num">{fmt_opt(row["drop_v_per_h"])}</td>'
        f'<td class="num">{row["samples"]}</td><td>{esc(row["note"])}</td>'
        "</tr>"
        for row in reversed(runs_table_rows(runs))
    )
    data = json.dumps(
        {"charts": charts, "yTicks": y_ticks, "bars": bars, "dayBars": day_bars},
        separators=(",", ":"),
    )
    css = (ASSETS / "tokens.css").read_text()
    # Inlined into <script>: a "</script>" anywhere in it (ax-charts.js has one in a comment) would end the tag.
    js = (ASSETS / "ax-charts.js").read_text().replace("</", "<\\/")
    data = data.replace("</", "<\\/")
    empty = '<p class="ax-cap">No runs in these logs.</p>' if not runs else ""
    bad = f"<span>{s['bad_rows']} bad rows skipped</span>" if s["bad_rows"] else ""
    if loaded.other_files:
        bad += f"<span>{loaded.other_files} other CSVs ignored</span>"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chair battery · {esc(span)}</title>
<link href="https://fonts.googleapis.com/css2?family=Roboto:wght@400;500;700&family=Roboto+Condensed:wght@500;700&family=Roboto+Mono:wght@400;500;700&display=swap" rel="stylesheet">
<style>
{css}
body {{ margin: 0; }}
.two {{ grid-template-columns: 1fr 1fr; }}
.runs {{ grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); }}
.notes p {{ color: var(--ax-muted); max-width: 820px; }}
</style>
<script>
{js}
</script>
</head>
<body class="ax">
<main class="ax-page" data-pagefind-body>
  <header class="ax-mast">
    <div>
      <h1>Chair battery</h1>
      <div class="ax-meta"><span>{esc(span)}</span><span>{s["files"]} files</span><span>{s["samples"]} samples</span>{bad}<span>generated {datetime.now():%Y-%m-%d %H:%M}</span></div>
    </div>
  </header>
  <section class="ax-tiles">{tiles}</section>
  {empty}
  <section class="ax-grid two">
    <div class="ax-panel"><h2>Run time per run</h2><div class="ax-cap">Each time the chair was on, by run number{" (the latest " + str(BAR_RUNS) + ")" if len(runs) > BAR_RUNS else ""}</div><svg id="bars"></svg></div>
    <div class="ax-panel"><h2>On time per day</h2><div class="ax-cap">Hours the MIB was publishing, by the Jetson's calendar day</div><svg id="days"></svg></div>
  </section>
  <section class="ax-grid runs">{run_panels}</section>
  <section class="ax-panel">
    <h2>Runs</h2>
    <div class="ax-cap">Newest first. Voltages are 1 min medians at each end; low is the lowest 10 s median</div>
    <table>
      <thead><tr><th class="num">Run</th><th>Start</th><th>End</th><th class="num">Minutes</th><th class="num">Start, V</th><th class="num">End, V</th><th class="num">Low, V</th><th class="num">Drop, V</th><th class="num">Drop, V/h</th><th class="num">Samples</th><th>Note</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </section>
  <section class="notes">
    <p>A run is a stretch of samples no more than {GAP_S:.0f} s apart: the MIB publishes /base/battery_state only while the chair is on. Runs under {MIN_RUN_S / 60:.0f} min are left out. Voltage is the MCP266 controllers' reading of the main battery, so it sags while the motors draw current; the medians keep that sag out of start, end and low. There is no charge percentage: nothing maps this pack's voltage to charge yet.</p>
  </section>
</main>
<script>
const D = {data};
const maxOf = rows => Math.max(1, ...rows.map(r => r[1]));
const tickSet = m => {{ const s = m <= 5 ? 1 : m <= 20 ? 5 : m <= 60 ? 15 : m <= 180 ? 30 : 60; const top = Math.ceil(m / s) * s; return {{ top, ticks: [0, top / 2, top] }}; }};
if (D.bars.length) {{ const t = tickSet(maxOf(D.bars)); axBars(document.getElementById('bars'), {{ rows: D.bars, max: t.top, ticks: t.ticks, unit: 'min', width: 520, xLabel: 'Run time, min', yLabel: 'Run' }}); }}
if (D.dayBars.length) {{ const m = maxOf(D.dayBars), top = Math.ceil(m); axBars(document.getElementById('days'), {{ rows: D.dayBars, max: top, ticks: [0, top / 2, top], unit: 'h', width: 520, xLabel: 'On time, h', yLabel: 'Day' }}); }}
for (const c of D.charts) {{
  const n = c.values.length;
  axLine(document.getElementById(c.id), {{
    series: [{{ name: 'Battery', values: c.values }}], yTicks: D.yTicks, unit: 'V', width: 420, height: 220,
    x: i => (i * c.step_min).toFixed(0) + ' min', xTicks: [0, Math.round((n - 1) / 2), n - 1],
    xLabel: 'Time since run start, min', yLabel: 'Battery voltage, V' }});
}}
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "inputs", nargs="+", type=Path, help="log CSVs or directories of them"
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=Path("battery_report.html")
    )
    parser.add_argument("--runs-csv", type=Path, help="also write one row per run here")
    parser.add_argument(
        "--gap",
        type=float,
        default=GAP_S,
        help="seconds without a sample that end a run",
    )
    parser.add_argument(
        "--min-run",
        type=float,
        default=MIN_RUN_S,
        help="seconds; shorter runs are left out",
    )
    args = parser.parse_args(argv)

    try:
        loaded = load(args.inputs)
    except FileNotFoundError as e:
        print(f"no such file or directory: {e}", file=sys.stderr)
        return 2
    all_runs = split_runs(loaded.samples, args.gap)
    runs = [r for r in all_runs if r.duration_s >= args.min_run]
    short = [r for r in all_runs if r.duration_s < args.min_run]
    days = on_time_per_day(loaded.samples, args.gap)

    args.output.write_text(render_html(runs, short, days, loaded))
    if args.runs_csv:
        write_runs_csv(args.runs_csv, runs)

    s = summary(runs, short, days, loaded)
    print(
        f"{s['files']} files, {s['samples']} samples, {s['bad_rows']} bad rows", end=""
    )
    print(f", {loaded.other_files} other CSVs ignored" if loaded.other_files else "")
    print(
        f"{s['runs']} runs ({s['short_runs']} short ones left out) over {s['days']} days"
    )
    if runs:
        print(
            f"run time: mean {fmt_duration(s['mean_run_s'])}, median {fmt_duration(s['median_run_s'])}, "
            f"longest {fmt_duration(s['longest_run_s'])}; total on {fmt_duration(s['total_on_s'])}"
        )
        if s["mean_drop_v_per_h"] is not None:
            print(
                f"drop rate: mean {s['mean_drop_v_per_h']:.2f} V/h over {s['rate_runs']} runs"
            )
        print(f"lowest: {s['lowest_v']:.2f} V in the run starting {s['lowest_when']}")
    print(f"report: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
