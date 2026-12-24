"""Unit & integration tests for Stage 5/8 specification workspace UI and demo end-to-end flow."""

import ast
import tempfile
import unittest
from pathlib import Path

from src.specification.enums import NodeType
from src.specification.image_processing import (
    ImageToSpecificationAdapter,
    add_graph_edge,
    confirm_graph_review,
    rename_graph_node,
)
from src.specification.persistence import ProjectStore
from src.specification.ui.diagram_workspace import build_annotated_overlay_png

PROJECT_DIR = Path(__file__).resolve().parent.parent.parent.parent


class TestDiagramWorkspaceUi(unittest.TestCase):
    def test_all_ui_widgets_have_unique_keys_and_no_deprecated_width(self) -> None:
        ui_file = PROJECT_DIR / "src" / "specification" / "ui" / "diagram_workspace.py"
        src_text = ui_file.read_text(encoding="utf-8")
        self.assertNotIn("use_container_width", src_text)

        tree = ast.parse(src_text, filename=str(ui_file))
        widget_funcs = {
            "button", "download_button", "file_uploader", "number_input",
            "selectbox", "slider", "text_input", "multiselect", "radio",
            "checkbox", "text_area", "date_input", "time_input", "color_picker",
            "data_editor", "toggle",
        }
        keys = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                    if func.value.id == "st" and func.attr in widget_funcs:
                        key_kw = next((kw for kw in node.keywords if kw.arg == "key"), None)
                        self.assertIsNotNone(key_kw, f"Widget st.{func.attr} at line {node.lineno} lacks explicit key")
                        if isinstance(key_kw.value, ast.Constant):
                            keys.append(key_kw.value.value)
        self.assertEqual(len(keys), len(set(keys)), f"Duplicate keys in diagram_workspace.py: {keys}")

    def test_end_to_end_demo_workflow_create_extract_repair_confirm_save_reopen(self) -> None:
        sample_img_path = PROJECT_DIR / "data" / "samples" / "sample_manufacturing_flowchart.png"
        self.assertTrue(sample_img_path.is_file(), f"Missing demo sample flowchart at {sample_img_path}")
        raw_bytes = sample_img_path.read_bytes()

        res = ImageToSpecificationAdapter().process_image_bytes(
            raw_bytes,
            sample_img_path.name,
            graph_name="Demo CNC Flowchart",
        )
        self.assertIsNotNone(res.canonical_graph)
        # Initial demo diagram intentionally has 1 dead-end unlabeled box
        self.assertFalse(res.validation_result.is_valid)

        with tempfile.TemporaryDirectory() as tmp:
            store = ProjectStore(root_dir=tmp)
            opened_v1 = store.create_project(
                name="College Demo Line",
                original_image_bytes=res.preprocessed.original_bytes,
                original_image_filename=res.preprocessed.source_filename,
                process_graph=res.canonical_graph,
                extraction_metadata=res.extraction_bundle.metadata,
                created_by="mentor.demo",
                change_note="Initial offline flowchart extraction",
            )
            self.assertEqual(opened_v1.summary.current_revision, 1)

            # Repair unlabeled dead-end node ('IMG_N_006') & add connection to END_EVENT
            g = opened_v1.process_graph
            end_ids = [nid for nid, n in g.nodes.items() if n.node_type == NodeType.END_EVENT]
            self.assertTrue(end_ids)
            dead_ids = [nid for nid, n in g.nodes.items() if n.name == nid]
            self.assertTrue(dead_ids)

            g = rename_graph_node(g, dead_ids[0], "Rework & Deburr", reviewer="mentor.demo")
            g = add_graph_edge(g, dead_ids[0], end_ids[0], reviewer="mentor.demo")
            confirmed_g, val = confirm_graph_review(g, reviewer="mentor.demo")
            self.assertTrue(val.is_valid)

            # Verify annotated overlay builds cleanly on repaired graph
            overlay = build_annotated_overlay_png(opened_v1.original_image_bytes, graph=confirmed_g)
            self.assertIsNotNone(overlay)
            self.assertGreater(len(overlay or b""), 0)

            store.save_revision(
                opened_v1.summary.project_id,
                process_graph=confirmed_g,
                saved_by="mentor.demo",
                change_note="Renamed rework node, added return flow, and confirmed",
            )

            # Close & reopen project in fresh store instance
            reopened = ProjectStore(root_dir=tmp).open_project(opened_v1.summary.project_id)
            self.assertEqual(reopened.summary.current_revision, 2)
            self.assertTrue(reopened.validation_result.is_valid)
            self.assertTrue(reopened.revision.is_human_confirmed)
            self.assertEqual(reopened.process_graph.nodes[dead_ids[0]].name, "Rework & Deburr")
            self.assertEqual(reopened.original_image_bytes, raw_bytes)


if __name__ == "__main__":
    unittest.main()
