"""NOAA National Blend of Models (NBM) probabilistic max/min temperature forecasts.

Bulletins are archived on S3 exactly as issued, so a backtest sees only what was
knowable at the time. Two products are combined:

* NBP lists the *daytime* maximum (valid 00Z) and *overnight* minimum (valid 12Z).
* NBS lists temperatures every 3 hours.

Kalshi settles on the calendar day, midnight to midnight standard time. On a day when
a cold front passes, the high is often the leftover warmth at midnight, which NBP
never sees. So each forecast also carries the extreme of the hours NBP leaves out.
"""
from __future__ import annotations

import csv
import re
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

BUCKET = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
CYCLES = (1, 7, 13, 19)
# Bulletins land 65-80 minutes after the cycle hour. Assume 90 to be safe.
PUBLISH_LAG = timedelta(minutes=90)

_HEADER = re.compile(r"^\s*(\w{4})\s+NBM\s+\S*\s*NBP GUIDANCE\s+(\d+)/(\d+)/(\d{4})\s+(\d{2})00 UTC")
_ROWS = {"TXNMN": "mean", "TXNSD": "sd", "TXNP1": "p10", "TXNP5": "p50", "TXNP9": "p90"}


@dataclass(frozen=True)
class TempForecast:
    station: str
    kind: str  # "high" or "low"
    target: date  # local calendar day the high/low belongs to
    issued: datetime  # model cycle time, UTC
    mean: float
    sd: float
    # Extreme over the part of the calendar day outside NBP's window, if known.
    alt_mean: float | None = None
    alt_sd: float | None = None

    @property
    def available(self) -> datetime:
        return self.issued + PUBLISH_LAG


def _cells(line: str) -> list[int | None]:
    """Fixed width: a 6-character label, then 4 characters per value ('|' is padding)."""
    body = line[6:].rstrip().replace("|", " ")
    out: list[int | None] = []
    for i in range(0, len(body), 4):
        cell = body[i : i + 4].strip()
        out.append(int(cell) if re.fullmatch(r"-?\d+", cell) else None)
    return out


def parse_station_block(lines: list[str]) -> list[TempForecast]:
    m = _HEADER.match(lines[0])
    if not m:
        raise ValueError(f"not an NBP header: {lines[0]!r}")
    station, mo, dy, yr, hh = m.groups()
    issued = datetime(int(yr), int(mo), int(dy), int(hh), tzinfo=timezone.utc)
    rows = {ln[1:6].strip(): _cells(ln) for ln in lines[1:] if len(ln) > 7}
    fhr = rows.get("FHR")
    if not fhr or "TXNMN" not in rows:
        return []
    out = []
    for i, h in enumerate(fhr):
        vals = {n: (rows[r][i] if r in rows and i < len(rows[r]) else None) for r, n in _ROWS.items()}
        if h is None or vals["mean"] is None:
            continue
        valid = issued + timedelta(hours=h)
        if valid.hour == 0:
            kind, target = "high", valid.date() - timedelta(days=1)
        elif valid.hour == 12:
            kind, target = "low", valid.date()
        else:
            continue
        # SD is rounded to whole degrees; the 10-90 spread carries more detail.
        sds = []
        if vals["sd"] is not None:
            sds.append(float(vals["sd"]))
        if vals["p10"] is not None and vals["p90"] is not None:
            sds.append((vals["p90"] - vals["p10"]) / 2.563)
        if not sds:
            continue
        out.append(TempForecast(station, kind, target, issued, float(vals["mean"]),
                                max(0.8, sum(sds) / len(sds))))
    return out


def _block(raw: bytes, station: str) -> list[str]:
    """Bulletins are ~30 MB, so find stations by byte search instead of a regex."""
    i = raw.find(f"\n {station} ".encode())
    if i < 0:
        return []
    block = raw[i + 1 : i + 6000].decode("ascii", "replace").split("\n")
    end = next((k for k, ln in enumerate(block[1:], 1) if "GUIDANCE" in ln), len(block))
    return block[:end]


def parse_bulletin(raw: bytes, stations: Iterable[str]) -> list[TempForecast]:
    return [f for st in stations if (b := _block(raw, st)) for f in parse_station_block(b)]


def parse_temps(raw: bytes, station: str, issued: datetime) -> dict[datetime, tuple[float, float]]:
    """NBS: valid time -> (temperature, standard deviation). Columns are 3 wide after 5."""
    rows = {ln[1:4]: [ln[i : i + 3].strip() for i in range(5, len(ln.rstrip()), 3)]
            for ln in _block(raw, station)[1:]}
    out = {}
    for h, t, sd in zip(rows.get("FHR", []), rows.get("TMP", []), rows.get("TSD", [])):
        if h and t:
            out[issued + timedelta(hours=int(h))] = (float(t), float(sd or 3))
    return out


def uncovered_extreme(temps: dict[datetime, tuple[float, float]], kind: str, target: date,
                      utc_offset: int) -> tuple[float, float] | None:
    """Extreme over the calendar-day hours that NBP's max (12Z-06Z) or min (00Z-18Z) misses."""
    midnight = datetime(target.year, target.month, target.day, tzinfo=timezone.utc) - timedelta(
        hours=utc_offset)
    if kind == "high":
        a, b = midnight, midnight.replace(hour=12)
    else:
        a, b = midnight.replace(hour=18), midnight + timedelta(days=1)
    times = sorted(temps)
    if not times or times[0] > a or times[-1] < b:
        return None

    def at(t: datetime) -> tuple[float, float]:
        lo = max(x for x in times if x <= t)
        hi = min(x for x in times if x >= t)
        w = (t - lo) / (hi - lo) if hi > lo else 0.0
        return tuple(x + w * (y - x) for x, y in zip(temps[lo], temps[hi]))

    pts = [at(a), at(b), *(temps[t] for t in times if a < t < b)]
    return (max if kind == "high" else min)(pts)


def _get(client: httpx.Client, day: date, cycle: int, product: str) -> bytes | None:
    url = f"{BUCKET}/blend.{day:%Y%m%d}/{cycle:02d}/text/blend_{product}tx.t{cycle:02d}z"
    for attempt in range(4):
        try:
            r = client.get(url)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.content
        except httpx.HTTPError:
            if attempt == 3:
                raise
            time.sleep(2**attempt)
    return None


def fetch_cycle(day: date, cycle: int, stations: dict[str, int],
                client: httpx.Client) -> list[TempForecast]:
    """One model run for {station: utc_offset}. Returns [] if it was never published."""
    raw = _get(client, day, cycle, "nbp")
    if raw is None:
        return []
    fcs = parse_bulletin(raw, stations)
    raw = _get(client, day, cycle, "nbs")
    if raw is None or not fcs:
        return fcs
    temps = {st: parse_temps(raw, st, fcs[0].issued) for st in stations}
    out = []
    for f in fcs:
        x = uncovered_extreme(temps[f.station], f.kind, f.target, stations[f.station])
        out.append(replace(f, alt_mean=x[0], alt_sd=x[1]) if x else f)
    return out


def fill_from_earlier_runs(fcs: list[TempForecast]) -> list[TempForecast]:
    """A morning run no longer lists last midnight; take it from the newest run that did."""
    best: dict[tuple, TempForecast] = {}
    out = []
    for f in sorted(fcs, key=lambda f: f.issued):
        k = (f.station, f.kind, f.target)
        if f.alt_mean is not None:
            best[k] = f
        elif k in best:
            f = replace(f, alt_mean=best[k].alt_mean, alt_sd=best[k].alt_sd)
        out.append(f)
    return out


def latest(stations: dict[str, int], now: datetime | None = None,
           cycles: Iterable[int] = CYCLES) -> list[TempForecast]:
    """Newest published run from `cycles`, completed with the run before it."""
    now = now or datetime.now(timezone.utc)
    t = now.replace(minute=0, second=0, microsecond=0)
    runs: list[list[TempForecast]] = []
    with httpx.Client(timeout=90) as c:
        for _ in range(48):
            if t.hour in cycles and (got := fetch_cycle(t.date(), t.hour, stations, c)):
                runs.append(got)
                if len(runs) == 2:
                    break
            t -= timedelta(hours=1)
    if not runs:
        raise RuntimeError("no NBM bulletin found in the last 48 hours")
    newest = runs[0][0].issued
    return [f for f in fill_from_earlier_runs([f for r in runs for f in r]) if f.issued == newest]


def download_history(start: date, end: date, stations: dict[str, int], path: Path,
                     cycles: Iterable[int] = (7, 19), workers: int = 6) -> int:
    jobs = [(start + timedelta(days=i), c) for i in range((end - start).days + 1) for c in cycles]
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with httpx.Client(timeout=120) as client, path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["station", "kind", "target", "issued", "mean", "sd", "alt_mean", "alt_sd"])
        with ThreadPoolExecutor(workers) as ex:
            for fcs in ex.map(lambda j: fetch_cycle(j[0], j[1], stations, client), jobs):
                for x in fcs:
                    if (x.target - x.issued.date()).days <= 2:
                        alt = ("", "") if x.alt_mean is None else (round(x.alt_mean, 2),
                                                                   round(x.alt_sd, 2))
                        w.writerow([x.station, x.kind, x.target, x.issued.isoformat(), x.mean,
                                    round(x.sd, 3), *alt])
                        n += 1
    return n


def load_history(path: Path) -> list[TempForecast]:
    def opt(v: str) -> float | None:
        return float(v) if v else None
    with path.open() as f:
        return fill_from_earlier_runs([
            TempForecast(r["station"], r["kind"], date.fromisoformat(r["target"]),
                         datetime.fromisoformat(r["issued"]), float(r["mean"]), float(r["sd"]),
                         opt(r["alt_mean"]), opt(r["alt_sd"])) for r in csv.DictReader(f)])
