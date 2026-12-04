"""Validate downloaded / existing data files using project parsers.

This is a QA gate for data quality — not a security boundary. Security checks
(path allowlist, host allowlist, size limits) happen in scanner/fetcher/security.
In PR mode, unknown kinds and paths outside data/ fail closed.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence

# Ensure project root on path
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from .registry import DATA_DIR, PROJECT_ROOT
from .scanner import RemoteCandidate
from .security import is_under_data_dir


@dataclass
class ValidationItem:
    path: str
    kind: str
    ok: bool
    message: str = ""
    detail: str = ""
    # Set for inventory files: disclosure-suppressed count cells the parser flagged.
    suppressed_cells: Optional[int] = None
    suppressed_unimputed: Optional[int] = None

    def to_dict(self) -> dict:
        payload = {
            "path": self.path,
            "kind": self.kind,
            "ok": self.ok,
            "message": self.message,
            "detail": self.detail,
        }
        if self.suppressed_cells is not None:
            payload["suppressed_cells"] = self.suppressed_cells
        if self.suppressed_unimputed is not None:
            payload["suppressed_unimputed"] = self.suppressed_unimputed
        return payload


@dataclass
class ValidationReport:
    items: List[ValidationItem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(i.ok for i in self.items) if self.items else True

    def to_dict(self) -> dict:
        return {"ok": self.ok, "items": [i.to_dict() for i in self.items]}


# Same filename shapes the scanner already accepts (registry link patterns) and
# the parsers already discover. FY / quarter / version suffixes are not listed
# one-off: any matching drop-in is a known kind.
#   AllFormsParser glob: quarterly_all_forms*.xlsx
#   registry uscis_i485_perf: quarterly_all_forms | all.?forms.*fy\d{4}
#   I140RADPParser glob: i140_fy*.xlsx
#   registry uscis_i140: i140_fy\d{4}
#   I485FlowParser glob: data/USCIS_I485/monthly_*.csv
#   I485FlowParser._parse_monthly_csv: monthly_{month}_{year}.csv
#   registry uscis_i485_monthly_csv renames appropriation_requirement_* to that shape
_ALL_FORMS_NAME = re.compile(r"quarterly_all_forms|all.?forms.*fy\d{4}")
_I140_RADP_NAME = re.compile(r"i140_fy\d{4}")
# Full English month names, any year. Matches the names already on disk
# (monthly_july_2026.csv, …) and the rename in _normalize_uscis_monthly_report_name.
_I485_MONTHLY_NAME = re.compile(
    r"^monthly_("
    r"january|february|march|april|may|june|july|august|"
    r"september|october|november|december"
    r")_\d{4}\.csv$"
)


def _kind_for_path(path: Path) -> str:
    name = path.name.lower()
    parent = path.parent.name
    if parent == "DOS" or "IV Issuances by FSC" in path.name:
        return "dos"
    if name.startswith("eb_inventory"):
        return "inventory"
    if "i485_performance" in name or "i485_performancedata" in name:
        return "i485_perf"
    if "i140_rec" in name:
        return "i140_receipts"
    if "eb_i140" in name or ("performance" in name and "i140" in name):
        return "pipeline"
    # After receipts/performance so i140_rec_* and eb_i140_* keep their kinds.
    if _I140_RADP_NAME.search(name):
        return "i140_radp"
    if _ALL_FORMS_NAME.search(name):
        return "all_forms"
    # After the workbook kinds above so i485_perf / all_forms in the same
    # directory keep their names. I485FlowParser only reads this shape here.
    if parent == "USCIS_I485" and _I485_MONTHLY_NAME.match(name):
        return "i485_monthly"
    if parent == "DHS_Yearbook":
        return "dhs"
    if parent == "DOL_PERM" or "perm_disclosure" in name.lower() or "perm_disclosure" in name:
        return "perm"
    if parent == "visa_bulletin":
        return "visa_bulletin"
    if name == ".seen_bulletins.txt":
        return "visa_bulletin"
    return "unknown"


def _is_d_marker(value) -> bool:
    """Hard-coded ``D`` check used to catch a parser that stopped flagging them.

    Independent of ``InventoryParser``: if the parser's marker helper is changed
    to ignore ``D`` and the cells are coerced to 0, this still counts them.
    """
    if not isinstance(value, str):
        return False
    return "".join(value.strip().upper().split()) == "D"


def count_inventory_suppressed_markers(path: Path) -> tuple[int, int]:
    """Re-read an inventory workbook and count suppressed year-column cells.

    Returns ``(d_cells, marker_cells)``. ``d_cells`` is the hard-coded ``D``
    count. ``marker_cells`` uses the parser's marker set (``D`` plus similar
    tokens) so NA / ``*`` cannot be zeroed quietly either. Header row is Excel
    row 4, the same row the parser labels ``Priority Date Year - YYYY``.
    """
    import pandas as pd

    from src.parsers.inventory_parser import is_suppressed_marker

    d_cells = 0
    marker_cells = 0
    xl = pd.ExcelFile(path)
    for sheet in xl.sheet_names:
        if str(sheet).lower().startswith("how to"):
            continue
        df = xl.parse(sheet, header=3)
        year_cols = [
            c for c in df.columns
            if "Priority Date Year" in str(c) or "Prior Years" in str(c)
        ]
        for col in year_cols:
            for value in df[col]:
                if _is_d_marker(value):
                    d_cells += 1
                if is_suppressed_marker(value):
                    marker_cells += 1
    return d_cells, marker_cells


def _validate_xlsx_openable(path: Path, kind: str, label: str) -> ValidationItem:
    import pandas as pd

    xl = pd.ExcelFile(path)
    if not xl.sheet_names:
        return ValidationItem(str(path), kind, False, f"{label}: no sheets")
    return ValidationItem(
        str(path), kind, True, f"{label} readable ({len(xl.sheet_names)} sheets)"
    )


def validate_path(path: Path, *, strict_unknown: bool = False) -> ValidationItem:
    """Run an appropriate lightweight parser check on one file.

    Args:
        strict_unknown: if True, kind==unknown fails (use in PR mode).
    """
    path = Path(path)
    if not path.exists():
        return ValidationItem(str(path), "missing", False, "file does not exist")

    if path.is_file() and path.stat().st_size == 0:
        return ValidationItem(str(path), _kind_for_path(path), False, "empty file")

    kind = _kind_for_path(path)
    try:
        if kind == "dos":
            # Validate THIS file specifically first (not whole dir — avoids masking corrupt new file)
            item = _validate_xlsx_openable(path, kind, "DOS xlsx")
            if not item.ok:
                return item
            # Try single-file DOSParser load
            try:
                from src.parsers.dos_parser import DOSParser

                parser = DOSParser(str(path))
                if hasattr(parser, "load_data"):
                    df = parser.load_data()
                    if df is not None and hasattr(df, "__len__") and len(df) == 0:
                        return ValidationItem(
                            str(path), kind, False, "DOSParser returned 0 rows for this file"
                        )
                    n = len(df) if df is not None and hasattr(df, "__len__") else "?"
                    return ValidationItem(
                        str(path), kind, True, f"DOSParser single-file OK ({n} rows)", detail=path.name
                    )
            except Exception as e:  # noqa: BLE001
                # openpyxl passed; parser may still fail on schema — report failure strictly
                return ValidationItem(
                    str(path), kind, False, f"DOSParser single-file failed: {type(e).__name__}: {e}"
                )
            return item

        if kind == "inventory":
            from src.parsers.inventory_parser import InventoryParser

            p = InventoryParser(str(path))
            stats = p.get_india_eb1_queue()
            flagged = p.suppressed_cells()
            flagged_n = len(flagged)
            flagged_d = sum(1 for rec in flagged if rec.get("marker") == "D")
            unimputed = sum(1 for rec in flagged if rec.get("missing"))
            raw_d, raw_markers = count_inventory_suppressed_markers(path)
            summary = (
                f"India EB-1 total={stats.get('total', '?')}; "
                f"suppressed_cells={flagged_n}; unimputed={unimputed}"
            )
            # A D cell the parser did not list was coerced into the numeric
            # totals (historically as 0, or as the old sentinel 1). Fail closed.
            unflagged_d = raw_d - flagged_d
            unflagged_markers = raw_markers - flagged_n
            if unflagged_d > 0 or unflagged_markers > 0:
                left = max(unflagged_d, unflagged_markers)
                return ValidationItem(
                    str(path),
                    kind,
                    False,
                    (
                        f"InventoryParser left {left} suppressed cell(s) "
                        f"unflagged/silently zeroed "
                        f"(raw_D={raw_d}, flagged_D={flagged_d}, "
                        f"raw_markers={raw_markers}, flagged={flagged_n})"
                    ),
                    detail=summary,
                    suppressed_cells=flagged_n,
                    suppressed_unimputed=unimputed,
                )
            return ValidationItem(
                str(path),
                kind,
                True,
                f"InventoryParser OK ({summary})",
                detail=summary,
                suppressed_cells=flagged_n,
                suppressed_unimputed=unimputed,
            )

        if kind == "pipeline":
            from src.parsers.pipeline_parser import PipelineParser

            pp = PipelineParser(str(path))
            pp.load_data()
            return ValidationItem(str(path), kind, True, "PipelineParser load_data OK")

        if kind == "i140_receipts":
            # Strict: must open as xlsx; try parser if constructible
            item = _validate_xlsx_openable(path, kind, "I-140 receipts xlsx")
            if not item.ok:
                return item
            try:
                from src.parsers.i140_receipts_parser import I140ReceiptsParser

                parser = I140ReceiptsParser(str(path))
                if hasattr(parser, "load_data"):
                    parser.load_data()
                return ValidationItem(str(path), kind, True, "I140ReceiptsParser OK")
            except Exception as e:  # noqa: BLE001
                return ValidationItem(
                    str(path),
                    kind,
                    False,
                    f"I140ReceiptsParser failed: {type(e).__name__}: {e}",
                )

        if kind == "i485_perf":
            return _validate_xlsx_openable(path, kind, "I-485 perf")

        if kind == "all_forms":
            # AllFormsParser swallows unreadable workbooks and returns []. Require
            # rows so a truncated or wrong-schema download fails the PR gate.
            item = _validate_xlsx_openable(path, kind, "All forms")
            if not item.ok:
                return item
            from src.parsers.all_forms_parser import AllFormsParser

            rows = AllFormsParser(str(path)).get_all_forms()
            if not rows:
                return ValidationItem(
                    str(path), kind, False, "AllFormsParser returned no form rows"
                )
            return ValidationItem(
                str(path), kind, True, f"AllFormsParser OK ({len(rows)} forms)"
            )

        if kind == "i140_radp":
            item = _validate_xlsx_openable(path, kind, "I-140 RADP")
            if not item.ok:
                return item
            from src.parsers.i140_radp_parser import I140RADPParser

            summary = I140RADPParser(str(path)).get_summary()
            if not summary:
                return ValidationItem(
                    str(path), kind, False, "I140RADPParser returned no quarters"
                )
            return ValidationItem(
                str(path),
                kind,
                True,
                f"I140RADPParser OK ({len(summary)} quarter(s))",
            )

        if kind == "i485_monthly":
            # Same single-file path I485FlowParser uses for monthly_*.csv.
            # A truncated or wrong-schema download returns None (no I-485 rows)
            # and must fail the PR gate rather than pass as "file present".
            from src.parsers.i485_parser import I485FlowParser

            record = I485FlowParser()._parse_monthly_csv(str(path))
            if not record:
                return ValidationItem(
                    str(path),
                    kind,
                    False,
                    "I485FlowParser returned no monthly I-485 rows",
                )
            return ValidationItem(
                str(path),
                kind,
                True,
                f"I485FlowParser OK ({record.get('period', '?')})",
            )

        if kind == "dhs":
            return _validate_xlsx_openable(path, kind, "DHS xlsx")

        if kind == "perm":
            if path.suffix.lower() == ".zip":
                size = path.stat().st_size
                if size == 0:
                    return ValidationItem(str(path), kind, False, "empty zip")
                return ValidationItem(str(path), kind, True, f"PERM zip present ({size} bytes)")
            return _validate_xlsx_openable(path, kind, "PERM xlsx")

        if kind == "visa_bulletin":
            if path.suffix.lower() == ".csv":
                import pandas as pd

                df = pd.read_csv(path)
                return ValidationItem(str(path), kind, True, f"VB CSV OK ({len(df)} rows)")
            if path.name == ".seen_bulletins.txt":
                return ValidationItem(str(path), kind, True, "visa_bulletin sidecar OK")
            return ValidationItem(str(path), kind, True, "visa_bulletin meta OK")

        # unknown
        size = path.stat().st_size
        if strict_unknown:
            return ValidationItem(
                str(path),
                kind,
                False,
                f"unknown kind refused in strict/PR mode ({size} bytes)",
            )
        return ValidationItem(
            str(path), kind, True, f"file present ({size} bytes), no specific parser (QA-only)"
        )
    except Exception as e:  # noqa: BLE001
        return ValidationItem(str(path), kind, False, f"{type(e).__name__}: {e}")


def validate_downloaded_files(
    paths: Optional[Sequence[Path]] = None,
    candidates: Optional[Sequence[RemoteCandidate]] = None,
    *,
    include_baseline: bool = False,
    strict_unknown: bool = False,
    require_under_data: bool = False,
) -> ValidationReport:
    """Validate specific paths/candidates, optionally plus baseline discovered files.

    Args:
        strict_unknown: fail unknown kinds (PR mode).
        require_under_data: fail paths outside data/ (PR mode).
    """
    report = ValidationReport()
    seen = set()

    def _add(p: Path):
        key = str(p.resolve()) if p.exists() else str(p)
        if key in seen:
            return
        seen.add(key)
        if require_under_data and p.exists() and not is_under_data_dir(p):
            report.items.append(
                ValidationItem(str(p), "security", False, "path outside data/ refused")
            )
            return
        report.items.append(validate_path(p, strict_unknown=strict_unknown))

    if candidates:
        for c in candidates:
            if c.target_path and c.content_type == "file":
                _add(Path(c.target_path))

    if paths:
        for p in paths:
            _add(Path(p))

    if include_baseline:
        try:
            from src.data_discovery import (
                get_dos_dir,
                get_latest_inventory_path,
                get_latest_pipeline_path,
            )

            dos_dir = Path(get_dos_dir())
            if dos_dir.exists():
                files = sorted(dos_dir.glob("*.xlsx"))
                if files:
                    _add(files[-1])  # newest by name-ish
            inv = Path(get_latest_inventory_path())
            if inv.exists():
                _add(inv)
            pipe = Path(get_latest_pipeline_path())
            if pipe.exists():
                _add(pipe)
        except Exception as e:  # noqa: BLE001
            report.items.append(
                ValidationItem("baseline", "baseline", False, f"baseline discovery failed: {e}")
            )

    return report


def summarize_validation(report: ValidationReport) -> str:
    lines = ["=== Validation Summary ===", f"overall_ok={report.ok}"]
    inventoried = [i for i in report.items if i.suppressed_cells is not None]
    if inventoried:
        lines.append(
            "suppressed_cells="
            + str(sum(i.suppressed_cells or 0 for i in inventoried))
        )
    for i in report.items:
        tag = "OK" if i.ok else "FAIL"
        extra = ""
        if i.suppressed_cells is not None:
            extra = f" [suppressed_cells={i.suppressed_cells}]"
        lines.append(f"  [{tag}] ({i.kind}) {Path(i.path).name}: {i.message}{extra}")
    return "\n".join(lines)
