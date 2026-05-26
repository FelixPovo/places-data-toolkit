"""Reverse-lookup ZIP code from (lat, lng) using zip_centers.csv.

Uses a uniform grid bucketing for fast nearest-neighbor on small datasets.
No external scientific deps; pure Python so it works on the system 3.9.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

ZIP_CSV = Path(__file__).parent / "zip_centers.csv"


@dataclass(frozen=True)
class ZipPoint:
    zip: str
    state: str
    city: str
    lat: float
    lng: float


# Bucket size in degrees. ~0.5° ≈ 55 km — large enough that the true nearest
# point is almost always in the same or one of 8 neighboring cells.
_BUCKET = 0.5


def _bucket_key(lat: float, lng: float) -> tuple[int, int]:
    return (int(math.floor(lat / _BUCKET)), int(math.floor(lng / _BUCKET)))


class ZipIndex:
    def __init__(self) -> None:
        self._buckets: dict[tuple[int, int], list[ZipPoint]] = {}
        self._by_zip: dict[str, ZipPoint] = {}
        with ZIP_CSV.open() as f:
            reader = csv.DictReader(f)
            for row in reader:
                try:
                    p = ZipPoint(
                        zip=row["zip"],
                        state=row["state"],
                        city=row["city"],
                        lat=float(row["lat"]),
                        lng=float(row["lng"]),
                    )
                except (KeyError, ValueError):
                    continue
                self._buckets.setdefault(_bucket_key(p.lat, p.lng), []).append(p)
                # First occurrence wins (real ZIPs in the file are unique anyway).
                self._by_zip.setdefault(p.zip, p)

    def by_zip(self, zipc: str) -> "ZipPoint | None":
        """Exact lookup; falls back to first ZIP sharing the 3-digit prefix."""
        p = self._by_zip.get(zipc)
        if p is not None:
            return p
        prefix = zipc[:3]
        for z, point in self._by_zip.items():
            if z.startswith(prefix):
                return point
        return None

    def nearest(self, lat: float, lng: float) -> ZipPoint | None:
        """Return the closest ZIP centroid by squared-degree distance."""
        bx, by = _bucket_key(lat, lng)
        best: ZipPoint | None = None
        best_d2 = float("inf")
        # Expanding rings: 1, then 2, then 3. ZIPs are dense enough that we
        # almost never need beyond ring 1, but the loop handles edge cases.
        for ring in range(1, 4):
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    # Only the ring border on iteration >1 (interior already searched).
                    if ring > 1 and max(abs(dx), abs(dy)) < ring:
                        continue
                    for p in self._buckets.get((bx + dx, by + dy), ()):
                        # Cheap squared distance in degree-space; fine for ranking.
                        d2 = (p.lat - lat) ** 2 + (p.lng - lng) ** 2
                        if d2 < best_d2:
                            best_d2 = d2
                            best = p
            if best is not None:
                return best
        return best


_index: ZipIndex | None = None


def get_index() -> ZipIndex:
    global _index
    if _index is None:
        _index = ZipIndex()
    return _index


if __name__ == "__main__":
    idx = get_index()
    # Sanity check: Empire State Building → 10001
    for lat, lng, label in [
        (40.7484, -73.9857, "Empire State Building"),
        (34.0307, -118.2386, "Evo Logistics LA"),
        (40.7357, -74.1724, "Newark NJ"),
    ]:
        p = idx.nearest(lat, lng)
        print(f"{label}: {p.zip} {p.city}, {p.state}  ({p.lat:.4f},{p.lng:.4f})")
