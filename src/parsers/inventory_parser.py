from pathlib import Path

from .base import BaseParser
import pandas as pd

from ..data_discovery import (
    date_from_filename,
    get_inventory_paths,
    get_latest_inventory_path,
)

# Month names for labelling snapshots, indexed 1-12
_MONTH_NAMES = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


# Sheet names in USCIS EB I-485 inventory files
_SHEET_MAP = {
    "India_EB1": "India (EB1 EW3 EB4 CRW EB5)",
    "India_EB23": "India (EB2 EB3)",
    "China": "China",
    "ROW": "Rest of the World",
    "Mexico": "Mexico",
    "Philippines": "Philippines",
}

# Category filters (substring matches against Preference Category column)
_CATEGORY_FILTERS = {
    "EB1": "1st",
    "EB2": "2nd",
    "EB3": "3rd",
    "EB4": "4th",
    "EB5": "5th",
    "EW3": "Other Workers",
}


# USCIS table key on every EB I-485 inventory workbook:
#   "D  Disclosure standards not met."
#   "-  Represents zero or rounds to 0.0."
# "D" (and the same disclosure tokens other USCIS workbooks use) is suppressed,
# not a count. "-" is a published zero. Matching is case- and whitespace-insensitive
# and applies to the whole cell, so the legend sentence is not itself a marker.
SUPPRESSED_MARKERS = frozenset({
    "D",
    "D.",
    "*",
    "NA",
    "N/A",
    "N.A.",
    "SUPPRESSED",
})

# Dash is a published zero in these workbooks, including unicode dash variants.
_ZERO_TOKENS = frozenset({"", "-", "–", "—"})

# Sheet name -> country, used only when the chargeability cell is blank.
_SHEET_COUNTRY = {
    "India (EB1 EW3 EB4 CRW EB5)": "India",
    "India (EB2 EB3)": "India",
    "China": "China",
    "Rest of the World": "Rest of the World",
    "Mexico": "Mexico",
    "Philippines": "Philippines",
}

# path -> {cell key: published int}. Suppressed and blank cells are absent.
_PUBLISHED_CACHE: dict[str, dict[tuple, int]] = {}


def _norm(v) -> str:
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    return " ".join(str(v).split())


def _marker_token(v) -> str:
    """Whole-cell suppression token, or "" when the cell is not a marker."""
    if v is None or isinstance(v, (bool, int, float)):
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    if not isinstance(v, str):
        try:
            float(v)
            return ""
        except (TypeError, ValueError):
            pass
    token = "".join(str(v).strip().upper().split())
    if token in SUPPRESSED_MARKERS:
        return token
    return ""


def is_suppressed_marker(v) -> bool:
    """True when a count cell is disclosure-suppressed rather than a number.

    USCIS writes ``D`` when disclosure standards are not met. The same check
    accepts the other whole-cell tokens in ``SUPPRESSED_MARKERS`` (``NA``,
    ``N/A``, ``*``, …) so a later file cannot be silently zeroed. Blank and
    ``-`` are not suppressed: the table key defines ``-`` as zero.
    """
    return _marker_token(v) != ""


def _parse_val(v) -> int | None:
    """Parse a published inventory count.

    Returns an int for a published cell. ``-`` and blank are 0 (USCIS table
    key: "- Represents zero or rounds to 0.0."). Returns None for a suppression
    marker — callers must flag that cell and impute it, never coerce it to 0.

    Counts are parsed via float() before int(). USCIS changed cell storage
    with the February 2026 release: counts that were text ("1802") are now
    numeric, so pandas surfaces them as "1802.0". int("1802.0") raises, and
    swallowing that exception silently zeroed every such cell, which collapsed
    the India EB2/EB3 totals by ~98%.
    """
    if is_suppressed_marker(v):
        return None
    if v is None:
        return 0
    try:
        if pd.isna(v):
            return 0
    except (TypeError, ValueError):
        pass
    if isinstance(v, str):
        s = v.strip()
        if s in _ZERO_TOKENS:
            return 0
        v = s.replace(",", "")
    try:
        return int(round(float(v)))
    except (ValueError, TypeError):
        return 0


def _published_number(v) -> int | None:
    """Published count to carry forward, or None if this cell is not one.

    A numeric 0 and a dash are published zeros. A blank is not published, so
    an earlier blank does not block a still-earlier real count. A suppression
    marker is not published.
    """
    if is_suppressed_marker(v):
        return None
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, str) and v.strip() in _ZERO_TOKENS:
        if v.strip() == "":
            return None
        return 0
    parsed = _parse_val(v)
    if parsed is None:
        return None
    # _parse_val maps leftover unparseable strings to 0. Those are not a
    # published count (the legend text lives in early columns, but keep the
    # year-column index limited to real numbers and explicit zeros).
    if isinstance(v, str):
        token = v.strip().replace(",", "")
        if token in _ZERO_TOKENS:
            return 0
        try:
            float(token)
        except (ValueError, TypeError):
            return None
    return parsed


def _cell_key(sheet, country, category, status, month, year_col) -> tuple:
    return (
        _norm(sheet),
        _norm(country),
        _norm(category),
        _norm(status),
        _norm(month),
        _norm(year_col),
    )


def _find_named_col(df: pd.DataFrame, pred) -> str | None:
    for c in df.columns:
        if pred(str(c).lower()):
            return c
    return None


def _analyze_sheet(df: pd.DataFrame, sheet: str):
    """Split one inventory sheet into published cells and suppressed cells.

    Returns ``(published, suppressed, base)`` where:

    - ``published`` maps the cell key to the published int (0 and dash included)
    - ``suppressed`` is a list of row records with no imputation yet
    - ``base`` maps ``(row_index, column)`` to the int a sum should use before
      imputation (0 for blank). Suppressed cells are absent from ``base``.
    """
    work = df.copy()
    country_col = _find_named_col(
        work, lambda n: "country" in n or "chargeability" in n
    )
    pref_col = _find_named_col(
        work, lambda n: "preference" in n or ("category" in n and "priority" not in n)
    )
    status_col = _find_named_col(work, lambda n: "visa" in n and "status" in n)
    month_col = _find_named_col(work, lambda n: "month" in n)
    year_cols = [
        c for c in work.columns
        if "Priority Date Year" in str(c) or "Prior Years" in str(c)
    ]

    # Chargeability and category are often filled only on the first row of a block.
    for col in (country_col, pref_col, status_col):
        if col is not None:
            work[col] = work[col].ffill()

    published: dict[tuple, int] = {}
    suppressed: list[dict] = []
    base: dict[tuple, int] = {}
    fallback_country = _SHEET_COUNTRY.get(str(sheet), "")

    for idx, row in work.iterrows():
        country = _norm(row[country_col]) if country_col is not None else ""
        if not country:
            country = fallback_country
        category = _norm(row[pref_col]) if pref_col is not None else ""
        status = _norm(row[status_col]) if status_col is not None else ""
        month = _norm(row[month_col]) if month_col is not None else ""
        for col in year_cols:
            raw = row[col]
            key = _cell_key(sheet, country, category, status, month, col)
            token = _marker_token(raw)
            if token:
                suppressed.append({
                    "sheet": str(sheet),
                    "row_index": idx,
                    "column": col,
                    "country": country,
                    "category": category,
                    "visa_status": status,
                    "pd_month": month,
                    "pd_year": str(col),
                    "marker": token,
                    "_key": key,
                })
                continue
            number = _published_number(raw)
            if number is None:
                parsed = _parse_val(raw)
                base[(idx, col)] = 0 if parsed is None else parsed
            else:
                published[key] = number
                base[(idx, col)] = number
    return published, suppressed, base


def _published_index(path) -> dict[tuple, int]:
    """Published year-column cells in one inventory workbook, cached by path."""
    key = str(Path(path).resolve())
    cached = _PUBLISHED_CACHE.get(key)
    if cached is not None:
        return cached
    published: dict[tuple, int] = {}
    try:
        xl = pd.ExcelFile(path)
    except Exception:
        _PUBLISHED_CACHE[key] = published
        return published
    for sheet in xl.sheet_names:
        if str(sheet).lower().startswith("how to"):
            continue
        try:
            df = xl.parse(sheet, header=3)
        except Exception:
            continue
        pub, _suppressed, _base = _analyze_sheet(df, sheet)
        published.update(pub)
    _PUBLISHED_CACHE[key] = published
    return published


class InventoryParser(BaseParser):
    """
    Parser for USCIS EB Inventory Excel files.
    Handles the pivoted format (years as columns).

    Use InventoryParser("explicit/path.xlsx") for tests / pinned data.
    Use InventoryParser.latest(data_dir=...) for runtime / drop-in new data files
    (auto-selects newest by parsed date or mtime under the supplied data_dir).

    Disclosure suppression
    ----------------------
    USCIS writes ``D`` ("Disclosure standards not met") in a count cell instead
    of a number. Those cells are flagged on ``suppressed_cells()`` — country,
    category, visa status, priority-date month, and the ``Priority Date Year``
    column — and are not coerced to 0 or 1.

    Totals the predict uses (queue, backlogs, cumulative demand) impute each
    flagged cell by carrying forward the last *published* value of the same
    cell from the most recent earlier ``eb_inventory_*.xlsx`` in the same
    directory. A published 0 or ``-`` counts; a blank or another ``D`` does
    not, so the search keeps walking backward. When no earlier file publishes
    the cell, it stays missing (adds nothing to the total) and
    ``missing`` is set on the report.

    Column labels
    -------------
    ``header=3`` is Excel row 4, the source header row. ``Priority Date Year -
    YYYY`` is read from that row verbatim. On the FY2026 workbooks column M is
    ``Priority Date Year - 2024`` and column N is ``Priority Date Year - 2025``;
    the labels are not shifted by one year.
    """

    # Cache loaded sheets to avoid re-reading the same Excel file
    _sheet_cache: dict[str, pd.DataFrame] = {}

    @classmethod
    def latest(cls, data_dir: str = "data") -> "InventoryParser":
        """Thin wrapper: return parser for the latest discovered (or fallback) inventory file under data_dir."""
        path = get_latest_inventory_path(data_dir)
        return cls(path)

    # ──────────────────────────────────────────────
    # Snapshot series (queue trend across monthly releases)
    # ──────────────────────────────────────────────

    @classmethod
    def snapshots(cls, data_dir: str = "data") -> list[dict]:
        """Every inventory release on disk as a dated series, oldest first.

        USCIS publishes the EB I-485 inventory as a monthly point-in-time
        snapshot. Reading only the newest one (see `latest`) gives the queue
        depth but not its direction; the series makes the observed drawdown
        measurable instead of assumed.

        Returns [{"year", "month", "label", "file", "backlogs"}], where backlogs
        is the nested {country: {category: pending}} structure from
        `get_all_eb_backlogs`. Snapshots whose filenames carry no parseable date
        are skipped, since they cannot be placed on a timeline.
        """
        series = []
        for path in get_inventory_paths(data_dir):
            date = date_from_filename(path)
            if date is None:
                continue
            year, month = date
            try:
                backlogs = cls(str(path)).get_all_eb_backlogs()
            except Exception:
                # A malformed or partial release must not break the series
                continue
            series.append({
                "year": year,
                "month": month,
                "label": f"{_MONTH_NAMES[month]} {year}",
                "file": path.name,
                "backlogs": backlogs,
            })
        series.sort(key=lambda s: (s["year"], s["month"]))
        return series

    @classmethod
    def burn_rate(
        cls,
        country: str = "India",
        category: str = "EB1",
        data_dir: str = "data",
    ) -> dict:
        """Observed change in one queue between the oldest and newest snapshot.

        A negative `per_month` means the queue is draining (visas issued faster
        than new filings arrive); positive means it is growing.

        Note this is *net* movement, not visa issuance: the queue also grows from
        new I-485 filings, so this understates gross throughput. It is the
        observed trend, which is what a projection should be calibrated against.
        """
        series = cls.snapshots(data_dir)
        points = [
            {
                "year": s["year"],
                "month": s["month"],
                "label": s["label"],
                "pending": s["backlogs"].get(country, {}).get(category),
            }
            for s in series
        ]
        points = [p for p in points if p["pending"] is not None]

        result = {
            "country": country,
            "category": category,
            "points": points,
            "months_covered": len(points),
            "change": None,
            "per_month": None,
            "first": points[0] if points else None,
            "last": points[-1] if points else None,
        }
        if len(points) < 2:
            return result

        first, last = points[0], points[-1]
        elapsed = (last["year"] - first["year"]) * 12 + (last["month"] - first["month"])
        change = last["pending"] - first["pending"]
        result["change"] = change
        if elapsed > 0:
            result["per_month"] = round(change / elapsed, 1)
            result["months_elapsed"] = elapsed
        return result

    def _load_sheet(self, sheet_name: str) -> pd.DataFrame:
        """Load a sheet by name, with caching."""
        cache_key = f"{self.file_path}::{sheet_name}"
        if cache_key not in self._sheet_cache:
            self._sheet_cache[cache_key] = pd.read_excel(
                self.file_path, sheet_name=sheet_name, header=3
            )
        return self._sheet_cache[cache_key]

    def _earlier_inventory_files(self) -> list[Path]:
        """Inventory workbooks in the same directory dated strictly before this one."""
        current = Path(self.file_path).resolve()
        cur = date_from_filename(current)
        if cur is None:
            return []
        earlier = []
        for path in get_inventory_paths(str(current.parent)):
            if path.resolve() == current:
                continue
            dated = date_from_filename(path)
            if dated is not None and dated < cur:
                earlier.append(path)
        earlier.sort(key=lambda p: date_from_filename(p) or (0, 0), reverse=True)
        return earlier

    def _ensure_resolved(self) -> None:
        """Flag every suppressed year-cell and resolve the int each sum should use.

        Imputation walks earlier inventory files, most recent first, and takes
        the first published number for the same sheet / country / category /
        visa status / PD month / PD year column. See the class docstring.
        """
        if getattr(self, "_resolved_ready", False):
            return

        resolved: dict[tuple, int] = {}
        report: list[dict] = []
        published: dict[tuple, int] = {}

        try:
            sheet_names = pd.ExcelFile(self.file_path).sheet_names
        except Exception:
            sheet_names = []

        for sheet in sheet_names:
            if str(sheet).lower().startswith("how to"):
                continue
            try:
                df = self._load_sheet(sheet)
            except Exception:
                continue
            pub, suppressed, base = _analyze_sheet(df, sheet)
            published.update(pub)
            for (idx, col), value in base.items():
                resolved[(str(sheet), idx, col)] = value
            report.extend(suppressed)

        _PUBLISHED_CACHE[str(Path(self.file_path).resolve())] = published

        for rec in report:
            imputed: int | None = None
            imputed_from: str | None = None
            for prior in self._earlier_inventory_files():
                prior_pub = _published_index(prior)
                if rec["_key"] in prior_pub:
                    imputed = prior_pub[rec["_key"]]
                    imputed_from = Path(prior).name
                    break
            rec["imputed_value"] = imputed
            rec["imputed_from"] = imputed_from
            rec["missing"] = imputed is None
            resolved[(rec["sheet"], rec["row_index"], rec["column"])] = (
                0 if imputed is None else int(imputed)
            )

        self._resolved = resolved
        self._suppressed_report = [
            {k: v for k, v in rec.items() if k != "_key"} for rec in report
        ]
        self._resolved_ready = True

    def suppressed_cells(self) -> list[dict]:
        """Every disclosure-suppressed count cell in this workbook.

        Each record has ``country``, ``category``, ``visa_status``,
        ``pd_month``, ``pd_year`` (the source ``Priority Date Year`` header),
        ``sheet``, ``marker``, ``imputed_value`` (int, or None when no earlier
        file publishes the cell), ``imputed_from`` (filename or None), and
        ``missing``.
        """
        self._ensure_resolved()
        return [dict(rec) for rec in self._suppressed_report]

    @property
    def suppressed_cell_count(self) -> int:
        return len(self.suppressed_cells())

    @property
    def suppressed_unimputed_count(self) -> int:
        return sum(1 for rec in self.suppressed_cells() if rec["missing"])

    def _sum_frame_column(self, sheet_name: str, frame: pd.DataFrame, col) -> int:
        """Sum one year column over ``frame`` using imputed values for D cells."""
        self._ensure_resolved()
        sheet = str(sheet_name)
        total = 0
        for idx in frame.index:
            total += self._resolved.get((sheet, idx, col), 0)
        return total

    def _sum_category(self, sheet_name: str, category_substr: str) -> int:
        """Sum all Priority Date Year columns for rows matching category_substr. Returns primary count (no multiplier)."""
        df = self._load_sheet(sheet_name)
        pref_col = self._find_pref_col(df)
        mask = df[pref_col].astype(str).str.contains(category_substr, case=False, na=False)
        filtered = df[mask]
        year_cols = [c for c in df.columns if "Priority Date Year" in str(c) or "Prior Years" in str(c)]
        total = 0
        for col in year_cols:
            total += self._sum_frame_column(sheet_name, filtered, col)
        return total

    @staticmethod
    def _find_pref_col(df: pd.DataFrame) -> str:
        """Find the Preference Category column."""
        for c in df.columns:
            if "preference" in str(c).lower() or "category" in str(c).lower():
                return c
        return df.columns[1]

    def load_india_eb1(self) -> pd.DataFrame:
        """Loads specifically the India EB1 sheet."""
        self.df = self._load_sheet(_SHEET_MAP["India_EB1"])
        return self.df

    # ──────────────────────────────────────────────
    # All-country / all-category methods
    # ──────────────────────────────────────────────

    def get_all_eb1_backlogs(self) -> dict[str, int]:
        """Return EB-1 pending I-485 totals for each country group.

        NO multiplier applied — the I-485 inventory already counts each person
        individually (principal + derivatives each file their own I-485).
        Returns dict like {"India": 22340, "China": 4513, "ROW": 32286, ...}
        """
        result = {}
        result["India"] = self._sum_category(_SHEET_MAP["India_EB1"], _CATEGORY_FILTERS["EB1"])
        for key in ["China", "ROW", "Mexico", "Philippines"]:
            result[key] = self._sum_category(_SHEET_MAP[key], _CATEGORY_FILTERS["EB1"])
        return result

    def get_all_eb_backlogs(self) -> dict[str, dict[str, int]]:
        """Return all EB category I-485 backlogs for each country group.

        NO multiplier — I-485 inventory already includes dependents.
        Returns nested dict: {"India": {"EB1": 22340, "EB2": 27401, ...}, ...}
        """
        result = {}

        # India: EB1/EW3/EB4/EB5 from sheet 1, EB2/EB3 from sheet 2
        india_sheet1 = _SHEET_MAP["India_EB1"]
        india_sheet2 = _SHEET_MAP["India_EB23"]
        result["India"] = {
            "EB1": self._sum_category(india_sheet1, _CATEGORY_FILTERS["EB1"]),
            "EB2": self._sum_category(india_sheet2, _CATEGORY_FILTERS["EB2"]),
            "EB3": self._sum_category(india_sheet2, _CATEGORY_FILTERS["EB3"]),
            "EB4": self._sum_category(india_sheet1, _CATEGORY_FILTERS["EB4"]),
            "EB5": self._sum_category(india_sheet1, _CATEGORY_FILTERS["EB5"]),
        }

        # China, ROW, Mexico, Philippines: all categories in one sheet each
        for key in ["China", "ROW", "Mexico", "Philippines"]:
            sheet = _SHEET_MAP[key]
            result[key] = {}
            for cat_key, cat_filter in _CATEGORY_FILTERS.items():
                if cat_key == "EW3":
                    continue
                val = self._sum_category(sheet, cat_filter)
                if val > 0:
                    result[key][cat_key] = val

        return result

    # ──────────────────────────────────────────────
    # Legacy method (unchanged interface)
    # ──────────────────────────────────────────────

    def get_india_eb1_by_visa_status(self) -> dict:
        """India EB-1 pending I-485 persons split by USCIS 'Visa Status'.

        USCIS marks each pending I-485 as 'Available' (priority date current on
        the Final Action Dates chart) or 'Awaiting Availability' (filed off the
        Dates for Filing chart, still waiting for a number).

        The 'Awaiting Availability' group is the overlap with the I-140
        "Approved Petitions Awaiting Visa Availability" report, which is also
        defined against the FAD chart and does not exclude people who already
        have an I-485 on file. Counts are persons (principal + derivatives),
        matching the rest of the inventory — no multiplier.
        """
        if self.df is None:
            self.load_india_eb1()

        pref_col = self._find_pref_col(self.df)
        status_col = next(
            (c for c in self.df.columns if "visa status" in str(c).lower()), None
        )
        if status_col is None:
            return {}

        eb1_mask = self.df[pref_col].astype(str).str.contains(
            "1st", case=False, na=False
        ) | self.df[pref_col].astype(str).str.contains("EB1", case=False, na=False)
        eb1_df = self.df[eb1_mask]

        year_cols = [
            c
            for c in self.df.columns
            if "Priority Date Year" in str(c) or "Prior Years" in str(c)
        ]

        out: dict[str, int] = {}
        for status, group in eb1_df.groupby(eb1_df[status_col].astype(str).str.strip()):
            total = 0
            for col in year_cols:
                total += self._sum_frame_column(_SHEET_MAP["India_EB1"], group, col)
            out[status] = total
        return out

    def get_india_eb1_queue(
        self, cutoff_month: int = None, cutoff_year: int = None
    ) -> dict:
        """
        Calculates India EB-1 queue by summing all Priority Date Year columns for EB-1 rows.
        Dynamically handles 2016-2025+ reports. cutoff filters PDs strictly before cutoff for 'backlog_ahead'.

        NO multiplier applied — the I-485 inventory already counts each person
        (principal + derivatives) individually. Each count = one visa number needed.
        """
        if self.df is None:
            self.load_india_eb1()

        pref_col = self._find_pref_col(self.df)

        eb1_mask = self.df[pref_col].astype(str).str.contains(
            "1st", case=False, na=False
        ) | self.df[pref_col].astype(str).str.contains("EB1", case=False, na=False)
        eb1_df = self.df[eb1_mask].copy()

        year_cols = [
            c
            for c in self.df.columns
            if "Priority Date Year" in str(c) or "Prior Years" in str(c)
        ]

        total = 0
        mountain = 0
        valley = 0

        for col in year_cols:
            col_sum = self._sum_frame_column(_SHEET_MAP["India_EB1"], eb1_df, col)
            total += col_sum

            if "Prior Years" in str(col):
                mountain += col_sum
                continue

            try:
                year_str = str(col).split("-")[-1].strip()
                year = int(year_str)
            except Exception:
                valley += col_sum
                continue

            if cutoff_year is not None:
                if year < cutoff_year:
                    mountain += col_sum
                else:
                    valley += col_sum
            else:
                if year <= 2023:
                    mountain += col_sum
                else:
                    valley += col_sum

        return {
            "mountain": mountain,
            "valley": valley,
            "total": total,
        }

    # ──────────────────────────────────────────────
    # Cumulative demand for FAD solving
    # ──────────────────────────────────────────────

    # Month name → number mapping for PD Month rows
    _MONTH_NUMBERS: dict[str, int] = {
        "January": 1, "February": 2, "March": 3, "April": 4,
        "May": 5, "June": 6, "July": 7, "August": 8,
        "September": 9, "October": 10, "November": 11, "December": 12,
    }

    def get_cumulative_demand(
        self,
        cutoff_year: int,
        cutoff_month: int,
        category: str = "EB1",
        sheet_key: str | None = None,
    ) -> int:
        """Sum all pending I-485s with priority date strictly before cutoff.

        Uses the PD Year columns and PD Month rows to compute cumulative
        demand.  For years < cutoff_year, ALL months are included.  For the
        cutoff year, only months < cutoff_month are included.  "Prior Years"
        column always counts (pre-dates any cutoff year in the data range).

        Includes BOTH "Available" and "Awaiting Availability" visa status rows.
        NO multiplier applied — I-485 inventory already includes dependents.

        Args:
            cutoff_year:  The year component of the cutoff date.
            cutoff_month: The month component (1-12).  Only PD months
                          *strictly less than* this value are included for
                          the cutoff year.
            category:     EB category key from _CATEGORY_FILTERS (default "EB1").
            sheet_key:    Override _SHEET_MAP key.  If None, auto-selects:
                          "India_EB1" for EB1/EW3/EB4/EB5, "India_EB23" for
                          EB2/EB3.

        Returns:
            Total pending I-485 count with PD before the cutoff.
        """
        # Resolve sheet
        if sheet_key is None:
            if category in ("EB2", "EB3"):
                sheet_key = "India_EB23"
            else:
                sheet_key = "India_EB1"
        sheet_name = _SHEET_MAP[sheet_key]

        df = self._load_sheet(sheet_name)
        pref_col = self._find_pref_col(df)
        cat_substr = _CATEGORY_FILTERS.get(category, category)

        # Filter to matching category rows (both visa statuses)
        mask = df[pref_col].astype(str).str.contains(cat_substr, case=False, na=False)
        filtered = df[mask]

        if filtered.empty:
            return 0

        # Identify year columns
        year_cols = [
            c for c in df.columns
            if "Priority Date Year" in str(c) or "Prior Years" in str(c)
        ]

        # Identify month column
        month_col: str | None = None
        for c in df.columns:
            if "month" in str(c).lower() and "priority" in str(c).lower():
                month_col = c
                break
        if month_col is None:
            # Fallback: use the legacy whole-year sum (no month granularity)
            return self._sum_category(sheet_name, cat_substr)

        total = 0

        for col in year_cols:
            col_str = str(col)

            if "Prior Years" in col_str:
                # Prior Years always before any cutoff — include all rows
                total += self._sum_frame_column(sheet_name, filtered, col)
                continue

            # Extract year from column header ("Priority Date Year - 2022")
            try:
                col_year = int(col_str.split("-")[-1].strip())
            except (ValueError, IndexError):
                continue

            if col_year < cutoff_year:
                # Entire year is before cutoff — include all months
                total += self._sum_frame_column(sheet_name, filtered, col)
            elif col_year == cutoff_year:
                # Only include months strictly before cutoff_month
                self._ensure_resolved()
                for idx, row in filtered.iterrows():
                    month_name = str(row[month_col]).strip()
                    month_num = self._MONTH_NUMBERS.get(month_name, 0)
                    if 0 < month_num < cutoff_month:
                        total += self._resolved.get((sheet_name, idx, col), 0)
            # col_year > cutoff_year: skip entirely

        return total
