"""examples/compare_with_gg.py on the sample extract (COFOG 07.3, IMF release of 3 February 2026)."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "data" / "sample" / "gfs_cofog_073_sample.csv"


def _load():
    spec = importlib.util.spec_from_file_location("compare_with_gg", ROOT / "examples" / "compare_with_gg.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_compare_with_gg_on_sample():
    module = _load()
    pairs = module.compare(SAMPLE, "07.3")
    s = module.summary(pairs)
    assert s["pairs"] == 1181 and s["countries"] == 68
    assert s["median_ratio"] == 1.0
    assert s["within_10pct"] == 0.762 and s["above_10pct"] == 0.238 and s["below_10pct"] == 0.0
    assert s["T2"]["pairs"] == 521 and s["T3"]["pairs"] == 660
    assert set(pairs["tier"]) == {"T2", "T3"}
    assert (pairs["gg"] > 0).all()
