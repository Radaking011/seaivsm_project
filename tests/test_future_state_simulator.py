"""Unit Tests for Future-State Value Stream Mapping and Improvement Simulation Engine.

Verifies deterministic simulation math, Lean classification safeguards, 1D interval union
preservation, multi-scenario comparisons, and immutability of inputs.
"""

from __future__ import annotations

import unittest
import numpy as np
import pandas as pd

from src.future_state_simulator import (
    DemandTaktParameters,
    FutureStateSimulator,
    FutureStateVSM,
    ProcessImprovementAssumption,
    SimulationScenarioInput,
    TransitionImprovementAssumption,
    compare_scenarios,
)
from src.vsm_generator import BottleneckEvidenceLevel, CurrentStateVSMGenerator


class TestFutureStateSimulator(unittest.TestCase):
    """Rigorous verification of the Future-State VSM simulation engine."""

    def setUp(self) -> None:
        self.simulator = FutureStateSimulator()
        self.generator = CurrentStateVSMGenerator()

        # Standard sequential manufacturing order (100% classified)
        self.sample_df = pd.DataFrame({
            "case_id": ["ORD-101", "ORD-101", "ORD-101", "ORD-101"],
            "activity": ["Material Issue", "CNC Machining", "Deburring", "Inspection"],
            "start_time": [
                "2026-01-01 08:00:00",
                "2026-01-01 08:30:00",
                "2026-01-01 09:30:00",
                "2026-01-01 10:00:00",
            ],
            "end_time": [
                "2026-01-01 08:20:00",
                "2026-01-01 09:15:00",
                "2026-01-01 09:50:00",
                "2026-01-01 10:25:00",
            ],
            "duration_minutes": [20.0, 45.0, 20.0, 25.0],
            "value_classification": ["NNVA", "VA", "NNVA", "NNVA"],
        })
        # Baseline VSM:
        # Steps: Material Issue (20m), CNC Machining (45m), Deburring (20m), Inspection (25m)
        # Total Active = 20 + 45 + 20 + 25 = 110m
        # Transitions:
        # Issue -> CNC: 08:20 to 08:30 = 10m
        # CNC -> Deburring: 09:15 to 09:30 = 15m
        # Deburring -> Inspection: 09:50 to 10:00 = 10m
        # Total Waiting = 10 + 15 + 10 = 35m
        # Lead Time = 110 + 35 = 145m
        # VA = 45m. PCE = 45 / 145 * 100 = 31.03%
        self.baseline_vsm = self.generator.generate_current_state_vsm(self.sample_df)

    def test_01_zero_improvement_scenario_equals_baseline(self) -> None:
        """1. Zero-improvement scenario produces future state matching current state baseline."""
        assumptions = SimulationScenarioInput(
            scenario_name="Baseline Copy",
            process_improvements={},
            transition_improvements=[],
        )
        sim_vsm = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        tl = sim_vsm.timeline
        base_tl = self.baseline_vsm.timeline

        self.assertAlmostEqual(tl.simulated_lead_time_minutes, base_tl.total_lead_time_minutes, places=2)
        self.assertAlmostEqual(tl.simulated_active_processing_minutes, base_tl.total_active_processing_minutes, places=2)
        self.assertAlmostEqual(tl.simulated_waiting_time_minutes, base_tl.total_waiting_time_minutes, places=2)
        self.assertEqual(tl.lead_time_reduction_minutes, 0.0)
        self.assertEqual(tl.lead_time_reduction_pct, 0.0)
        self.assertAlmostEqual(tl.simulated_pce_pct, base_tl.pce_pct, places=2)

    def test_02_cycle_time_reduction(self) -> None:
        """2. Cycle-time reduction on individual process scales processing time and lead time."""
        # Reduce CNC Machining from 45m by 20% -> 36m (9m reduction)
        assumptions = SimulationScenarioInput(
            scenario_name="CNC Kaizen",
            process_improvements={
                "CNC Machining": ProcessImprovementAssumption(
                    activity="CNC Machining",
                    cycle_time_reduction_pct=20.0,
                )
            },
        )
        sim_vsm = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        cnc_node = next(n for n in sim_vsm.nodes if n.activity == "CNC Machining")
        self.assertAlmostEqual(cnc_node.baseline_processing_time, 45.0, places=2)
        self.assertAlmostEqual(cnc_node.simulated_processing_time, 36.0, places=2)
        self.assertAlmostEqual(cnc_node.simulated_va_minutes, 36.0, places=2)

        tl = sim_vsm.timeline
        # Active: 110 - 9 = 101m
        self.assertAlmostEqual(tl.simulated_active_processing_minutes, 101.0, places=2)
        # Lead time: 145 - 9 = 136m
        self.assertAlmostEqual(tl.simulated_lead_time_minutes, 136.0, places=2)
        self.assertAlmostEqual(tl.lead_time_reduction_minutes, 9.0, places=2)
        self.assertAlmostEqual(tl.lead_time_reduction_pct, (9.0 / 145.0) * 100.0, places=2)

    def test_03_setup_time_reduction(self) -> None:
        """3. Setup-time reduction separates setup assumptions and updates setup activities."""
        # Create dataset with distinct Setup activity
        df = pd.DataFrame({
            "case_id": ["S1", "S1"],
            "activity": ["CNC Setup", "CNC Machining"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:30"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:15"],
            "duration_minutes": [30.0, 45.0],
            "value_classification": ["NNVA", "VA"],
        })
        base = self.generator.generate_current_state_vsm(df)

        # 50% SMED reduction on Setup
        assumptions = SimulationScenarioInput(
            scenario_name="SMED Setup",
            process_improvements={
                "CNC Setup": ProcessImprovementAssumption(
                    activity="CNC Setup",
                    setup_time_reduction_pct=50.0,
                )
            },
        )
        sim = self.simulator.simulate_future_state(base, assumptions, df)

        setup_node = next(n for n in sim.nodes if n.activity == "CNC Setup")
        self.assertAlmostEqual(setup_node.baseline_setup_time, 30.0, places=2)
        self.assertAlmostEqual(setup_node.simulated_setup_time, 15.0, places=2)
        self.assertAlmostEqual(setup_node.simulated_processing_time, 15.0, places=2)
        self.assertEqual(setup_node.setup_time_reduction_pct, 50.0)

    def test_04_waiting_time_reduction(self) -> None:
        """4. Waiting-time reduction on inter-process transition reduces queue duration."""
        # Reduce Material Issue -> CNC Machining buffer from 10m by 40% -> 6m (4m reduction)
        assumptions = SimulationScenarioInput(
            scenario_name="Transit Buffer Optimization",
            transition_improvements=[
                TransitionImprovementAssumption(
                    from_activity="Material Issue",
                    to_activity="CNC Machining",
                    waiting_time_reduction_pct=40.0,
                )
            ],
        )
        sim_vsm = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        trans = next(t for t in sim_vsm.transitions if t.from_activity == "Material Issue")
        self.assertAlmostEqual(trans.baseline_waiting_time_minutes, 10.0, places=2)
        self.assertAlmostEqual(trans.simulated_waiting_time_minutes, 6.0, places=2)
        self.assertEqual(trans.waiting_reduction_pct, 40.0)

        # Total waiting was 35m -> now 31m
        tl = sim_vsm.timeline
        self.assertAlmostEqual(tl.simulated_waiting_time_minutes, 31.0, places=2)
        self.assertAlmostEqual(tl.waiting_time_reduction_minutes, 4.0, places=2)
        self.assertAlmostEqual(tl.simulated_lead_time_minutes, 141.0, places=2)

    def test_05_multiple_improvements_together(self) -> None:
        """5. Combined cycle-time and waiting-time improvements correctly compound."""
        # 10% on CNC Machining (45 -> 40.5m, delta 4.5m)
        # 50% on all transitions (35m -> 17.5m, delta 17.5m)
        assumptions = SimulationScenarioInput(
            scenario_name="Comprehensive Lean Future State",
            process_improvements={
                "CNC Machining": ProcessImprovementAssumption(
                    activity="CNC Machining",
                    cycle_time_reduction_pct=10.0,
                )
            },
            transition_improvements=[
                TransitionImprovementAssumption("Material Issue", "CNC Machining", 50.0),
                TransitionImprovementAssumption("CNC Machining", "Deburring", 50.0),
                TransitionImprovementAssumption("Deburring", "Inspection", 50.0),
            ],
        )
        sim_vsm = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        tl = sim_vsm.timeline
        # Active: 110 - 4.5 = 105.5m
        self.assertAlmostEqual(tl.simulated_active_processing_minutes, 105.5, places=2)
        # Waiting: 35 / 2 = 17.5m
        self.assertAlmostEqual(tl.simulated_waiting_time_minutes, 17.5, places=2)
        # Lead time: 105.5 + 17.5 = 123.0m
        self.assertAlmostEqual(tl.simulated_lead_time_minutes, 123.0, places=2)
        self.assertAlmostEqual(tl.lead_time_reduction_minutes, 22.0, places=2)

    def test_06_invalid_reduction_percentages(self) -> None:
        """6. Invalid reduction percentages (< 0 or > 100) raise ValueError."""
        with self.assertRaises(ValueError):
            ProcessImprovementAssumption(activity="CNC", cycle_time_reduction_pct=-5.0)

        with self.assertRaises(ValueError):
            ProcessImprovementAssumption(activity="CNC", cycle_time_reduction_pct=105.0)

        with self.assertRaises(ValueError):
            TransitionImprovementAssumption(from_activity="A", to_activity="B", waiting_time_reduction_pct=-1.0)

        with self.assertRaises(ValueError):
            TransitionImprovementAssumption(from_activity="A", to_activity="B", waiting_time_reduction_pct=120.0)

    def test_07_negative_durations_prevented(self) -> None:
        """7. 100% reduction results in 0.0m duration, preventing negative numbers."""
        assumptions = SimulationScenarioInput(
            scenario_name="100% Elimination",
            process_improvements={
                "Deburring": ProcessImprovementAssumption("Deburring", cycle_time_reduction_pct=100.0)
            },
            transition_improvements=[
                TransitionImprovementAssumption("Material Issue", "CNC Machining", 100.0)
            ],
        )
        sim = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        deb_node = next(n for n in sim.nodes if n.activity == "Deburring")
        self.assertEqual(deb_node.simulated_processing_time, 0.0)

        trans = next(t for t in sim.transitions if t.from_activity == "Material Issue")
        self.assertEqual(trans.simulated_waiting_time_minutes, 0.0)
        self.assertGreaterEqual(sim.timeline.simulated_lead_time_minutes, 0.0)

    def test_08_original_input_dataframe_remains_unchanged(self) -> None:
        """8. The original input DataFrame is never modified during simulation."""
        original_df_copy = self.sample_df.copy(deep=True)

        assumptions = SimulationScenarioInput(
            scenario_name="Immutability Test",
            process_improvements={
                "CNC Machining": ProcessImprovementAssumption("CNC Machining", cycle_time_reduction_pct=50.0)
            },
        )
        _ = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        pd.testing.assert_frame_equal(self.sample_df, original_df_copy)

    def test_09_original_current_state_vsm_remains_unchanged(self) -> None:
        """9. The original CurrentStateVSM instance is never modified by the simulator."""
        orig_lead = self.baseline_vsm.timeline.total_lead_time_minutes
        orig_cnc_dur = next(n for n in self.baseline_vsm.nodes if n.activity == "CNC Machining").mean_processing_time

        assumptions = SimulationScenarioInput(
            scenario_name="VSM Immutability",
            process_improvements={
                "CNC Machining": ProcessImprovementAssumption("CNC Machining", cycle_time_reduction_pct=30.0)
            },
        )
        _ = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        self.assertEqual(self.baseline_vsm.timeline.total_lead_time_minutes, orig_lead)
        current_cnc_dur = next(n for n in self.baseline_vsm.nodes if n.activity == "CNC Machining").mean_processing_time
        self.assertEqual(current_cnc_dur, orig_cnc_dur)

    def test_10_unknown_classification_preserved(self) -> None:
        """10. UNKNOWN classifications are preserved and cannot be converted without audit rationale."""
        df_unk = pd.DataFrame({
            "case_id": ["U1"],
            "activity": ["Unverified Step"],
            "start_time": ["2026-01-01 08:00"],
            "end_time": ["2026-01-01 08:30"],
            "duration_minutes": [30.0],
            "value_classification": ["UNKNOWN"],
        })
        base_unk = self.generator.generate_current_state_vsm(df_unk)

        assumptions = SimulationScenarioInput(
            scenario_name="Preserve Unknown",
            process_improvements={
                "Unverified Step": ProcessImprovementAssumption("Unverified Step", cycle_time_reduction_pct=10.0)
            },
        )
        sim = self.simulator.simulate_future_state(base_unk, assumptions, df_unk)

        node = sim.nodes[0]
        self.assertEqual(node.dominant_classification, "UNKNOWN")
        self.assertEqual(node.simulated_va_minutes, 0.0)
        self.assertAlmostEqual(node.simulated_unknown_minutes, 27.0, places=2)

    def test_11_pce_eligibility_safeguards_preserved(self) -> None:
        """11. PCE remains guarded if baseline has UNKNOWN classifications or incomplete data."""
        df_unk = pd.DataFrame({
            "case_id": ["U1", "U1"],
            "activity": ["Sawing", "Deburring"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:30"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:00"],
            "duration_minutes": [30.0, 30.0],
            "value_classification": ["VA", "UNKNOWN"],
        })
        base_unk = self.generator.generate_current_state_vsm(df_unk)
        self.assertFalse(base_unk.timeline.pce_eligible)

        assumptions = SimulationScenarioInput(scenario_name="Test PCE Guard")
        sim = self.simulator.simulate_future_state(base_unk, assumptions, df_unk)

        self.assertFalse(sim.timeline.pce_eligible)
        self.assertIsNone(sim.timeline.simulated_pce_pct)
        self.assertIn("guarded and unverified", sim.timeline.pce_eligibility_reason.lower())

    def test_12_overlapping_activities_handled_correctly(self) -> None:
        """12. Parallel/overlapping operations preserve 1D interval-union active time scaling."""
        # Two overlapping processes:
        # A: 08:00 - 09:00 (60m)
        # B: 08:30 - 09:30 (60m)
        # Active processing span: 08:00 - 09:30 = 90m (NOT 120m!)
        df_overlap = pd.DataFrame({
            "case_id": ["P1", "P1"],
            "activity": ["Turning", "Milling"],
            "start_time": ["2026-01-01 08:00:00", "2026-01-01 08:30:00"],
            "end_time": ["2026-01-01 09:00:00", "2026-01-01 09:30:00"],
            "duration_minutes": [60.0, 60.0],
            "value_classification": ["VA", "VA"],
        })
        base_overlap = self.generator.generate_current_state_vsm(df_overlap)
        self.assertAlmostEqual(base_overlap.timeline.total_active_processing_minutes, 90.0, places=2)

        # Apply 50% reduction to Turning (60m -> 30m, new end 08:30)
        # Now Turning is 08:00 - 08:30, Milling is 08:30 - 09:30.
        # Intervals are now contiguous: 08:00 - 09:30 = 90m
        assumptions = SimulationScenarioInput(
            scenario_name="Overlap Reduction",
            process_improvements={
                "Turning": ProcessImprovementAssumption("Turning", cycle_time_reduction_pct=50.0)
            },
        )
        sim = self.simulator.simulate_future_state(base_overlap, assumptions, df_overlap)

        # Active time must be strictly derived from interval union (90m) and not blind duration sum
        self.assertAlmostEqual(sim.timeline.simulated_active_processing_minutes, 90.0, places=2)

    def test_13_missing_timing_information_handled_safely(self) -> None:
        """13. Handled gracefully when dataset lacks optional timestamps or buffer info."""
        df_notime = pd.DataFrame({
            "case_id": ["N1", "N1"],
            "activity": ["Step A", "Step B"],
            "duration_minutes": [20.0, 30.0],
            "value_classification": ["VA", "NNVA"],
        })
        base = self.generator.generate_current_state_vsm(df_notime)

        assumptions = SimulationScenarioInput(
            scenario_name="No Timestamps",
            process_improvements={
                "Step A": ProcessImprovementAssumption("Step A", cycle_time_reduction_pct=25.0)
            },
        )
        sim = self.simulator.simulate_future_state(base, assumptions, df_notime)

        self.assertAlmostEqual(sim.timeline.simulated_active_processing_minutes, 45.0, places=2)
        self.assertGreaterEqual(sim.timeline.simulated_lead_time_minutes, 45.0)

    def test_14_takt_time_calculation(self) -> None:
        """14. Takt time is computed correctly and compared against simulated process cycle times."""
        # 450 minutes available, 10 units demand -> Takt = 45.0m
        takt_params = DemandTaktParameters(
            available_operating_minutes=450.0,
            customer_demand_units=10.0,
        )
        self.assertAlmostEqual(takt_params.takt_time_minutes, 45.0, places=2)

        # CNC Machining is baseline 45m. Reduce by 0% -> 45m (at takt).
        # Inspection is 25m -> below takt.
        assumptions = SimulationScenarioInput(
            scenario_name="Takt Evaluation",
            takt_parameters=takt_params,
        )
        sim = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        cnc_node = next(n for n in sim.nodes if n.activity == "CNC Machining")
        self.assertIsNotNone(cnc_node.takt_time_comparison)
        self.assertEqual(cnc_node.takt_time_comparison["takt_time_minutes"], 45.0)
        self.assertEqual(cnc_node.takt_time_comparison["difference_minutes"], 0.0)

    def test_15_scenario_comparison(self) -> None:
        """15. Multi-scenario comparison matrix correctly contrasts Baseline, Scenario A, and B."""
        # Baseline
        base_input = SimulationScenarioInput("Baseline")
        sim_base = self.simulator.simulate_future_state(self.baseline_vsm, base_input, self.sample_df)

        # Scenario A: 20% on CNC Machining
        scen_a_input = SimulationScenarioInput(
            scenario_name="Scenario A: Pacer Kaizen",
            process_improvements={
                "CNC Machining": ProcessImprovementAssumption("CNC Machining", 20.0)
            },
        )
        sim_a = self.simulator.simulate_future_state(self.baseline_vsm, scen_a_input, self.sample_df)

        # Scenario B: 50% on all queues
        scen_b_input = SimulationScenarioInput(
            scenario_name="Scenario B: Kanban Transit",
            transition_improvements=[
                TransitionImprovementAssumption("Material Issue", "CNC Machining", 50.0),
                TransitionImprovementAssumption("CNC Machining", "Deburring", 50.0),
                TransitionImprovementAssumption("Deburring", "Inspection", 50.0),
            ],
        )
        sim_b = self.simulator.simulate_future_state(self.baseline_vsm, scen_b_input, self.sample_df)

        comparison = compare_scenarios([sim_base, sim_a, sim_b])

        self.assertEqual(len(comparison.scenarios), 3)
        self.assertEqual(len(comparison.comparison_table), 3)
        self.assertIn("Scenario A: Pacer Kaizen", comparison.metric_deltas)
        self.assertIn("Scenario B: Kanban Transit", comparison.metric_deltas)

        # Scenario A delta on lead time should be -9.0m
        self.assertAlmostEqual(comparison.metric_deltas["Scenario A: Pacer Kaizen"]["lead_time_delta_minutes"], -9.0, places=2)
        # Scenario B delta on waiting time should be -17.5m
        self.assertAlmostEqual(comparison.metric_deltas["Scenario B: Kanban Transit"]["waiting_time_delta_minutes"], -17.5, places=2)

    def test_16_no_false_confirmed_capacity_claims(self) -> None:
        """16. Bottlenecks in future state are labeled observed/pacing, never false confirmed capacity."""
        assumptions = SimulationScenarioInput(scenario_name="Pacer Test")
        sim = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        for b in sim.remaining_bottlenecks:
            # Must not claim confirmed machine failure
            self.assertNotEqual(b.evidence_level, BottleneckEvidenceLevel.CONFIRMED_CAPACITY_CONSTRAINT)
            self.assertIn("Simulated", b.interpretation_limitation)

    def test_17_export_correctness(self) -> None:
        """17. FutureStateVSM converts correctly to dictionary and DataFrame representation."""
        assumptions = SimulationScenarioInput(
            scenario_name="Exportable Scenario",
            process_improvements={
                "Deburring": ProcessImprovementAssumption("Deburring", 25.0)
            },
        )
        sim = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        res_dict = sim.to_dict()
        self.assertIsInstance(res_dict, dict)
        self.assertEqual(res_dict["scenario_name"], "Exportable Scenario")
        self.assertIn("nodes", res_dict)
        self.assertIn("timeline", res_dict)

        nodes_df = pd.DataFrame(res_dict["nodes"])
        self.assertEqual(len(nodes_df), len(sim.nodes))
        self.assertIn("simulated_processing_time", nodes_df.columns)

    def test_18_repeated_simulations_produce_deterministic_results(self) -> None:
        """18. Repeated runs with identical inputs produce identical numerical outputs."""
        assumptions = SimulationScenarioInput(
            scenario_name="Deterministic Test",
            process_improvements={
                "CNC Machining": ProcessImprovementAssumption("CNC Machining", 15.5),
                "Material Issue": ProcessImprovementAssumption("Material Issue", 10.0),
            },
            transition_improvements=[
                TransitionImprovementAssumption("Material Issue", "CNC Machining", 30.0)
            ],
            takt_parameters=DemandTaktParameters(480.0, 12.0),
        )

        sim_1 = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)
        sim_2 = self.simulator.simulate_future_state(self.baseline_vsm, assumptions, self.sample_df)

        self.assertEqual(sim_1.timeline.simulated_lead_time_minutes, sim_2.timeline.simulated_lead_time_minutes)
        self.assertEqual(sim_1.timeline.simulated_active_processing_minutes, sim_2.timeline.simulated_active_processing_minutes)
        self.assertEqual(sim_1.timeline.simulated_waiting_time_minutes, sim_2.timeline.simulated_waiting_time_minutes)
        self.assertEqual(sim_1.timeline.simulated_pce_pct, sim_2.timeline.simulated_pce_pct)
        self.assertEqual(len(sim_1.remaining_bottlenecks), len(sim_2.remaining_bottlenecks))


if __name__ == "__main__":
    unittest.main()
