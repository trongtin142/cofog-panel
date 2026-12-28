"""
Stage 5: apply the selection rule to every country file of a split and write the selected
values, with their provenance, as new columns of the master panel.

For each country-year the rule picks one value from the reported sectors (resolve_value) and
records the tier, the contributing sectors, the levels of government in the value
(coverage_levels), whether the value covers every level of government that the country reports
in its series (is_complete) and whether its definition differs from the country's previous year
with a value.
"""
import re
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from .etl import COUNTRY_FILE_ENCODING, IMF_TO_ISO, country_files, read_split_marker
from .messages import hint_for_write_error, print_error
# Sector names accepted by --sector for a single-sector panel (tier D); defined with the option checks
from .options import DIRECT_SECTORS  # noqa: F401

# --- Sector names, normalised to lower case as they appear in IMF GFS COFOG ---
GG = "general government"
CGSS = "central government including social security"
CGXSS = "central government excluding social security"
BCG = "budgetary central government"
EBCG = "extrabudgetary central government"
SSF = "social security funds"
SG = "state government"
LG = "local government"

T2_SECTORS = [CGSS, SG, LG]
T3_SECTORS = [BCG, EBCG, SSF, SG, LG]  # with CGXSS in place of BCG + EBCG when it is reported
C2_SECTORS = [BCG, EBCG, SSF]
CENTRAL_SECTORS = {CGSS, CGXSS, BCG, EBCG, SSF}
COVERAGE_LEVELS = [EBCG, SSF, SG, LG]

# Transformations whose values can be added across subsectors. Shares of total outlays
# have a different denominator in each subsector and are never summed.
SUMMABLE_TRANSFORMATIONS = {"Percent of GDP", "Domestic currency"}

# Short labels written to the sectors column
SECTOR_ABBR = {GG: "GG", CGSS: "CGSS", CGXSS: "CGXSS", BCG: "BCG", EBCG: "EBCG", SSF: "SSF", SG: "SG", LG: "LG"}

DEFAULT_DATA_COL = "DATA_NEW"
PERCENT_TRANSFORMATIONS = ("Percent of GDP", "Percent of total outlays")
DEFAULT_TIER_COL = "SOURCE_TIER"
DEFAULT_SECTORS_COL = "SOURCE_SECTORS"
DEFAULT_LEVELS_COL = "SOURCE_LEVELS"
DEFAULT_COMPLETE_COL = "SOURCE_REPORTED_COMPLETE"
DEFAULT_BREAK_COL = "SOURCE_BREAK"
MASTER_SHEET = "MasterData"
PANEL_KEYS = ["SortKey", "Country", "Year"]
_TIER_RANK = {"T1": 3, "T2": 2, "T3": 1, "C1": 2, "C2": 1, "D": 1}
_DIRECT_TIERS = {"T1", "C1", "D"}

# Precision for sums of reported values (well above the 15-17 digits of the source data)
_SUM_PRECISION = 50


# --- Selection rule ---

def _sum_present(values: Dict[str, Optional[Decimal]], sectors: List[str]) -> Tuple[Optional[Decimal], List[str]]:
    """Sum of the listed sectors that have a value, with the sectors used; (None, []) if none has one."""
    used = [s for s in sectors if values.get(s) is not None]
    if not used:
        return None, []
    with localcontext() as ctx:
        ctx.prec = _SUM_PRECISION
        return sum((values[s] for s in used), Decimal(0)), used


def _central_core(values: Dict[str, Optional[Decimal]]) -> List[str]:
    """Central government excluding social security: CGXSS if reported, otherwise BCG and EBCG."""
    return [CGXSS] if values.get(CGXSS) is not None else [BCG, EBCG]


def _drop_zeros(values: Dict[str, Optional[Decimal]]) -> Dict[str, Optional[Decimal]]:
    """Copy of values in which every zero is replaced by None."""
    return {k: (None if v is not None and v == 0 else v) for k, v in values.items()}


def resolve_value(
    values: Dict[str, Optional[Decimal]],
    sector_override: str = "General government",
    zero_as_missing: bool = False,
    summable: bool = True,
    constructed_zero_as_missing: bool = True,
) -> Tuple[Optional[Decimal], str, List[str]]:
    """
    Select one value for a country-year from its sector values.

    `values` maps lower-case sector names to Decimal or None. Returns (value, tier, sectors),
    where sectors lists the sectors that entered the value and tier is one of:
      T1 = General government reported
      T2 = Central gov. incl. social security + State + Local (unconsolidated sum)
      T3 = the central components that are reported (CGXSS, or else BCG and/or EBCG)
           + Social security funds + State + Local (unconsolidated sum)
      C1 = Central gov. incl. social security reported
      C2 = the central components that are reported + Social security funds (unconsolidated sum)
      D  = value of the directly requested sector
      "" = no value
    A sum (T2, T3, C2) in which every component is zero is treated as missing unless
    constructed_zero_as_missing is False; a zero component of a sum with a non-zero component
    is listed among the sectors. Reported zeros of T1, C1 and D count as values unless
    zero_as_missing is set, which drops zeros in every sector. When the values cannot be
    summed (summable=False), only T1, C1 and D can be returned.
    """
    if zero_as_missing:
        values = _drop_zeros(values)
    # What a constructed sum may rest on. A reported zero is still listed among the sectors of a sum;
    # only a sum in which every component is zero is dropped.
    constructed = _drop_zeros(values) if constructed_zero_as_missing else values

    def central_core() -> List[str]:
        core = _central_core(constructed)
        return core if any(constructed.get(s) is not None for s in core) else _central_core(values)

    def constructed_sum(tier: str, sectors: List[str]) -> Tuple[Optional[Decimal], str, List[str]]:
        total = _sum_present(constructed, sectors)[0]
        if total is None:
            return None, "", []
        return total, tier, _sum_present(values, sectors)[1]

    if sector_override == "General government":
        if values.get(GG) is not None:
            return values[GG], "T1", [GG]
        if not summable:
            return None, "", []
        # A zero CGSS is passed over only when the central components hold a non-zero value
        components = [CGXSS, BCG, EBCG, SSF]
        if constructed.get(CGSS) is not None or (
            values.get(CGSS) is not None and _sum_present(constructed, components)[0] is None
        ):
            return constructed_sum("T2", T2_SECTORS)
        return constructed_sum("T3", central_core() + [SSF, SG, LG])

    if sector_override == "Central government including social security":
        if values.get(CGSS) is not None:
            return values[CGSS], "C1", [CGSS]
        if not summable:
            return None, "", []
        return constructed_sum("C2", central_core() + [SSF])

    if sector_override in DIRECT_SECTORS:
        key = sector_override.lower()
        if values.get(key) is not None:
            return values[key], "D", [key]
        return None, "", []

    raise ValueError(f"Unknown sector option: {sector_override}")


def is_complete(
    tier: str,
    used: List[str],
    levels_reported: List[str],
    values: Optional[Dict[str, Optional[Decimal]]] = None,
) -> Optional[bool]:
    """
    Whether a value covers the whole of general government (or of central government for C2).

    levels_reported lists the levels among EBCG, SSF, SG and LG that the country reports in
    at least one year of the series. A fallback sum is complete when it includes:
      T2: every reported subnational level (SG, LG);
      T3: the central core (CGXSS, or BCG with EBCG if EBCG is reported), SSF if reported,
          and every reported subnational level;
      C2: the central core and SSF if reported.
    T1, C1 and D values are taken as reported, except that a T1 value is flagged when GG
    equals CGSS exactly while State or Local government report positive spending in the
    same year (passed in `values`), which suggests GG omits the subnational levels.
    Returns None when there is no value.
    """
    reported = set(levels_reported)
    included = set(used)

    def has_level(level: str) -> bool:
        return level in included or level not in reported

    def central_covered() -> bool:
        core = CGXSS in included or (BCG in included and has_level(EBCG))
        return core and has_level(SSF)

    subnational_covered = has_level(SG) and has_level(LG)

    if tier == "T1":
        if values is not None and values.get(GG) is not None and values.get(CGSS) is not None:
            subnational_spends = any((values.get(s) or Decimal(0)) > 0 for s in (SG, LG))
            if subnational_spends and values[GG] == values[CGSS]:
                return False
        return True
    if tier in ("C1", "D"):
        return True
    if tier == "T2":
        return subnational_covered
    if tier == "T3":
        return central_covered() and subnational_covered
    if tier == "C2":
        return central_covered()
    return None


def coverage_levels(tier: str, used: List[str]) -> str:
    """
    Levels of government in a value: "GG" for T1, otherwise the number and names of the levels
    among central, state and local, for example "1 (central)" or "2 (central+local)". Any of
    CGSS, CGXSS, BCG, EBCG and SSF counts as central. Returns "" when there is no value.
    """
    if not tier:
        return ""
    if tier == "T1":
        return "GG"
    included = set(used)
    levels = []
    if included & CENTRAL_SECTORS:
        levels.append("central")
    if SG in included:
        levels.append("state")
    if LG in included:
        levels.append("local")
    return f"{len(levels)} ({'+'.join(levels)})" if levels else ""


# --- Reading country files ---

# Cell texts that mean "no value" and are not reported as unreadable
_EMPTY_CELLS = ("", "NAN", "NONE")


def _as_decimal(cell: Any) -> Optional[Decimal]:
    """Decimal value of a cell read as text; None for empty, NaN, infinite or non-numeric cells."""
    if cell is None:
        return None
    text = str(cell).strip()
    if text.upper() in _EMPTY_CELLS:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _unreadable_cells(cells: pd.DataFrame) -> List[str]:
    """Distinct texts of the cells that are not empty but are not finite numbers (e.g. '1,5', '..', 'Infinity')."""
    texts = set()
    for cell in cells.to_numpy().ravel():
        if cell is not None and str(cell).strip().upper() not in _EMPTY_CELLS and _as_decimal(cell) is None:
            texts.add(str(cell).strip())
    return sorted(texts)


def _plain(value: Decimal) -> str:
    """Fixed-point text of a Decimal without trailing zeros ('0' for zero)."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


# Columns that must agree between the series of a country before values in domestic currency are added
UNIT_COLUMNS = ("SCALE", "UNIT", "CURRENCY")


def _mixed_units(frame: pd.DataFrame) -> List[str]:
    """'COLUMN: value, value' for each of UNIT_COLUMNS in which the series of a file differ (letter case ignored)."""
    mixed = []
    for column in UNIT_COLUMNS:
        if column in frame.columns:
            texts = frame[column].fillna("").astype(str).str.strip()
            if texts.str.casefold().nunique() > 1:
                mixed.append(f"{column}: {', '.join(repr(t) for t in sorted(set(texts)))}")
    return mixed


def _read_country_file(path: Path) -> Tuple[pd.DataFrame, bool, List[str], List[str]]:
    """
    Year columns of a split country file, indexed by lower-case sector name (first series
    per sector), whether its transformation allows sums across sectors, the sectors whose
    later series differ from the first one (those series are ignored), and the unit columns
    that differ between series. Values in domestic currency are not summed when units differ.
    """
    if path.suffix.lower() == ".csv":
        frame = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=COUNTRY_FILE_ENCODING)
    else:  # country file of a split made by versions up to 1.0.5
        frame = pd.read_excel(path, dtype=str)
    sector_column = "SECTOR" if "SECTOR" in frame.columns else frame.columns[4]
    frame.index = frame[sector_column].astype(str).str.strip().str.lower()
    year_columns = [c for c in frame.columns if str(c).isdigit()]
    repeated = frame.index.duplicated(keep="first")
    first = frame[~repeated][year_columns].fillna("")
    conflicting = sorted({sector for sector, row in frame[repeated][year_columns].fillna("").iterrows()
                          if not row.equals(first.loc[sector])})
    frame = frame[~repeated]
    summable = True
    mixed_units: List[str] = []
    if "TYPE_OF_TRANSFORMATION" in frame.columns:
        kinds = set(frame["TYPE_OF_TRANSFORMATION"].dropna().astype(str).str.strip())
        summable = kinds <= SUMMABLE_TRANSFORMATIONS
        if summable and "Domestic currency" in kinds:
            mixed_units = _mixed_units(frame)
            summable = not mixed_units
    return frame[year_columns], summable, conflicting, mixed_units


def _levels_reported(cells: pd.DataFrame, zero_as_missing: bool) -> List[str]:
    """Coverage levels with at least one value in the series (non-zero if zeros count as missing)."""
    levels = []
    for level in COVERAGE_LEVELS:
        if level not in cells.index:
            continue
        numbers = [_as_decimal(v) for v in cells.loc[level]]
        if any(n is not None and not (zero_as_missing and n == 0) for n in numbers):
            levels.append(level)
    return levels


def _pick_consistent_definition(
    ordered_years: List[str],
    yearly_values: Dict[str, Dict[str, Optional[Decimal]]],
    candidates: List[Tuple[str, Tuple[str, ...]]],
    zero_as_missing: bool,
    constructed_zero_as_missing: bool,
) -> Tuple[str, List[str], List[str]]:
    """
    The (tier, sectors) definition that gives a country the most years with every sector of the
    definition present, among the definitions the rule selects in some year. Ties go to the
    higher tier (T1 > T2 > T3), then to more levels of government and more sectors. Returns the
    tier, the sectors and the years that match it.
    """
    best_key = None
    best_choice = ("", [], [])
    for tier, sectors in candidates:
        drop_all_zero = constructed_zero_as_missing and tier not in _DIRECT_TIERS
        matched = []
        for year in ordered_years:
            src = _drop_zeros(yearly_values[year]) if zero_as_missing else yearly_values[year]
            if all(src.get(s) is not None for s in sectors) and not (drop_all_zero and all(src[s] == 0 for s in sectors)):
                matched.append(year)
        n_levels = 4 if tier == "T1" else len({
            "central" if s in CENTRAL_SECTORS else s for s in sectors
        })
        key = (len(matched), _TIER_RANK.get(tier, 0), n_levels, len(sectors), sectors)
        if best_key is None or key > best_key:
            best_key = key
            best_choice = (tier, list(sectors), matched)
    return best_choice


def _select_for_country(
    iso: str,
    cells: pd.DataFrame,
    summable: bool,
    sector_override: str,
    zero_as_missing: bool,
    constructed_zero_as_missing: bool = True,
    consistent_definition: bool = False,
) -> Dict[str, Tuple[str, str, str, str, str, str]]:
    """
    {SortKey: (value text, tier, sectors, levels, Y/N, break Y/N)} for the years of one country
    with a value. With consistent_definition, every year uses the single definition chosen by
    _pick_consistent_definition, and the other years are left empty.
    """
    levels = _levels_reported(cells, zero_as_missing)
    direct_key = {"T1": GG, "C1": CGSS, "D": str(sector_override).lower()}
    ordered_years = sorted(cells.columns, key=int)
    yearly_values: Dict[str, Dict[str, Optional[Decimal]]] = {}
    resolved: Dict[str, Tuple[Optional[Decimal], str, List[str]]] = {}
    candidates = set()

    for year in ordered_years:
        values = {sector: _as_decimal(cells.at[sector, year]) for sector in cells.index}
        yearly_values[year] = values
        value, tier, used = resolve_value(
            values, sector_override, zero_as_missing, summable, constructed_zero_as_missing
        )
        resolved[year] = (value, tier, used)
        if value is not None:
            candidates.add((tier, tuple(used)))

    chosen_years: Dict[str, Tuple[str, str, List[str]]] = {}
    if consistent_definition and candidates:
        best_tier, best_used, matched_years = _pick_consistent_definition(
            ordered_years, yearly_values, sorted(candidates), zero_as_missing, constructed_zero_as_missing
        )
        for year in matched_years:
            values = yearly_values[year]
            if best_tier in direct_key:
                text = str(cells.at[direct_key[best_tier], year]).strip()
            else:
                src = _drop_zeros(values) if zero_as_missing else values
                total, _ = _sum_present(src, best_used)
                text = _plain(total)
            chosen_years[year] = (text, best_tier, best_used)
    else:
        for year in ordered_years:
            value, tier, used = resolved[year]
            if value is None:
                continue
            text = str(cells.at[direct_key[tier], year]).strip() if tier in direct_key else _plain(value)
            chosen_years[year] = (text, tier, used)

    selected = {}
    prev_def: Optional[Tuple[str, str]] = None
    for year in ordered_years:
        if year not in chosen_years:
            continue
        text, tier, used = chosen_years[year]
        sectors_str = "+".join(SECTOR_ABBR.get(s, s) for s in used)
        curr_def = (tier, sectors_str)
        break_flag = "Y" if (prev_def is not None and curr_def != prev_def) else "N"
        prev_def = curr_def
        flag = "Y" if is_complete(tier, used, levels, yearly_values[year]) else "N"
        selected[f"{iso}{year}"] = (
            text, tier, sectors_str, coverage_levels(tier, used), flag, break_flag
        )
    return selected


# --- Writing the master ---

def _suffix(data_col: str) -> Optional[str]:
    """Suffix of a data column for the provenance names (None for DATA_NEW): DATA_05 -> 05, ENV -> ENV."""
    if data_col == DEFAULT_DATA_COL:
        return None
    return data_col[5:] if data_col.upper().startswith("DATA_") and len(data_col) > 5 else data_col


def provenance_columns(data_col: str) -> Tuple[str, str]:
    """
    Default names of the sectors and completeness columns for a data column:
    DATA_ENV -> (SOURCE_SECTORS_ENV, SOURCE_REPORTED_COMPLETE_ENV), ENV -> (SOURCE_SECTORS_ENV, ...).
    The data column DATA_NEW keeps the unsuffixed names SOURCE_SECTORS and SOURCE_REPORTED_COMPLETE.
    """
    suffix = _suffix(data_col)
    if suffix is None:
        return DEFAULT_SECTORS_COL, DEFAULT_COMPLETE_COL
    return f"{DEFAULT_SECTORS_COL}_{suffix}", f"{DEFAULT_COMPLETE_COL}_{suffix}"


def legacy_complete_column(data_col: str) -> str:
    """Name of the completeness column of releases up to 1.2.4: DATA_07_3 -> SOURCE_COMPLETE_07_3."""
    suffix = _suffix(data_col)
    return "SOURCE_COMPLETE" if suffix is None else f"SOURCE_COMPLETE_{suffix}"


def tier_column(data_col: str) -> str:
    """Default tier column for a data column: DATA_05 -> SOURCE_TIER_05, DATA_NEW -> SOURCE_TIER."""
    suffix = _suffix(data_col)
    return DEFAULT_TIER_COL if suffix is None else f"{DEFAULT_TIER_COL}_{suffix}"


def levels_column(data_col: str) -> str:
    """Default levels column for a data column: DATA_05 -> SOURCE_LEVELS_05, DATA_NEW -> SOURCE_LEVELS."""
    suffix = _suffix(data_col)
    return DEFAULT_LEVELS_COL if suffix is None else f"{DEFAULT_LEVELS_COL}_{suffix}"


def break_column(data_col: str) -> str:
    """Default break column for a data column: DATA_05 -> SOURCE_BREAK_05, DATA_NEW -> SOURCE_BREAK."""
    suffix = _suffix(data_col)
    return DEFAULT_BREAK_COL if suffix is None else f"{DEFAULT_BREAK_COL}_{suffix}"


def _restore_types(frame: pd.DataFrame, skip: List[str]) -> pd.DataFrame:
    """The master is read as text: turn back into numbers the columns whose filled cells are all numeric."""
    for column in frame.columns:
        if column in skip:
            continue
        text = frame[column].astype(str).replace({"nan": "", "None": ""})
        numbers = pd.to_numeric(text.mask(text == ""), errors="coerce")
        filled = int((text != "").sum())
        frame[column] = numbers if filled and int(numbers.notna().sum()) == filled else text
    return frame


def _report_split_source(marker: Dict[str, str], keys: pd.Series) -> None:
    """Print the PUBLICATION_DATE the split recorded, and warn when master years and extract years differ."""
    if marker.get("publication_date"):
        print(f"ℹ️ Source PUBLICATION_DATE: {marker['publication_date']} (report it when you cite the data).")
    span = re.fullmatch(r"(\d{4})-(\d{4})", marker.get("years", ""))
    master_years = sorted({int(k[3:]) for k in keys if k[3:].isdigit()})
    if not span or not master_years:
        return
    first, last = int(span.group(1)), int(span.group(2))
    if master_years[0] < first or master_years[-1] > last:
        print(f"⚠️ The master covers {master_years[0]}-{master_years[-1]} but the extract has years {first}-{last}: "
              f"master rows outside {first}-{last} stay empty.")
    if first < master_years[0] or last > master_years[-1]:
        print(f"⚠️ The extract has years {first}-{last} but the master covers {master_years[0]}-{master_years[-1]}: "
              f"values outside the master's years are not written.")


def _report_ranges(selected: Dict[str, Tuple[str, ...]], transformation: str) -> None:
    """Warn about selected values that look wrong: negative, or above 100 for the two percentage transformations."""
    negative, above = [], []
    for key, (value, *_rest) in sorted(selected.items()):
        number = _as_decimal(value)
        if number is None:
            continue
        if number < 0:
            negative.append(f"{key}={value}")
        elif number > 100 and transformation in PERCENT_TRANSFORMATIONS:
            above.append(f"{key}={value}")
    for found, what in ((negative, "negative"), (above, f"above 100 ({transformation})")):
        if found:
            print(f"⚠️ {len(found)} selected values are {what}, e.g. {found[:5]}. They are kept; check them in the source.")
    if not negative and not above:
        print("✅ Range check: no negative values, none above 100 for percentages.")


def run_aggregation(
    master_file_path: Path,
    source_folder_path: Path,
    data_col_out: str,
    sector_override: Optional[str] = "General government",
    tier_col_out: Optional[str] = None,
    zero_as_missing: bool = False,
    sectors_col_out: Optional[str] = None,
    complete_col_out: Optional[str] = None,
    check_ranges: bool = False,
    levels_col_out: Optional[str] = None,
    constructed_zero_as_missing: bool = True,
    break_col_out: Optional[str] = None,
    consistent_definition: bool = False,
    csv_out: bool = False,
) -> bool:
    """
    Fill data_col_out and its provenance columns (tier, sectors, levels, reported completeness and
    break) in the master from the country files in source_folder_path. Other columns of the master
    (earlier indicators) are kept, except the SOURCE_COMPLETE column that a 1.2.x release wrote
    for the same data column.

    The provenance column names default to names derived from data_col_out (see tier_column,
    provenance_columns, levels_column and break_column), so that two indicators in one master
    keep separate provenance. constructed_zero_as_missing (default True) treats a sum whose
    components are all zero as missing, zero_as_missing drops zeros in every tier, and
    consistent_definition holds each country to one (tier, sectors) definition. With
    check_ranges, negative values and percentages above 100 are listed (nothing is changed).
    With csv_out, the master sheet is also written as a CSV file next to the Excel file.
    Returns False if the master cannot be read or written, or if any country file fails.
    """
    default_sectors, default_complete = provenance_columns(data_col_out)
    tier_col_out = tier_col_out or tier_column(data_col_out)
    sectors_col_out = sectors_col_out or default_sectors
    levels_col_out = levels_col_out or levels_column(data_col_out)
    complete_col_out = complete_col_out or default_complete
    break_col_out = break_col_out or break_column(data_col_out)
    print(f"\n--- AGGREGATE STAGE: Processing files in {source_folder_path.name} ---")

    if not Path(master_file_path).exists():
        print_error(f"Master file not found: {master_file_path}",
                    "Create it with 'cofog-panel seed-master', or use 'cofog-panel run', which creates it.")
        return False
    if not Path(source_folder_path).is_dir():
        print_error(f"Split directory not found: {source_folder_path}",
                    "Create the country files with 'cofog-panel split', or give the directory with --folder-path.")
        return False
    try:
        master = pd.read_excel(master_file_path, sheet_name=MASTER_SHEET, dtype=str, keep_default_na=False)
    except Exception as exc:
        print_error(f"Cannot read the sheet '{MASTER_SHEET}' of {master_file_path} ({exc}).",
                    "Use a master created by 'cofog-panel seed-master' and close it if it is open in Excel.")
        return False
    if "SortKey" not in master.columns:
        print_error("The master file has no 'SortKey' column.", "Use a master created by 'cofog-panel seed-master'.")
        return False
    keys_in_master = master["SortKey"].astype(str).str.strip()
    repeated_keys = sorted(set(keys_in_master[keys_in_master.duplicated()]))
    if repeated_keys:
        print_error(f"The master file has repeated SortKey values, e.g. {repeated_keys[:5]}.",
                    "Rebuild it with 'cofog-panel seed-master' (the lookup file needs one row per alpha-3 code).")
        return False
    print(f"✅ Master XLSX loaded: {len(master)} rows.")

    new_columns = [data_col_out, tier_col_out, sectors_col_out, levels_col_out, complete_col_out, break_col_out]
    replaced = [c for c in new_columns if c in master.columns]
    if replaced:
        print(f"⚠️ Columns already in the master are replaced by this indicator: {replaced}. "
              f"Use other --data-col/--tier-col/--sectors-col/--levels-col/--reported-complete-col/--break-col names to keep them.")

    # A 1.2.x flag describes the values replaced here and would contradict the new one
    legacy = legacy_complete_column(data_col_out)
    if legacy in master.columns and legacy not in new_columns:
        master = master.drop(columns=legacy)
        print(f"⚠️ The column {legacy} of an earlier release is removed, because it describes the values being "
              f"replaced. {complete_col_out} takes its place.")

    files = country_files(source_folder_path)
    print(f"📂 Found {len(files)} intermediate country files in {source_folder_path}.")

    marker = read_split_marker(source_folder_path)
    _report_split_source(marker, keys_in_master)
    master_isos = set(master["SortKey"].astype(str).str[:3])
    selected: Dict[str, Tuple[str, str, str, str, str, str]] = {}
    unmatched: List[str] = []
    failed: List[str] = []
    for position, path in enumerate(files, start=1):
        iso = IMF_TO_ISO.get(path.stem, path.stem)
        if iso not in master_isos:
            unmatched.append(iso)
        print(f"[{position}/{len(files)}] Processing {iso}", end=" ")
        try:
            cells, summable, conflicting, mixed_units = _read_country_file(path)
            unreadable = _unreadable_cells(cells)
            found = _select_for_country(
                iso, cells, summable, sector_override, zero_as_missing,
                constructed_zero_as_missing, consistent_definition,
            )
        except Exception as exc:
            print(f"❌ Processing Error: {exc}")
            failed.append(iso)
            continue
        selected.update(found)
        print(f"-> OK ({len(found)} updates)")
        if mixed_units:
            print(f"   ⚠️ {iso}: series in domestic currency differ in {'; '.join(mixed_units)}; "
                  f"they are not added, so only reported values (T1, C1, D) are used.")
        if unreadable:
            print(f"   ⚠️ {iso}: {len(unreadable)} distinct cell texts are not numbers and were read as missing, "
                  f"e.g. {unreadable[:5]}")
        if conflicting:
            print(f"   ⚠️ {iso}: several series with different values for {conflicting}; the first one is used.")

    if check_ranges:
        _report_ranges(selected, marker.get("transformation", ""))
    print("\n💾 Mapping results back to Master DataFrame and writing XLSX...")
    if unmatched:
        print(f"⚠️ Country files without a row in the Master file (check the lookup file): {unmatched}")
    keys = master["SortKey"].astype(str).str.strip()
    outside = sorted(set(selected) - set(keys))
    if outside:
        print(f"⚠️ {len(outside)} values have no row in the Master file (years or countries outside the panel) "
              f"and were not written, e.g. {outside[:5]}")

    rows = [selected.get(key, ("", "", "", "", "", "")) for key in keys]
    master[data_col_out] = pd.to_numeric(pd.Series([r[0] for r in rows], index=master.index), errors="coerce")
    for position, column in enumerate(new_columns[1:], start=1):
        master[column] = [r[position] for r in rows]

    n_values, n_tiers = int(master[data_col_out].notna().sum()), int((master[tier_col_out] != "").sum())
    if n_values != n_tiers:
        print_error(f"{n_tiers - n_values} selected values could not be written as numbers to {data_col_out}.",
                    "The master file was not changed. Run 'cofog-panel --debug aggregate' or check the country files.")
        return False
    out = master[PANEL_KEYS + [c for c in master.columns if c not in PANEL_KEYS]].copy()
    out["Year"] = pd.to_numeric(out["Year"], errors="coerce").astype("Int64")
    out = _restore_types(out, skip=PANEL_KEYS + [data_col_out])
    try:
        with pd.ExcelWriter(master_file_path, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
            out.to_excel(writer, sheet_name=MASTER_SHEET, index=False)
        if csv_out:
            csv_path = Path(master_file_path).with_suffix(".csv")
            out.to_csv(csv_path, index=False, encoding=COUNTRY_FILE_ENCODING)
            print(f"   CSV master written to: {csv_path}")
    except Exception as exc:
        print_error(f"Cannot write the master file {master_file_path} ({exc}).", hint_for_write_error(exc))
        return False

    tiers = master[tier_col_out].replace("", pd.NA).dropna().value_counts().to_dict()
    print(f"✅ SUCCESS! Filled {int(master[data_col_out].notna().sum())} of {len(master)} records in Master XLSX file.")
    print(f"   Tier breakdown: {tiers}")
    print(f"   Provenance columns: {tier_col_out}, {sectors_col_out}, {levels_col_out}, {complete_col_out}, {break_col_out}")
    n_incomplete = int((master[complete_col_out] == "N").sum())
    if n_incomplete:
        print(f"   ⚠️ {n_incomplete} values are flagged incomplete against country-reported levels ({complete_col_out} = N).")
    n_central_only = int(
        (master[tier_col_out].isin(["T2", "T3"]) & (master[levels_col_out] == "1 (central)") & (master[complete_col_out] == "Y")).sum()
    )
    if n_central_only:
        print(f"   ℹ️ {n_central_only} constructed values cover central government only ({levels_col_out} = '1 (central)').")
    n_breaks = int((master[break_col_out] == "Y").sum())
    if n_breaks:
        print(f"   ℹ️ {n_breaks} within-country definition changes flagged ({break_col_out} = Y).")
    if failed:
        print_error(f"{len(failed)} country files could not be processed: {failed}",
                    "Run 'cofog-panel split' again to recreate the country files in this directory.")
        return False
    return True
