"""Regression tests for the signed-off India EB-1 predictor corrections."""

from datetime import datetime
from unittest.mock import patch

import pytest

from src.constants import (
    DOS_FY2026_EB_ANNUAL_LIMIT,
    EB1_STATUTORY_SHARE,
    get_data_driven_multipliers,
)
from src.engine.demand import DemandModeler
from src.engine.supply import SupplyCalculator, _compute_non_india_eb1_demand
from src.parsers.inventory_parser import InventoryParser
from src.parsers.pipeline_parser import PipelineParser


def test_non_india_eb1_demand_uses_dhs_fy2023_2024_flow_average():
    """Item 1: non-India demand is DHS annual flow, not I-485 pending stock."""
    historical = _compute_non_india_eb1_demand()
    assert historical[2023] == 40_536  # 57,140 − 16,604 from DHS CSV + RVO
    assert historical[2024] == 40_038  # 46,990 − 6,952
    expected = int((historical[2023] + historical[2024]) / 2)
    assert expected == 40_287

    demand = SupplyCalculator._get_non_india_eb1_demand()
    assert demand == expected

    inv = InventoryParser.latest()
    stock = sum(v for k, v in inv.get_all_eb1_backlogs().items() if k != "India")
    assert stock != demand, "must not use the I-485 pending-stock proxy"

    breakdown = SupplyCalculator().get_supply_breakdown(apply_real_restrictions=True)
    assert breakdown.non_india_eb1_demand == expected


def test_india_china_share_from_i485_inventory_not_080_fallback():
    """Item 2: fall-across share is India/(India+China) from I-485 inventory."""
    inv = InventoryParser.latest()
    backs = inv.get_all_eb1_backlogs()
    expected = backs["India"] / (backs["India"] + backs["China"])
    share = SupplyCalculator.compute_india_share()
    assert share == pytest.approx(expected)
    assert share == pytest.approx(0.7415, abs=5e-4)
    assert share != pytest.approx(0.80)


def test_base_pool_uses_fy2026_dos_eb_limit_without_double_counted_savings():
    """Item 3: current-policy pool is 186,317; FB savings are not added again."""
    calc = SupplyCalculator()
    real = calc.get_supply_breakdown(apply_real_restrictions=True)
    assert real.total_eb_pool == DOS_FY2026_EB_ANNUAL_LIMIT == 186_317
    assert real.fb_spillover == 186_317 - 140_000
    assert real.fb_spillover != 46_582 + 16_839
    assert real.eb1_from_pool == int(186_317 * EB1_STATUTORY_SHARE) == 53_286
    # Savings may still be reported, but they are not added to the pool.
    assert real.fb_savings > 0
    assert real.total_eb_pool == real.eb_base_limit + real.fb_spillover


def test_base_india_eb1_supply_matches_fall_across_formula():
    """Item 3 target: 6,952 + share × (53,286 − 46,990) ≈ 11,620."""
    calc = SupplyCalculator()
    real = calc.get_supply_breakdown(apply_real_restrictions=True)
    share = calc.compute_india_share()
    fy2024_ww = calc.fy2024_worldwide_eb1()
    assert fy2024_ww == 46_990
    expected = int(6_952 + share * (real.total_eb1 - fy2024_ww))
    assert real.india_eb1_supply == expected
    assert real.india_eb1_supply == pytest.approx(11_620, abs=5)
    fy = calc.get_supply_by_fy(apply_real_restrictions=True)
    assert fy[2026] == real.india_eb1_supply


def test_named_supply_scenarios_are_selectable_and_not_default():
    """Item 4: conservative band and upside are named scenarios, not the default."""
    base = SupplyCalculator().get_supply_breakdown(apply_real_restrictions=True)
    assert SupplyCalculator.scenario_india_eb1_supply("base", base.india_eb1_supply) == base.india_eb1_supply
    assert SupplyCalculator.scenario_india_eb1_supply("conservative_low", base.india_eb1_supply) == 7_000
    assert SupplyCalculator.scenario_india_eb1_supply("conservative_high", base.india_eb1_supply) == 8_500
    assert SupplyCalculator.scenario_india_eb1_supply("upside", base.india_eb1_supply) == 13_800
    assert base.india_eb1_supply not in (7_000, 8_500, 13_800)


def test_pipeline_india_eb1_uses_dhs_fy2024_multiplier():
    """Item 7: India EB-1 pipeline uses DHS FY2024 2.411x, not 2.5."""
    parser = PipelineParser.latest()
    parser.load_data()
    primaries = parser._get_cell("India", "1st")
    multiplier = get_data_driven_multipliers()["EB1"]
    assert multiplier == pytest.approx(2.411)
    assert parser.get_india_eb1_backlog() == int(primaries * multiplier)
    assert parser.get_india_eb1_backlog() != int(primaries * 2.5)
    assert parser.get_india_eb1_backlog() == 47_159


def test_pipeline_as_of_date_parsed_from_q4_file():
    """Item 6: as-of date comes from the I-140 workbook, not today."""
    parser = PipelineParser("data/eb_i140_i360_i526_performancedata_fy2026_q4_v1.xlsx")
    as_of = parser.get_as_of_date()
    assert as_of == datetime(2026, 9, 30)


def test_clearance_date_is_the_month_backlog_hits_zero():
    """Item 8: clearance month is when the backlog reaches zero, not the next month."""
    dist = {m: 1 / 12 for m in range(1, 13)}
    modeler = DemandModeler(
        inventory_total=1_000, annual_supply=12_000, monthly_distribution=dist
    )
    start = datetime(2026, 12, 19)
    projection = modeler.project_clearance(start_date=start)
    assert projection["clearance_date"].year == 2026
    assert projection["clearance_date"].month == 12
    assert projection["months_to_clear"] == 1


def _predict(client, **params):
    query = {
        "priority_date": "2025-01-16",
        "apply_real_restrictions": "true",
    }
    query.update(params)
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    response = client.get(f"/api/predict?{qs}")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def client():
    pytest.importorskip("starlette")
    try:
        from fastapi.testclient import TestClient
        from api.main import app
    except Exception:
        pytest.skip("TestClient unavailable")
    return TestClient(app)


def test_predict_defaults_net_pipeline_overlap_on(client):
    """Item 5: net_pipeline_overlap defaults True."""
    data = _predict(client)
    assert data["pipeline_overlap_removed"] == 15_249
    assert data["pipeline_total"] == 47_159
    assert data["pipeline_total"] - data["pipeline_overlap_removed"] == 31_910


def test_predict_pipeline_window_anchored_to_file_as_of(client):
    """Item 6: window is DOF 2024-07-01 → as-of 2026-09-30 = 26 months."""
    data = _predict(client)
    assert data["pipeline_as_of"] == "2026-09-30"
    assert data["pipeline_anchor_dof"] == "2024-07-01"
    assert data["pipeline_window_months"] == 26
    assert data["pipeline_counted_ahead"] == pytest.approx(7_363, abs=2)
    assert data["backlog_ahead"] == pytest.approx(29_656, abs=2)


def test_predict_base_scenario_supply_and_scenarios(client):
    """Items 3-4: default predict uses base supply; named scenarios override it."""
    base = _predict(client)
    assert base["scenario"] == "base"
    assert base["annual_eb1_supply"] == pytest.approx(11_620, abs=5)

    low = _predict(client, scenario="conservative_low")
    high = _predict(client, scenario="conservative_high")
    upside = _predict(client, scenario="upside")
    assert low["annual_eb1_supply"] == 7_000
    assert high["annual_eb1_supply"] == 8_500
    assert upside["annual_eb1_supply"] == 13_800
    assert low["months_to_clear"] > base["months_to_clear"]
    assert upside["months_to_clear"] < base["months_to_clear"]


def test_predict_is_deterministic_when_today_is_frozen_two_ways(client):
    """Predict demand/supply must not change when today's date is frozen."""
    first = datetime(2026, 12, 19, 12, 0, 0)
    second = datetime(2027, 3, 15, 8, 30, 0)

    class FrozenDateTimeA(datetime):
        @classmethod
        def today(cls):
            return first

        @classmethod
        def now(cls, tz=None):
            return first

    class FrozenDateTimeB(datetime):
        @classmethod
        def today(cls):
            return second

        @classmethod
        def now(cls, tz=None):
            return second

    with patch("api.main.datetime", FrozenDateTimeA), patch(
        "src.engine.demand.datetime", FrozenDateTimeA
    ):
        a = _predict(client)

    with patch("api.main.datetime", FrozenDateTimeB), patch(
        "src.engine.demand.datetime", FrozenDateTimeB
    ):
        b = _predict(client)

    for key in (
        "backlog_ahead",
        "pipeline_total",
        "pipeline_counted_ahead",
        "pipeline_window_months",
        "pipeline_as_of",
        "pipeline_overlap_removed",
        "annual_eb1_supply",
        "inventory_ahead",
        "total_queue",
    ):
        assert a[key] == b[key], f"{key} changed when today was frozen differently"
