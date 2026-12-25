"""Cities, their Kalshi series and the NOAA station each one is forecast at.

The station must match the one named in the market's rules. `cli.py check-stations`
prints the rules text next to this table so a mismatch is easy to spot.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class City:
    code: str
    station: str
    utc_offset: int  # local STANDARD time; the climate day ignores daylight saving
    high_series: str
    low_series: str


CITIES = {
    c.code: c
    for c in [
        City("NYC", "KNYC", -5, "KXHIGHNY", "KXLOWTNYC"),
        City("CHI", "KMDW", -6, "KXHIGHCHI", "KXLOWTCHI"),
        City("MIA", "KMIA", -5, "KXHIGHMIA", "KXLOWTMIA"),
        City("AUS", "KAUS", -6, "KXHIGHAUS", "KXLOWTAUS"),
        City("LAX", "KLAX", -8, "KXHIGHLAX", "KXLOWTLAX"),
        City("DEN", "KDEN", -7, "KXHIGHDEN", "KXLOWTDEN"),
        City("PHIL", "KPHL", -5, "KXHIGHPHIL", "KXLOWTPHIL"),
    ]
}

STATIONS = {c.station: c.utc_offset for c in CITIES.values()}
