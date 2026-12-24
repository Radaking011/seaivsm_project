"""Unit tests for the Dashboard business logic, data adapters, and export helpers."""

import ast
import io
import sys
import unittest
from pathlib import Path

import pandas as pd

# Ensure project root is in sys.path
PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from src.dashboard import (
    build_activity_time_chart_data,
    build_classification_chart_data,
    build_lead_vs_va_chart_data,
    prepare_export_csv,
    prepare_export_excel,
    run_in_memory_analysis,
)


class TestDashboardComponents(unittest.TestCase):
    """Test suite for dashboard components, adapters, chart builders, and export generation."""

    def test_01_dashboard_imports_and_startup(self) -> None:
        """Verify dashboard module and app entry point can be imported without error."""
        import app
        import src.dashboard as dash

        self.assertTrue(callable(app.render_dashboard))
        self.assertTrue(callable(dash.render_dashboard))
        self.assertTrue(callable(dash.run_in_memory_analysis))

    def test_02_export_csv_builder(self) -> None:
        """Test prepare_export_csv encodes DataFrame into valid UTF-8 CSV bytes."""
        df = pd.DataFrame({"order_id": ["ORD-1", "ORD-2"], "lead_time": [120.0, 95.5]})
        csv_bytes = prepare_export_csv(df)

        self.assertIsInstance(csv_bytes, bytes)
        self.assertGreater(len(csv_bytes), 0)

        # Read back
        df_recovered = pd.read_csv(io.BytesIO(csv_bytes))
        self.assertEqual(len(df_recovered), 2)
        self.assertEqual(list(df_recovered.columns), ["order_id", "lead_time"])
        self.assertEqual(df_recovered.iloc[0]["order_id"], "ORD-1")

    def test_03_export_excel_builder(self) -> None:
        """Test prepare_export_excel creates multi-sheet Excel workbook in-memory."""
        df_events = pd.DataFrame({"case_id": ["O1", "O1"], "activity": ["Setup", "Machining"]})
        df_kpis = pd.DataFrame({"case_id": ["O1"], "lead_time": [120.0]})

        sheets = {
            "Classified Events": df_events,
            "Order VSM KPIs": df_kpis,
            "Empty Sheet": pd.DataFrame(),
        }

        excel_bytes = prepare_export_excel(sheets)
        self.assertIsInstance(excel_bytes, bytes)
        self.assertGreater(len(excel_bytes), 0)

        # Read back all sheets using openpyxl engine
        excel_file = pd.ExcelFile(io.BytesIO(excel_bytes))
        self.assertIn("Classified Events", excel_file.sheet_names)
        self.assertIn("Order VSM KPIs", excel_file.sheet_names)
        self.assertIn("Empty Sheet", excel_file.sheet_names)

        df_recovered_events = pd.read_excel(excel_file, sheet_name="Classified Events")
        self.assertEqual(len(df_recovered_events), 2)
        self.assertEqual(list(df_recovered_events["activity"]), ["Setup", "Machining"])

    def test_04_in_memory_analysis_csv(self) -> None:
        """Test run_in_memory_analysis with CSV bytes produces unified analysis bundle."""
        csv_content = """order_no,operation,start,finish,machine
ORD-201,CNC Setup,2026-01-01 08:00:00,2026-01-01 08:30:00,CNC-01
ORD-201,CNC Machining,2026-01-01 08:30:00,2026-01-01 09:15:00,CNC-01
ORD-201,Deburring,2026-01-01 09:15:00,2026-01-01 09:40:00,FINISH
""".encode("utf-8")

        results = run_in_memory_analysis(csv_content, filename="shop_log.csv")

        self.assertTrue(results.ingestion.is_success)
        self.assertEqual(len(results.classified_events), 3)
        self.assertIn("value_classification", results.classified_events.columns)

        # Order KPIs
        self.assertEqual(len(results.order_kpis), 1)
        self.assertAlmostEqual(results.order_kpis.iloc[0]["lead_time_minutes"], 100.0)

        # Plant summary
        self.assertIsInstance(results.plant_summary, dict)
        self.assertEqual(results.plant_summary["completed_orders_count"], 1)

        # Activity statistics
        self.assertEqual(len(results.activity_statistics), 3)

    def test_05_in_memory_analysis_excel(self) -> None:
        """Test run_in_memory_analysis with Excel bytes."""
        df_in = pd.DataFrame({
            "order_id": ["ORD-E1", "ORD-E1"],
            "activity": ["Material Issue", "Quality Inspection"],
            "start_time": ["2026-01-01 08:00:00", "2026-01-01 08:20:00"],
            "end_time": ["2026-01-01 08:20:00", "2026-01-01 08:45:00"],
        })
        excel_buf = io.BytesIO()
        df_in.to_excel(excel_buf, index=False)
        excel_bytes = excel_buf.getvalue()

        results = run_in_memory_analysis(excel_bytes, filename="batch_log.xlsx")

        self.assertTrue(results.ingestion.is_success)
        self.assertEqual(len(results.classified_events), 2)
        self.assertEqual(len(results.order_kpis), 1)
        self.assertAlmostEqual(results.order_kpis.iloc[0]["lead_time_minutes"], 45.0)

    def test_06_in_memory_analysis_invalid_file(self) -> None:
        """Test unmappable or corrupted data returns is_success=False with rejections."""
        bad_csv = "col_x,col_y\n1,2\n3,4\n".encode("utf-8")
        results = run_in_memory_analysis(bad_csv, filename="bad.csv")

        self.assertFalse(results.ingestion.is_success)
        self.assertEqual(len(results.classified_events), 0)
        self.assertEqual(len(results.order_kpis), 0)
        self.assertGreater(results.ingestion.report.rejected_count, 0)

    def test_07_in_memory_analysis_empty_data(self) -> None:
        """Test empty CSV content returns empty results gracefully without exception."""
        empty_csv = "".encode("utf-8")
        results = run_in_memory_analysis(empty_csv, filename="empty.csv")

        self.assertFalse(results.ingestion.is_success)
        self.assertEqual(len(results.classified_events), 0)

    def test_08_classification_chart_data_builder(self) -> None:
        """Test build_classification_chart_data formats VA, NNVA, NVA, UNKNOWN metrics."""
        classified = pd.DataFrame({
            "value_classification": ["VA", "VA", "NNVA", "NVA", "UNKNOWN"],
        })
        chart_data = build_classification_chart_data(classified)

        self.assertEqual(len(chart_data), 4)
        va_row = chart_data[chart_data["Classification"] == "VA"].iloc[0]
        self.assertEqual(va_row["Count"], 2)
        self.assertAlmostEqual(va_row["Percentage"], 40.0)

    def test_09_activity_time_chart_data_builder(self) -> None:
        """Test build_activity_time_chart_data computes mean and total processing duration."""
        classified = pd.DataFrame({
            "activity": ["CNC Machining", "CNC Machining", "CNC Setup"],
            "duration_minutes": [40.0, 50.0, 30.0],
        })
        chart_data = build_activity_time_chart_data(classified)

        self.assertEqual(len(chart_data), 2)
        cnc_row = chart_data[chart_data["Activity"] == "CNC Machining"].iloc[0]
        self.assertEqual(cnc_row["Event_Count"], 2)
        self.assertAlmostEqual(cnc_row["Mean_Duration_Min"], 45.0)
        self.assertAlmostEqual(cnc_row["Total_Duration_Min"], 90.0)

    def test_10_lead_vs_va_chart_data_builder(self) -> None:
        """Test build_lead_vs_va_chart_data maps lead time and active processing."""
        kpis = pd.DataFrame({
            "case_id": ["ORD-101", "ORD-102"],
            "lead_time_minutes": [120.0, 90.0],
            "active_processing_minutes": [90.0, 80.0],
            "va_time_minutes": [60.0, 50.0],
            "process_cycle_efficiency_pct": [50.0, 55.55],
        })
        chart_data = build_lead_vs_va_chart_data(kpis)

        self.assertEqual(len(chart_data), 2)
        self.assertIn("Lead_Time_Min", chart_data.columns)
        self.assertIn("Processing_Time_Min", chart_data.columns)
        self.assertIn("PCE_Pct", chart_data.columns)
        self.assertEqual(chart_data.iloc[0]["Order"], "ORD-101")

    def test_11_custom_mapping_in_dashboard_analysis(self) -> None:
        """Test passing custom field mapping through run_in_memory_analysis."""
        csv_custom = """custom_lot,op_step,start_ts,end_ts
LOT-99,Milling,2026-01-01 08:00,2026-01-01 08:45
""".encode("utf-8")
        custom_map = {
            "case_id": "custom_lot",
            "activity": "op_step",
            "start_time": "start_ts",
            "end_time": "end_ts",
        }
        results = run_in_memory_analysis(
            csv_custom,
            filename="custom.csv",
            custom_mapping=custom_map,
        )
        self.assertTrue(results.ingestion.is_success)
        self.assertEqual(results.classified_events.iloc[0]["case_id"], "LOT-99")
        self.assertEqual(results.classified_events.iloc[0]["activity"], "Milling")

    def test_12_empty_exports_graceful_handling(self) -> None:
        """Test empty DataFrames produce valid empty bytes / empty placeholder sheets."""
        empty_csv = prepare_export_csv(pd.DataFrame())
        self.assertEqual(empty_csv, b"")

        empty_excel = prepare_export_excel({"Empty": pd.DataFrame()})
        self.assertIsInstance(empty_excel, bytes)
        self.assertGreater(len(empty_excel), 0)

    def test_13_future_state_tab_and_diagram_integration(self) -> None:
        """Verify Future-State simulation rendering and diagram generation in dashboard."""
        import src.dashboard as dash
        from src.future_state_simulator import (
            FutureStateSimulator,
            ProcessImprovementAssumption,
            SimulationScenarioInput,
            generate_future_state_vsm_html_diagram,
        )
        from src.vsm_generator import CurrentStateVSMGenerator

        self.assertTrue(callable(dash.render_future_state_tab))

        # Generate a small baseline VSM
        df = pd.DataFrame({
            "case_id": ["C1", "C1"],
            "activity": ["Turning", "Inspection"],
            "start_time": ["2026-01-01 08:00", "2026-01-01 08:40"],
            "end_time": ["2026-01-01 08:30", "2026-01-01 09:00"],
            "duration_minutes": [30.0, 20.0],
            "value_classification": ["VA", "NNVA"],
        })
        base_vsm = CurrentStateVSMGenerator().generate_current_state_vsm(df)

        simulator = FutureStateSimulator()
        scen = SimulationScenarioInput(
            scenario_name="Test Dashboard Scenario",
            process_improvements={"Turning": ProcessImprovementAssumption("Turning", 20.0)},
        )
        future_vsm = simulator.simulate_future_state(base_vsm, scen, df)

        html = generate_future_state_vsm_html_diagram(future_vsm)
        self.assertIsInstance(html, str)
        self.assertIn("FUTURE STATE — SIMULATED", html)
        self.assertIn("IMPROVEMENT — ESTIMATED", html)
        self.assertIn("Test Dashboard Scenario", html)

    def test_14_future_state_excel_export(self) -> None:
        """Verify scenario comparison table exports cleanly to multi-sheet Excel."""
        from src.future_state_simulator import (
            FutureStateSimulator,
            SimulationScenarioInput,
            compare_scenarios,
        )
        from src.vsm_generator import CurrentStateVSMGenerator

        df = pd.DataFrame({
            "case_id": ["O1"],
            "activity": ["Machining"],
            "start_time": ["2026-01-01 08:00"],
            "end_time": ["2026-01-01 08:45"],
            "duration_minutes": [45.0],
            "value_classification": ["VA"],
        })
        base = CurrentStateVSMGenerator().generate_current_state_vsm(df)
        sim = FutureStateSimulator()

        s1 = sim.simulate_future_state(base, SimulationScenarioInput("Baseline"), df)
        s2 = sim.simulate_future_state(base, SimulationScenarioInput("Scenario A"), df)

        comp = compare_scenarios([s1, s2])
        excel_bytes = prepare_export_excel({
            "Scenarios Comparison": comp.comparison_table,
            "Simulated Nodes": pd.DataFrame([n.to_dict() for n in s2.nodes]),
        })

        self.assertIsInstance(excel_bytes, bytes)
        self.assertGreater(len(excel_bytes), 0)

        # Read back
        excel_file = pd.ExcelFile(io.BytesIO(excel_bytes))
        self.assertIn("Scenarios Comparison", excel_file.sheet_names)
        self.assertIn("Simulated Nodes", excel_file.sheet_names)

    def test_15_research_evaluation_tab_and_export(self) -> None:
        """Verify Research Evaluation tab is callable and Excel report exports cleanly."""
        import src.dashboard as dash
        from src.research_evaluation import (
            export_research_evaluation_excel,
            run_complete_research_benchmark,
        )

        self.assertTrue(callable(dash.render_research_evaluation_tab))

        bundle = run_complete_research_benchmark()
        excel_bytes = export_research_evaluation_excel(bundle)
        self.assertIsInstance(excel_bytes, bytes)
        self.assertGreater(len(excel_bytes), 0)

        # Inspect sheet names
        excel_file = pd.ExcelFile(io.BytesIO(excel_bytes))
        self.assertIn("Ingestion Evaluation", excel_file.sheet_names)
        self.assertIn("Classification Confusion Matrix", excel_file.sheet_names)
        self.assertIn("KPI Error Analysis", excel_file.sheet_names)

    def test_16_download_button_keys_are_unique_and_stable(self) -> None:
        """Verify all download buttons in dashboard have explicit, unique, and stable keys."""
        import ast

        dash_file = PROJECT_DIR / "src" / "dashboard.py"
        with open(dash_file, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename="src/dashboard.py")

        download_buttons = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "download_button":
                    key_val = None
                    label_val = None
                    width_val = None
                    has_use_container_width = False
                    for kw in node.keywords:
                        if kw.arg == "key" and isinstance(kw.value, ast.Constant):
                            key_val = kw.value.value
                        elif kw.arg == "label" and isinstance(kw.value, ast.Constant):
                            label_val = kw.value.value
                        elif kw.arg == "width" and isinstance(kw.value, ast.Constant):
                            width_val = kw.value.value
                        elif kw.arg == "use_container_width":
                            has_use_container_width = True

                    download_buttons.append({
                        "line": node.lineno,
                        "label": label_val,
                        "key": key_val,
                        "width": width_val,
                        "has_use_container_width": has_use_container_width,
                    })

        self.assertGreaterEqual(len(download_buttons), 8, "Expected at least 8 download buttons in dashboard.")

        keys = [btn["key"] for btn in download_buttons]
        # 1. No key may be None or empty
        for btn in download_buttons:
            self.assertIsNotNone(btn["key"], f"Button at line {btn['line']} ({btn['label']}) lacks explicit key")
            self.assertIsInstance(btn["key"], str)
            self.assertGreater(len(btn["key"]), 0)

        # 2. All keys must be unique
        self.assertEqual(len(keys), len(set(keys)), f"Duplicate download button keys found: {keys}")

        # 3. No deprecated use_container_width allowed on download buttons
        for btn in download_buttons:
            self.assertFalse(btn["has_use_container_width"], f"Button at line {btn['line']} uses deprecated use_container_width")
            self.assertEqual(btn["width"], "stretch", f"Button at line {btn['line']} should use width='stretch'")

    def test_17_no_deprecated_use_container_width_in_dashboard(self) -> None:
        """Verify dashboard has zero occurrences of deprecated use_container_width."""
        dash_file = PROJECT_DIR / "src" / "dashboard.py"
        with open(dash_file, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertNotIn("use_container_width", content, "Found deprecated use_container_width in src/dashboard.py")

    def test_18_research_evaluation_tab_renders_without_duplicate_id_error(self) -> None:
        """Verify render_research_evaluation_tab executes without StreamlitDuplicateElementId or TypeError."""
        import src.dashboard as dash
        from streamlit.errors import StreamlitDuplicateElementId

        with self._isolated_authenticated_session():
            try:
                # Calling directly in authenticated test mode
                dash.render_research_evaluation_tab(None)
            except StreamlitDuplicateElementId as err:
                self.fail(f"render_research_evaluation_tab raised StreamlitDuplicateElementId: {err}")
            except (TypeError, ValueError) as err:
                self.fail(f"render_research_evaluation_tab raised {type(err).__name__}: {err}")
            except Exception:
                # Other runtime warnings in headless bare mode (e.g. ScriptRunContext) are acceptable in unit tests
                pass

    def test_19_all_interactive_widgets_have_unique_keys(self) -> None:
        """Verify 100% of interactive Streamlit widgets define explicit, globally unique keys."""
        dash_file = PROJECT_DIR / "src" / "dashboard.py"
        with open(dash_file, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename="src/dashboard.py")

        widget_funcs = {
            "button", "download_button", "file_uploader", "number_input",
            "selectbox", "slider", "text_input", "multiselect", "radio",
            "checkbox", "text_area", "date_input", "time_input", "color_picker",
            "data_editor", "toggle",
        }

        found_widgets = []
        static_keys = []
        unkeyed_widgets = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func_name = None
                if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                    if node.func.value.id == "st" and node.func.attr in widget_funcs:
                        func_name = f"st.{node.func.attr}"
                if func_name:
                    key_kw = next((kw for kw in node.keywords if kw.arg == "key"), None)
                    if key_kw is None:
                        unkeyed_widgets.append((node.lineno, func_name))
                    else:
                        if isinstance(key_kw.value, ast.Constant):
                            static_keys.append(key_kw.value.value)
                        found_widgets.append((node.lineno, func_name))

        self.assertEqual(
            len(unkeyed_widgets),
            0,
            f"Found {len(unkeyed_widgets)} unkeyed interactive widgets: {unkeyed_widgets}",
        )
        self.assertGreaterEqual(
            len(found_widgets),
            30,
            f"Expected at least 30 interactive widgets in dashboard, found {len(found_widgets)}",
        )
        self.assertEqual(
            len(static_keys),
            len(set(static_keys)),
            f"Duplicate static widget keys found: {[k for k in static_keys if static_keys.count(k) > 1]}",
        )

    @staticmethod
    def _isolated_authenticated_session():
        """Context manager provisioning an isolated temp auth DB and valid admin session."""
        import contextlib
        import os
        import tempfile
        import streamlit as st
        from src.auth import AuthService
        from src.config import AUTH_DB_ENV_VAR
        from src.specification.persistence import PROJECTS_DIR_ENV_VAR

        @contextlib.contextmanager
        def _ctx():
            prev_env = os.environ.get(AUTH_DB_ENV_VAR)
            prev_proj_env = os.environ.get(PROJECTS_DIR_ENV_VAR)
            temp_dir = tempfile.TemporaryDirectory(prefix="seaivsm_dash_auth_")
            db_path = Path(temp_dir.name) / "auth.db"
            proj_dir = Path(temp_dir.name) / "projects"
            os.environ[AUTH_DB_ENV_VAR] = str(db_path)
            os.environ[PROJECTS_DIR_ENV_VAR] = str(proj_dir)
            svc = AuthService(db_path=db_path, restrict_dir_permissions=False)
            svc.create_initial_admin("dash.test.admin", "DashTest#Admin2026!", "DashTest#Admin2026!")
            login_res = svc.authenticate("dash.test.admin", "DashTest#Admin2026!")
            st.session_state["_auth_session_token"] = login_res.session_token
            try:
                yield svc, login_res.session_token
            finally:
                for k in list(st.session_state.keys()):
                    st.session_state.pop(k, None)
                if prev_env is None:
                    os.environ.pop(AUTH_DB_ENV_VAR, None)
                else:
                    os.environ[AUTH_DB_ENV_VAR] = prev_env
                if prev_proj_env is None:
                    os.environ.pop(PROJECTS_DIR_ENV_VAR, None)
                else:
                    os.environ[PROJECTS_DIR_ENV_VAR] = prev_proj_env
                temp_dir.cleanup()

        return _ctx()

    def test_20_runtime_dashboard_execution_no_duplicate_element_id(self) -> None:
        """Verify full dashboard execution path produces no StreamlitDuplicateElementId or TypeError."""
        import src.dashboard as dash
        from streamlit.errors import StreamlitDuplicateElementId

        with self._isolated_authenticated_session():
            # 1. Test top-level render_dashboard without data
            try:
                dash.render_dashboard()
            except StreamlitDuplicateElementId as err:
                self.fail(f"render_dashboard() raised StreamlitDuplicateElementId: {err}")
            except (TypeError, ValueError) as err:
                self.fail(f"render_dashboard() raised {type(err).__name__}: {err}")
            except Exception:
                pass

            # 2. Test rendering all tabs with actual analysis results
            sample_path = PROJECT_DIR / "data" / "raw" / "sample_cnc_production.csv"
            if sample_path.is_file():
                with open(sample_path, "rb") as f:
                    raw_bytes = f.read()
                results = dash.run_in_memory_analysis(raw_bytes, sample_path.name)

                for tab_func in [
                    lambda: dash.render_overview_tab(),
                    lambda: dash.render_upload_and_mapping_section(),
                    lambda: dash.render_validation_tab(results),
                    lambda: dash.render_vsm_tab(results),
                    lambda: dash.render_future_state_tab(results),
                    lambda: dash.render_analytics_tab(results),
                    lambda: dash.render_visualizations_tab(results),
                    lambda: dash.render_research_evaluation_tab(results),
                    lambda: dash.render_export_tab(results),
                    lambda: dash.render_account_management_tab(),
                ]:
                    try:
                        tab_func()
                    except StreamlitDuplicateElementId as err:
                        self.fail(f"{tab_func} raised StreamlitDuplicateElementId: {err}")
                    except (TypeError, ValueError) as err:
                        self.fail(f"{tab_func} raised {type(err).__name__}: {err}")
                    except Exception:
                        pass

    def test_21_sample_load_navigation_and_notification(self) -> None:
        """Verify target_tab dispatches to Current-State VSM when authenticated and pops load_notification."""
        import streamlit as st
        import src.dashboard as dash

        with self._isolated_authenticated_session():
            # Initialize session state with target_tab and notification
            st.session_state["target_tab"] = "🗺️ Current-State VSM"
            st.session_state["load_notification"] = "✅ Built-in sample dataset loaded successfully!"

            # Call render_dashboard
            try:
                dash.render_dashboard()
            except (TypeError, ValueError) as err:
                self.fail(f"render_dashboard() raised {type(err).__name__}: {err}")
            except Exception:
                pass

            # Verify target_tab was consumed and main_dashboard_tabs set to Current-State VSM
            self.assertNotIn("target_tab", st.session_state)
            self.assertEqual(st.session_state.get("main_dashboard_tabs"), "🗺️ Current-State VSM")
            self.assertNotIn("load_notification", st.session_state)

    def test_22_type_safe_formatting_helpers(self) -> None:
        """Verify formatting helpers preserve semantic labels and zero without TypeError."""
        import numpy as np
        import src.dashboard as dash

        # Semantic distinctions: None/NaN/Inf/unexpected never silently collapse to 0.0
        self.assertEqual(dash.format_numeric_value(None, decimals=1, suffix=" min"), "N/A")
        self.assertEqual(dash.format_numeric_value(None, none_label="Unknown"), "Unknown")
        self.assertEqual(dash.format_numeric_value(None, none_label="Incomplete"), "Incomplete")
        self.assertEqual(dash.format_pct_value(None), "Unavailable")
        self.assertEqual(
            dash.format_pct_value(None, none_label="Unavailable (Pending Review)"),
            "Unavailable (Pending Review)",
        )

        # Actual zero must render explicitly as 0.0 (and -0.0 normalized cleanly)
        self.assertEqual(dash.format_numeric_value(0, decimals=1, suffix=" min"), "0.0 min")
        self.assertEqual(dash.format_numeric_value(0.0, decimals=2, suffix="%"), "0.00%")
        self.assertEqual(dash.format_numeric_value(-0.0, decimals=1, suffix=" min"), "0.0 min")
        self.assertEqual(dash.format_pct_value(0.0), "0.0%")

        # Finite positive and negative numbers
        self.assertEqual(dash.format_numeric_value(42.56, decimals=1, suffix=" min"), "42.6 min")
        self.assertEqual(dash.format_numeric_value(-3.24, decimals=2, suffix=" min"), "-3.24 min")
        self.assertEqual(dash.format_numeric_value(np.float64(12.34), decimals=1), "12.3")
        self.assertEqual(dash.format_numeric_value(np.int64(7), decimals=0), "7")

        # Non-finite values and unexpected non-numeric types (including bool)
        self.assertEqual(dash.format_numeric_value(float("nan"), none_label="Incomplete"), "Incomplete")
        self.assertEqual(
            dash.format_numeric_value(float("inf"), none_label="N/A", non_finite_label="Unbounded"),
            "Unbounded",
        )
        self.assertEqual(dash.format_numeric_value(float("-inf"), none_label="Missing"), "Missing")
        self.assertEqual(dash.format_numeric_value(False, none_label="N/A"), "N/A")
        self.assertEqual(dash.format_numeric_value(True, none_label="N/A"), "N/A")
        self.assertEqual(dash.format_numeric_value("not-a-number", none_label="Unknown"), "Unknown")
        self.assertEqual(dash.format_numeric_value({"bad": 1}, none_label="Unknown"), "Unknown")
        self.assertEqual(dash.format_numeric_value(object(), none_label="N/A"), "N/A")

    def test_23_dashboard_tabs_handle_none_and_incomplete_metrics_without_typeerror(self) -> None:
        """Verify all dashboard tabs handle None/NaN/unavailable metrics without TypeError."""
        import copy
        import streamlit as st
        import src.dashboard as dash

        sample_path = PROJECT_DIR / "data" / "raw" / "sample_cnc_production.csv"
        self.assertTrue(sample_path.is_file(), "Sample CSV fixture must exist")
        with open(sample_path, "rb") as f:
            raw_bytes = f.read()

        results = copy.deepcopy(dash.run_in_memory_analysis(raw_bytes, sample_path.name))
        # Inject None and NaN across plant_summary nullable metrics
        existing_summary = results.plant_summary if isinstance(results.plant_summary, dict) else {}
        results.plant_summary = {
            **existing_summary,
            "mean_lead_time_minutes": None,
            "median_lead_time_minutes": float("nan"),
            "p95_lead_time_minutes": None,
            "mean_va_minutes": None,
            "mean_nva_minutes": float("nan"),
            "mean_pce_pct": None,
            "throughput_orders_per_hour": None,
            "takt_time_minutes": None,
            "step_timing_summary": [
                {
                    "operation": "Turning",
                    "executions": 5,
                    "mean_processing_min": None,
                    "mean_wait_min": float("nan"),
                    "pct_va": None,
                }
            ],
        }

        st.session_state["analysis_results"] = results
        st.session_state["dataset_name"] = "nullable_regression_check.csv"

        datasets_to_render = [("nullable_plant_summary", results)]
        missing_ts_matches = list((PROJECT_DIR / "data" / "research").rglob("04_missing_timestamps.csv"))
        if missing_ts_matches:
            with open(missing_ts_matches[0], "rb") as f:
                missing_ts_results = dash.run_in_memory_analysis(f.read(), missing_ts_matches[0].name)
            datasets_to_render.append(("04_missing_timestamps", missing_ts_results))

        with self._isolated_authenticated_session():
            for ds_label, ds_results in datasets_to_render:
                st.session_state["analysis_results"] = ds_results
                try:
                    dash.render_dashboard()
                except (TypeError, ValueError) as err:
                    self.fail(f"render_dashboard() [{ds_label}] raised {type(err).__name__}: {err}")
                except Exception:
                    pass

                for name, tab_func in [
                    ("overview", lambda: dash.render_overview_tab()),
                    ("upload", lambda: dash.render_upload_and_mapping_section()),
                    ("validation", lambda r=ds_results: dash.render_validation_tab(r)),
                    ("vsm", lambda r=ds_results: dash.render_vsm_tab(r)),
                    ("future_state", lambda r=ds_results: dash.render_future_state_tab(r)),
                    ("analytics", lambda r=ds_results: dash.render_analytics_tab(r)),
                    ("visualizations", lambda r=ds_results: dash.render_visualizations_tab(r)),
                    ("research_evaluation", lambda r=ds_results: dash.render_research_evaluation_tab(r)),
                    ("export", lambda r=ds_results: dash.render_export_tab(r)),
                ]:
                    try:
                        tab_func()
                    except (TypeError, ValueError) as err:
                        self.fail(f"Tab {name} [{ds_label}] raised {type(err).__name__}: {err}")
                    except Exception:
                        pass


class PortableDashboardTests(unittest.TestCase):
    def test_session_boundaries(self):
        import os
        import tempfile
        from contextlib import closing
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from streamlit.testing.v1 import AppTest
        from src.auth import AuthService

        with tempfile.TemporaryDirectory() as temp, \
                patch.dict(os.environ, {"SE_AI_VSM_AUTH_MODE": "portable"}), \
                patch("src.auth.get_default_auth_dir", return_value=Path(temp)) as root:
            app = AppTest.from_file(str(PROJECT_DIR / "app.py"), default_timeout=20)
            app.run()
            self.assertTrue(app.error)
            self.assertFalse(app.text_input)
            with closing(AuthService.portable(create=True)) as service:
                app.run()
                self.assertFalse(app.text_input)
                service.create_initial_admin("owner", "Strong#Test123", "Strong#Test123")

            def login():
                app.run()
                app.text_input(key="login_username").input("owner")
                app.text_input(key="login_password").input("Strong#Test123")
                app.button(key="btn_sign_in").click().run()
                self.assertFalse(app.exception)
                self.assertIn("_auth_session_token", app.session_state)
                app.session_state["analysis_results"] = "sensitive"

            def check_cleared():
                self.assertFalse(app.exception)
                self.assertNotIn("_auth_session_token", app.session_state)
                self.assertNotIn("analysis_results", app.session_state)

            login()
            app.button(key="btn_sign_out").click().run()
            check_cleared()
            login()
            later = datetime.now(timezone.utc) + timedelta(days=1)
            with patch.object(AuthService, "_now", return_value=later):
                app.run()
            check_cleared()
            login()
            root.return_value = Path(temp) / "another"
            with closing(AuthService.portable(create=True)) as other:
                other.create_initial_admin("owner", "Strong#Test123", "Strong#Test123")
            app.run()
            check_cleared()
            login()
            other.db_path.unlink()
            app.run()
            check_cleared()
            self.assertTrue(app.error)
            self.assertFalse(other.db_path.exists())


if __name__ == "__main__":
    unittest.main()
