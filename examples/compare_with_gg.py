"""
Compare constructed values with reported general government (GG) values.

Where a country reports both GG and its subsectors in a year, the GG value is known and the
selection rule never uses the subsectors. This script hides the GG rows of an IMF extract,
builds the panel again from the subsectors alone, and compares each constructed value (tier T2
or T3) with the GG value that was hidden. The ratio constructed / GG shows how far the
unconsolidated sums depart from consolidated GG.

Usage, from the root of the repository:
    python examples/compare_with_gg.py data/sample/gfs_cofog_073_sample.csv 07.3
    python examples/compare_with_gg.py data/gfs_raw_data.xlsx 05 --pairs pairs_05.csv

The source is a CSV or Excel download of IMF.STA:GFS_COFOG. Other options of build_panel keep
their defaults. Country-years with a GG value of zero are left out, because their ratio is
undefined. --pairs writes one row per compared country-year.
"""
import argparse
import csv
import sys
import tempfile
from pathlib import Path

import pandas as pd

from cofog_panel import build_panel

GG_LABEL = "general government"


def _without_gg(source: Path, folder: Path) -> Path:
    """Copy of the extract without the rows of general government, as a CSV file in folder."""
    target = folder / "extract_without_gg.csv"
    if source.suffix.lower() in (".xlsx", ".xls"):
        frame = pd.read_excel(source, dtype=str)
        frame = frame[frame["SECTOR"].str.strip().str.lower() != GG_LABEL]
        frame.to_csv(target, index=False, encoding="utf-8-sig", quoting=csv.QUOTE_ALL)
        return target
    with open(source, encoding="utf-8-sig", newline="") as fin, \
            open(target, "w", encoding="utf-8-sig", newline="") as fout:
        reader = csv.reader(fin)
        writer = csv.writer(fout, quoting=csv.QUOTE_ALL)
        header = next(reader)
        writer.writerow(header)
        position = header.index("SECTOR")
        for row in reader:
            if row[position].strip().lower() != GG_LABEL:
                writer.writerow(row)
    return target


def compare(source, cofog) -> pd.DataFrame:
    """
    One row per country-year with a reported GG value above zero and a constructed value built
    without GG: iso3, year, gg, value, tier, sectors, levels, reported_complete and ratio.
    """
    source = Path(source)
    reported = build_panel(str(source), cofog)
    reported = reported[reported["tier"] == "T1"][["iso3", "year", "value"]].rename(columns={"value": "gg"})
    with tempfile.TemporaryDirectory() as folder:
        constructed = build_panel(str(_without_gg(source, Path(folder))), cofog)
    pairs = reported.merge(constructed, on=["iso3", "year"], how="inner")
    pairs["gg"] = pd.to_numeric(pairs["gg"])
    pairs["value"] = pd.to_numeric(pairs["value"])
    pairs = pairs[pairs["gg"] > 0].copy()
    pairs["ratio"] = pairs["value"] / pairs["gg"]
    columns = ["iso3", "year", "gg", "value", "tier", "sectors", "levels", "reported_complete", "ratio"]
    return pairs[columns].sort_values(["iso3", "year"]).reset_index(drop=True)


def summary(pairs: pd.DataFrame) -> dict:
    """Counts and shares of the ratio constructed / GG, overall and for T2 and T3."""
    def block(ratio: pd.Series) -> dict:
        if ratio.empty:
            return {"pairs": 0}
        return {
            "pairs": int(len(ratio)),
            "median_ratio": round(float(ratio.median()), 3),
            "within_10pct": round(float(ratio.between(0.9, 1.1).mean()), 3),
            "above_10pct": round(float((ratio > 1.1).mean()), 3),
            "below_10pct": round(float((ratio < 0.9).mean()), 3),
        }
    result = {"countries": int(pairs["iso3"].nunique()), **block(pairs["ratio"])}
    for tier in ("T2", "T3"):
        result[tier] = block(pairs.loc[pairs["tier"] == tier, "ratio"])
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Compare constructed values with reported GG values.")
    parser.add_argument("source", help="CSV or Excel download of IMF.STA:GFS_COFOG")
    parser.add_argument("cofog", help="COFOG code or label, for example 07.3 or 05")
    parser.add_argument("--pairs", help="CSV file for the compared country-years")
    args = parser.parse_args(argv)
    pairs = compare(args.source, args.cofog)
    if args.pairs:
        pairs.to_csv(args.pairs, index=False)
    s = summary(pairs)
    print(f"COFOG {args.cofog}: {s.get('pairs', 0)} country-years in {s['countries']} countries "
          "report GG and give a constructed value without it.")
    if s.get("pairs"):
        print(f"  Ratio constructed / GG: median {s['median_ratio']}, within 10% of GG {s['within_10pct']:.1%}, "
              f"more than 10% above {s['above_10pct']:.1%}, more than 10% below {s['below_10pct']:.1%}.")
        for tier in ("T2", "T3"):
            t = s[tier]
            if t["pairs"]:
                print(f"  {tier}: {t['pairs']} country-years, within 10% {t['within_10pct']:.1%}, "
                      f"more than 10% above {t['above_10pct']:.1%}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
