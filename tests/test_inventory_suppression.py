"""USCIS EB I-485 inventory disclosure cells ("D") and PD-year column alignment.

The table key on every workbook says "D Disclosure standards not met" and
"- Represents zero". InventoryParser must flag D cells and impute totals from
the last published value, and the Priority Date Year headers must stay on the
source columns (column M is 2024, not 2025).
"""

import os

import openpyxl
import pytest

from src.parsers.inventory_parser import InventoryParser, _parse_val, is_suppressed_marker

OCTOBER = "data/eb_inventory_october_2026_v1.xlsx"
JUNE = "data/eb_inventory_june_2026_v1.0.xlsx"
NOVEMBER = "data/eb_inventory_november_2026_v1.xlsx"
INDIA_EB1_SHEET = "India (EB1 EW3 EB4 CRW EB5)"
YEAR_2023 = "Priority Date Year - 2023"
YEAR_2024 = "Priority Date Year - 2024"
YEAR_2025 = "Priority Date Year - 2025"


def _require(*paths: str) -> None:
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        pytest.skip(f"inventory fixture not present: {missing}")


def _india_eb1(cells: list[dict]) -> list[dict]:
    return [
        c for c in cells
        if c["sheet"] == INDIA_EB1_SHEET and "1st" in c["category"]
    ]


def test_suppression_markers_are_not_zero():
    assert is_suppressed_marker("D")
    assert is_suppressed_marker(" d ")
    assert is_suppressed_marker("n/a")
    assert is_suppressed_marker("N.A.")
    assert is_suppressed_marker("*")
    assert not is_suppressed_marker("-")
    assert not is_suppressed_marker(0)
    assert not is_suppressed_marker("December")
    assert not is_suppressed_marker("D Disclosure standards not met.")
    assert _parse_val("D") is None
    assert _parse_val("-") == 0


def test_october_india_eb1_d_cells_are_flagged_in_2024():
    """Oct 2026 hides five India EB-1 cells, all in the 2024 column.

    September publishes 0 for each of them, so the carry-forward is 0 and the
    queue total drops the old sentinel of +1 per D cell (19,145 -> 19,140).
    The cells stay on the suppressed-cell report either way.
    """
    _require(OCTOBER)
    parser = InventoryParser(OCTOBER)
    cells = _india_eb1(parser.suppressed_cells())
    assert len(cells) == 5
    months = {c["pd_month"] for c in cells}
    assert months == {"January", "February", "March", "April", "May"}
    for cell in cells:
        assert cell["visa_status"] == "Awaiting Availability"
        assert cell["pd_year"] == YEAR_2024
        assert cell["country"] == "India"
        assert cell["marker"] == "D"
        assert cell["missing"] is False
        assert cell["imputed_value"] == 0
        assert "september_2026" in cell["imputed_from"]
    # Flagged and imputed, not the old "count D as 1" total of 19,145.
    assert parser.get_india_eb1_queue()["total"] == 19_140


def test_june_india_eb1_d_cells_carry_forward_may_values():
    """June 2026 has the most India EB-1 D cells (7), all in PD year 2023.

    May 2026 publishes January/February/March Available as 355/606/1020.
    Those must enter the queue. April/August/September/October were published
    as 0, which is a real zero, and are still flagged.
    """
    _require(JUNE)
    parser = InventoryParser(JUNE)
    cells = _india_eb1(parser.suppressed_cells())
    assert len(cells) == 7
    by_month = {c["pd_month"]: c for c in cells}
    assert set(by_month) == {
        "January", "February", "March", "April", "August", "September", "October",
    }
    expected = {
        "January": 355,
        "February": 606,
        "March": 1020,
        "April": 0,
        "August": 0,
        "September": 0,
        "October": 0,
    }
    for month, value in expected.items():
        cell = by_month[month]
        assert cell["visa_status"] == "Available"
        assert cell["pd_year"] == YEAR_2023
        assert cell["pd_year"] != YEAR_2024
        assert cell["marker"] == "D"
        assert cell["missing"] is False
        assert cell["imputed_value"] == value
        assert cell["imputed_from"].startswith("eb_inventory_may_2026")
        if value:
            assert cell["imputed_value"] != 0
    # Carry-forward adds 355+606+1020 over a sum that treats D as 0, not +1 and not +0.
    assert parser.get_india_eb1_queue()["total"] == _d_as_zero_india_eb1(JUNE) + 355 + 606 + 1020


def test_priority_date_year_labels_match_source_headers():
    """Column M is Priority Date Year - 2024. The Nov 2,853 is that column.

    An off-by-one that treated "Prior Years" as 2017 would call column M 2025.
    The source header row (Excel row 4) and the newly published Jan-Jun 2024
    Awaiting Availability cells (498+661+520+323+485+366 = 2,853) say otherwise.
    Column N (2025) is 0 for every India EB-1 month in both Oct and Nov.
    """
    _require(OCTOBER, NOVEMBER)
    for path in (OCTOBER, NOVEMBER):
        headers = _source_headers(path, INDIA_EB1_SHEET)
        loaded = list(InventoryParser(path).load_india_eb1().columns)
        assert loaded == headers
        assert headers[12] == YEAR_2024  # column M
        assert headers[13] == YEAR_2025  # column N

    nov = InventoryParser(NOVEMBER).load_india_eb1()
    pref = "Preference Category"
    status = "Visa Status"
    month = "Priority Date Month"
    eb1_wait = nov[
        nov[pref].astype(str).str.contains("1st", na=False)
        & nov[status].astype(str).str.strip().eq("Awaiting Availability")
    ]
    jan_jun = {"January", "February", "March", "April", "May", "June"}
    block = eb1_wait[eb1_wait[month].astype(str).str.strip().isin(jan_jun)]
    assert int(block[YEAR_2024].sum()) == 498 + 661 + 520 + 323 + 485 + 366 == 2_853
    assert int(block[YEAR_2025].sum()) == 0
    assert list(block[YEAR_2024]) == [498, 661, 520, 323, 485, 366]

    oct_cells = _india_eb1(InventoryParser(OCTOBER).suppressed_cells())
    assert {c["pd_year"] for c in oct_cells} == {YEAR_2024}
    assert YEAR_2025 not in {c["pd_year"] for c in oct_cells}


def test_validate_reports_suppressed_count_and_fails_when_unflagged(monkeypatch):
    _require(OCTOBER, JUNE)
    from src.ingestion.validator import (
        summarize_validation,
        validate_downloaded_files,
        validate_path,
    )

    for path in (OCTOBER, JUNE):
        item = validate_path(path)
        assert item.ok, item.message
        assert item.suppressed_cells > 1000
        assert "suppressed_cells=" in item.message
        assert "unflagged" not in item.message

    report = validate_downloaded_files(paths=[OCTOBER, JUNE])
    text = summarize_validation(report)
    assert "overall_ok=True" in text
    assert "suppressed_cells=" in text
    # The two files are both in the summary, so the rolled-up count is their sum.
    october = validate_path(OCTOBER)
    june = validate_path(JUNE)
    assert f"suppressed_cells={october.suppressed_cells + june.suppressed_cells}" in text

    monkeypatch.setattr(InventoryParser, "suppressed_cells", lambda self: [])
    failed = validate_path(OCTOBER)
    assert failed.ok is False
    assert "unflagged/silently zeroed" in failed.message
    failed_summary = summarize_validation(
        validate_downloaded_files(paths=[OCTOBER])
    )
    assert "overall_ok=False" in failed_summary
    assert "unflagged/silently zeroed" in failed_summary


def _source_headers(path: str, sheet: str) -> list[str]:
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    ws = wb[sheet]
    headers = []
    for row in ws.iter_rows(min_row=4, max_row=4, values_only=True):
        headers = [c for c in row if c is not None]
    wb.close()
    return headers


def _d_as_zero_india_eb1(path: str) -> int:
    """India EB-1 total if every D cell contributed 0. The bug this guards."""
    import pandas as pd

    df = pd.read_excel(path, sheet_name=INDIA_EB1_SHEET, header=3)
    mask = df["Preference Category"].astype(str).str.contains("1st", na=False)
    total = 0
    for col in df.columns:
        if "Priority Date Year" not in str(col) and "Prior Years" not in str(col):
            continue
        for value in df.loc[mask, col]:
            if is_suppressed_marker(value):
                continue
            parsed = _parse_val(value)
            total += 0 if parsed is None else parsed
    return total
