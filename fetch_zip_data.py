"""Download US ZIP centroids from GeoNames (free, no auth) into zip_centers.csv.

Run once. Produces a CSV with columns: zip, state, city, lat, lng.
"""
from __future__ import annotations

import csv
import io
import sys
import urllib.request
import zipfile
from pathlib import Path

GEONAMES_URL = "https://download.geonames.org/export/zip/US.zip"
OUT_CSV = Path(__file__).parent / "zip_centers.csv"


def main() -> int:
    print(f"Downloading {GEONAMES_URL} ...", flush=True)
    with urllib.request.urlopen(GEONAMES_URL, timeout=60) as resp:
        blob = resp.read()
    print(f"Got {len(blob)/1024:.0f} KiB. Unpacking...", flush=True)

    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        with z.open("US.txt") as f:
            raw = f.read().decode("utf-8")

    rows = []
    for line in raw.splitlines():
        # Tab-separated: country, postal_code, place_name, admin1_name,
        # admin1_code, admin2_name, admin2_code, admin3_name, admin3_code,
        # latitude, longitude, accuracy
        parts = line.split("\t")
        if len(parts) < 11:
            continue
        _, zipc, city, _, state, *_rest = parts
        try:
            lat = float(parts[9])
            lng = float(parts[10])
        except ValueError:
            continue
        rows.append((zipc, state, city, lat, lng))

    with OUT_CSV.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["zip", "state", "city", "lat", "lng"])
        w.writerows(rows)
    print(f"Wrote {len(rows):,} ZIP centroids → {OUT_CSV}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
