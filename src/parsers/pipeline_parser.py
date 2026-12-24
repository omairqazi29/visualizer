from .base import BaseParser
from datetime import datetime
import calendar
import re

import pandas as pd
from openpyxl import load_workbook

from ..data_discovery import get_latest_pipeline_path, MONTHS_MAP
from ..constants import get_data_driven_multipliers


# Column header substrings for each EB category in the I-140 pipeline file
_PIPELINE_COL_MAP = {
    "EB1": "1st",
    "EB2": "2nd",
    "EB3_skilled": "3rd (Professional",   # "3rd (Professional and Skilled)"
    "EB3_other": "3rd (Other",            # "3rd (Other)"
    "EB4": "4th",
    "EB5": "5th",
}


def _get_category_multipliers() -> dict[str, float]:
    """Build pipeline category multipliers from DHS Yearbook Table 7 data.

    Maps pipeline column keys (EB1, EB2, EB3_skilled, EB3_other, EB4, EB5)
    to data-driven multipliers.  Falls back to hardcoded constants if CSV
    is unavailable.
    """
    m = get_data_driven_multipliers()
    return {
        "EB1": m.get("EB1", 2.5),
        "EB2": m.get("EB2", 2.0),
        "EB3_skilled": m.get("EB3", 2.1),
        "EB3_other": m.get("EB3", 2.1),
        "EB4": m.get("EB4", 2.35),
        "EB5": m.get("EB5", 2.55),
    }

# Country row labels in the pipeline file
_PIPELINE_COUNTRIES = ["India", "China", "Mexico", "Philippines", "Rest of the World"]


class PipelineParser(BaseParser):
    """
    Parser for Form I-140 Performance data.

    Use PipelineParser("explicit/path.xlsx") for tests / pinned data.
    Use PipelineParser.latest(data_dir=...) for runtime / drop-in new pipeline files
    (auto-selects overall newest by date/mtime under the supplied data_dir).
    """

    @classmethod
    def latest(cls, data_dir: str = "data") -> "PipelineParser":
        """Thin wrapper: return parser for the latest discovered (or fallback) pipeline file under data_dir."""
        path = get_latest_pipeline_path(data_dir)
        return cls(path)

    def load_data(self, prevent_recursion: bool = False, **kwargs) -> pd.DataFrame:
        """Finds header for I-140 performance report."""
        if not prevent_recursion:
            self.find_header_row(["Country", "TOTAL"], max_rows=15)
        else:
            super().load_data(**kwargs)
        return self.df

    def _find_col(self, substr: str) -> str | None:
        """Find column whose header contains substr (case-insensitive)."""
        if self.df is None:
            return None
        for c in self.df.columns:
            if substr.lower() in str(c).lower():
                return c
        return None

    def _get_cell(self, country: str, col_substr: str) -> int:
        """Get a single cell value by country row and column substring."""
        if self.df is None:
            return 0
        col = self._find_col(col_substr)
        if col is None:
            return 0
        self.normalize_disclosure_values([col])
        row = self.df[self.df.iloc[:, 0].str.contains(country, case=False, na=False)]
        if row.empty:
            return 0
        val = row[col].values[0]
        try:
            return int(val)
        except (ValueError, TypeError):
            return 0

    def get_india_eb1_backlog(self) -> int:
        """Extracts the India EB-1 backlog from the performance data (with dependent multiplier)."""
        if self.df is None:
            self.load_data()
        multiplier = _get_category_multipliers().get("EB1", self.DEPENDENT_MULTIPLIER)
        return int(self._get_cell("India", _PIPELINE_COL_MAP["EB1"]) * multiplier)

    def get_as_of_date(self) -> datetime | None:
        """Report as-of date from the workbook header, else from the filename.

        USCIS prints 'As of September 2026' on the performance report. The
        pipeline window must use that date, not datetime.today(), so the
        predict stays stable as the calendar moves. FY quarter filenames
        fall back to the last day of the quarter.
        """
        parsed = self._parse_as_of_from_workbook()
        if parsed is not None:
            return parsed
        return self._parse_as_of_from_filename()

    def _parse_as_of_from_workbook(self) -> datetime | None:
        try:
            wb = load_workbook(self.file_path, read_only=True, data_only=True)
            ws = wb[wb.sheetnames[0]]
            for row in ws.iter_rows(max_row=8, max_col=1, values_only=True):
                text = str(row[0] or "")
                match = re.search(
                    r"as of\s+([A-Za-z]+)\s+(\d{4})", text, flags=re.IGNORECASE
                )
                if not match:
                    continue
                month = MONTHS_MAP.get(match.group(1).upper())
                year = int(match.group(2))
                if month:
                    last_day = calendar.monthrange(year, month)[1]
                    return datetime(year, month, last_day)
        except Exception:
            return None
        return None

    def _parse_as_of_from_filename(self) -> datetime | None:
        name = str(self.file_path).upper()
        match = re.search(r"(?:FY)?(\d{4})[_-]?Q([1-4])", name)
        if not match:
            return None
        fy = int(match.group(1))
        quarter = int(match.group(2))
        # USCIS FY quarters: Q1 Oct-Dec, Q2 Jan-Mar, Q3 Apr-Jun, Q4 Jul-Sep.
        end_month = {1: 12, 2: 3, 3: 6, 4: 9}[quarter]
        year = fy - 1 if quarter == 1 else fy
        last_day = calendar.monthrange(year, end_month)[1]
        return datetime(year, end_month, last_day)

    def get_all_eb_pipeline(self) -> dict[str, dict[str, int]]:
        """Return all EB category pipeline totals (with category-specific dependent multipliers).

        I-140 pipeline counts primary beneficiaries only. Each category uses its own
        multiplier from DHS Yearbook Table 7 data (data-driven, auto-updated).
        Returns nested dict: {"India": {"EB1": 51480, "EB2": 692658, ...}, ...}
        """
        if self.df is None:
            self.load_data()

        cat_multipliers = _get_category_multipliers()
        result = {}
        for country in _PIPELINE_COUNTRIES:
            key = "ROW" if "Rest" in country else country
            entry = {}
            for cat_key, col_substr in _PIPELINE_COL_MAP.items():
                val = self._get_cell(country, col_substr)
                if val > 0:
                    mult = cat_multipliers.get(cat_key, self.DEPENDENT_MULTIPLIER)
                    entry[cat_key] = int(val * mult)
            if entry:
                result[key] = entry
        return result
