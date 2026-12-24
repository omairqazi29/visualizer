import pytest
from datetime import datetime
from src.engine.demand import DemandModeler
from src.engine.redistribution import RedistributionEngine
import pandas as pd

def test_demand_modeler_october_reset():
    # Annual supply 12,000 (1000/mo). Backlog 15,000.
    # Start in July (Month 7). 
    # July, Aug, Sept should issue 1000 each. Total 3000.
    # FY resets in October.
    dist = {m: 1/12 for m in range(1, 13)}
    modeler = DemandModeler(inventory_total=15000, annual_supply=12000, monthly_distribution=dist)
    
    start_date = datetime(2025, 7, 1)
    projection = modeler.project_clearance(start_date=start_date)
    
    # Oct 1 2025 is index 3 (July=0, Aug=1, Sept=2, Oct=3)
    # Check if Oct reset happened by looking at backlog change
    oct_backlog = projection["trajectory"][3]["backlog"] # End of Sept
    nov_backlog = projection["trajectory"][4]["backlog"] # End of Oct
    
    # Should have cleared 1000 in October
    assert oct_backlog - nov_backlog == 1000

def test_demand_modeler_exhaustion():
    # Annual supply 12,000. Backlog 20,000.
    # Force exhaustion by putting 100% in month 1 (Jan)
    dist = {m: 0 for m in range(1, 13)}
    dist[1] = 1.0
    
    modeler = DemandModeler(inventory_total=20000, annual_supply=12000, monthly_distribution=dist)
    start_date = datetime(2026, 1, 1)
    projection = modeler.project_clearance(start_date=start_date)
    
    # Trajectory[0] = Start (Jan 1, 20000)
    # Trajectory[1] = End of Jan (8000) - all 12000 used
    # Trajectory[2] = End of Feb (8000) - 0 used because FY exhausted
    # ...
    # Trajectory[9] = End of Sept (8000)
    # Trajectory[10] = End of Oct (8000) - Reset! But dist[10] is 0
    # Wait, my dist has 1.0 in Jan. So it will clear in next Jan.
    
    assert projection["trajectory"][1]["backlog"] == 8000
    assert projection["trajectory"][2]["backlog"] == 8000
    assert projection["trajectory"][9]["backlog"] == 8000

def test_redistribution_vertical_spillover():
    engine = RedistributionEngine(restricted_countries={"India"})
    
    # EB1 has 10,000 supply, 5,000 demand -> 5,000 leftover
    # EB2 has 10,000 supply + 5,000 leftover = 15,000 supply. Demand 20,000.
    demands = {
        'EB1': pd.DataFrame({'chargeability': ['UK'], 'count': [5000]}),
        'EB2': pd.DataFrame({'chargeability': ['India'], 'count': [20000]})
    }
    
    # Override limits for test simplicity
    engine.category_weights = {'EB1': 0.5, 'EB2': 0.5, 'EB3': 0}
    results = engine.process_all_categories(demands, total_limit=20000)
    
    assert results['EB1']['allocated'].sum() == 5000
    # EB2 should get its 10,000 + 5,000 from EB1 = 15,000
    assert results['EB2']['allocated'].sum() == 15000

def test_ina_7_percent_bypass():
    engine = RedistributionEngine(restricted_countries={})
    
    # Total supply 10,000. 7% cap is 700.
    # India has 5,000 demand. Others have 0.
    # India should get all 5,000 because visas would otherwise go unused.
    demand_df = pd.DataFrame({'chargeability': ['India'], 'count': [5000]})
    allocated_df, unused = engine.distribute_spillover(demand_df, supply=10000)
    
    assert allocated_df.loc[0, 'allocated'] == 5000
    assert unused == 5000


def test_supply_real_restrictions_increases_india_supply():
    """Real restrictions must increase India EB-1 supply with proper INA cascade."""
    from src.engine.supply import SupplyCalculator
    from src.constants import ACTUAL_RESTRICTED_COUNTRIES, INDIA_OVERSUBSCRIBED_SHARE
    calc = SupplyCalculator()
    std = calc.get_supply_breakdown(apply_freeze=False, apply_real_restrictions=False)
    real = calc.get_supply_breakdown(apply_freeze=False, apply_real_restrictions=True)
    # India supply must increase under restrictions
    assert real.india_eb1_supply > std.india_eb1_supply
    # Baseline is always the same constant (FY2024)
    assert real.india_eb1_baseline == std.india_eb1_baseline
    assert std.india_eb1_baseline == 6952
    # India does NOT get 100% of total EB-1
    assert real.india_eb1_supply < real.total_eb1
    assert real.non_india_eb1 > 0
    # Total EB-1 = eb1_from_pool + eb45_spillover
    assert real.total_eb1 == real.eb1_from_pool + real.eb45_spillover
    # Full INA cascade: pool = base + fb_spillover
    assert real.total_eb_pool == real.eb_base_limit + real.fb_spillover
    # Savings from ALL categories under restrictions
    assert real.fb_savings > 0
    assert real.eb1_savings >= 0   # small — EBs are AOS-heavy
    assert real.eb45_savings >= 0
    assert real.eb23_savings >= 0
    # Baseline: all savings zero, India = baseline constant
    assert std.fb_savings == 0
    assert std.eb45_savings == 0
    assert std.eb1_savings == 0
    assert std.eb23_savings == 0
    assert std.india_eb1_supply == std.india_eb1_baseline
    # Current-policy pool is the DOS FY2026 EB limit, which already includes
    # unused family numbers. Baseline still uses FY2025 unused-FB spillover.
    assert real.total_eb_pool == 186_317
    assert real.india_eb1_supply > std.india_eb1_baseline
    assert len(ACTUAL_RESTRICTED_COUNTRIES) > 0
    # Data-driven share is included and reasonable
    assert 0.5 < real.india_oversubscribed_share < 1.0
    assert 0.5 < std.india_oversubscribed_share < 1.0


def test_compute_india_share_data_driven():
    """SupplyCalculator.compute_india_share uses inventory data, not hardcoded."""
    from src.engine.supply import SupplyCalculator
    share = SupplyCalculator.compute_india_share()
    # Data-driven from the latest inventory snapshot; band is deliberately wide.
    # Aug 2026 inventory: India 19,261 vs China 6,539 EB-1 pending -> 0.747.
    assert 0.70 < share < 0.95


def test_demand_modeler_per_fy_supply():
    """DemandModeler uses different supply per fiscal year when fy_supply provided."""
    dist = {m: 1 / 12 for m in range(1, 13)}
    # FY2026 = low supply (6952), FY2027 = high supply (45000)
    fy_schedule = {2026: 6952, 2027: 45000}
    modeler = DemandModeler(
        inventory_total=50000, monthly_distribution=dist, fy_supply=fy_schedule
    )
    # default_supply should be the latest FY
    assert modeler.default_supply == 45000

    # Start in Oct 2025 (= FY2026).  FY2026 supply is only 6952.
    start = datetime(2025, 10, 1)
    proj = modeler.project_clearance(start_date=start)

    # After 12 months (end of FY2026), backlog should drop by ~6952 (not 45000)
    fy2026_end = proj["trajectory"][12]["backlog"]
    assert 42000 < fy2026_end < 44000  # ~50000 - 6952 ≈ 43048

    # After FY2027 kicks in (high supply), clearance should come fast
    assert proj["months_to_clear"] < 25  # much less than 50000/6952 ≈ 86 months


def test_supply_by_fy_returns_per_fy_dict():
    """SupplyCalculator.get_supply_by_fy returns per-FY supply from DOS data."""
    from src.engine.supply import SupplyCalculator
    calc = SupplyCalculator()
    fy_base = calc.get_supply_by_fy(apply_real_restrictions=False)
    fy_policy = calc.get_supply_by_fy(apply_real_restrictions=True)

    # Should have at least FY2024 (historical) and FY2025 (from DOS data)
    assert 2024 in fy_base
    assert 2025 in fy_base

    # Baseline: FY2024 and FY2025 should both be ~6952 (no restrictions)
    assert fy_base[2024] == 6952
    assert 5000 < fy_base[2025] < 10000

    # Current policy: FY2026 uses the DOS EB limit and the fall-across share.
    assert 2026 in fy_policy
    assert 11000 < fy_policy[2026] < 12500
    assert fy_policy[2025] > fy_base[2025]
    # FY2024 should still be baseline (historical, pre-restriction)
    assert fy_policy[2024] == 6952


def test_predict_accuracy_for_2023_pd_uses_mountain_backlog():
    """For PD 2023-04-01 (near current May 2026 FAD 01APR23), backlog_ahead must use mountain (cutoff filter) not full total.
    This + researched supply makes projections data-driven vs real Visa Bulletin observations.
    I-485 inventory counts include dependents (each person files own I-485) — no multiplier."""
    from src.parsers.inventory_parser import InventoryParser
    from src.parsers.pipeline_parser import PipelineParser
    from datetime import datetime
    inv = InventoryParser("data/eb_inventory_january_2026.xlsx")
    pd_dt = datetime(2023, 4, 1)
    inv_ahead = inv.get_india_eb1_queue(cutoff_month=pd_dt.month, cutoff_year=pd_dt.year)
    # mountain (<2023) is used; raw I-485 count (no multiplier, includes dependents)
    assert inv_ahead['mountain'] < inv_ahead['total']
    assert inv_ahead['mountain'] == 17785  # Jan 2026 data, no 2.2x multiplier


@pytest.mark.parametrize("pd_str, apply_real, expected_max_months", [
    ("2023-04-01", False, 40),  # std with researched supply, no inv multiplier
    ("2023-04-01", True, 24),   # current-policy supply is the FY2026 fall-across figure
    ("2022-01-01", True, 10),
])
def test_predict_various_pds_and_flags(pd_str, apply_real, expected_max_months):
    """Parametrized coverage for new real flag + mountain logic across PDs (Issue 8)."""
    from src.parsers.inventory_parser import InventoryParser
    from src.parsers.pipeline_parser import PipelineParser
    from src.engine.demand import DemandModeler
    from src.engine.supply import SupplyCalculator
    from datetime import datetime
    pd_dt = datetime.strptime(pd_str, "%Y-%m-%d")
    inv = InventoryParser("data/eb_inventory_january_2026.xlsx")
    inv_stats = inv.get_india_eb1_queue()
    pipe = PipelineParser("data/eb_i140_i360_i526_performance_data_fy2025_q4_v1.xlsx")
    pipe.load_data()
    pipe_total = pipe.get_india_eb1_backlog()
    total_q = inv_stats['total'] + pipe_total
    if pd_dt.year > 2023:
        frac = min(1.0, ((pd_dt.year - 2024) * 12 + pd_dt.month) / 24.0)
        ba = inv_stats['total'] + int(pipe_total * frac)
    else:
        ba = inv.get_india_eb1_queue(cutoff_month=pd_dt.month, cutoff_year=pd_dt.year)['mountain']
    calc = SupplyCalculator()
    bd = calc.get_supply_breakdown(apply_freeze=False, apply_real_restrictions=apply_real)
    dist = calc.dos_parser.get_monthly_distribution("India", ["E11", "E12", "E13"])
    model = DemandModeler(total_q, bd.india_eb1_supply, dist)
    proj = model.project_clearance(backlog=ba)
    assert proj["months_to_clear"] <= expected_max_months


def test_partial_fiscal_year_is_excluded_from_annual_math():
    """DOS publishes monthly, so the in-progress FY is partial.

    Regression: data/DOS holds Jan+Feb 2026 (2 months of FY2026). Scoping the
    annual statutory comparison to max(available_fys) would measure 2 months of
    FB usage against the 226,000 annual limit and manufacture ~206k of phantom
    spillover instead of the real ~47k.
    """
    from src.engine.supply import SupplyCalculator

    calc = SupplyCalculator()
    calc._ensure_dos_loaded()
    dos = calc.dos_parser
    counts = dos.get_fy_month_counts()
    if not counts:
        pytest.skip("No DOS data present")

    complete = dos.get_complete_fys()
    for fy in complete:
        assert counts[fy] >= 12, f"FY{fy} reported complete with {counts[fy]} months"
    partial = [fy for fy, n in counts.items() if n < 12]
    for fy in partial:
        assert fy not in complete

    # Per-FY supply derived from DOS usage must never be keyed on a partial FY.
    # FY2026+ current-policy supply uses the published DOS EB limit, so 2026
    # may appear even while monthly FY2026 DOS files are incomplete.
    fy_supply = calc.get_supply_by_fy(apply_real_restrictions=True)
    for fy in partial:
        if fy >= 2026:
            continue
        assert fy not in fy_supply

    # And the headline breakdown must stay on a complete FY: FB spillover cannot
    # exceed the statutory limit minus a plausible full year of FB usage.
    breakdown = calc.get_supply_breakdown(apply_real_restrictions=False)
    assert breakdown.fb_spillover < 150_000
