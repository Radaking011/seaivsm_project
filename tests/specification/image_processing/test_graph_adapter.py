"""Unit and integration tests for Stage 4 image-to-specification reconstruction & human review."""

import io
import math
import unittest

from PIL import Image, ImageDraw, ImageFont

from src.specification.enums import ContainerFormat, InputRepresentation, NodeType, ReviewStatus
from src.specification.graph_validation import ValidationIssueCode
from src.specification.image_processing.graph_adapter import (
    ImageToSpecificationAdapter,
    add_graph_edge,
    add_graph_node,
    change_graph_node_type,
    confirm_graph_review,
    remove_graph_edge,
    remove_graph_node,
    rename_graph_node,
    summarize_graph_review_state,
)
from src.specification.image_processing.input_handler import load_and_preprocess_image
from src.specification.image_processing.ocr_engine import OfflineOcrEngine
from src.specification.image_processing.shape_extractor import FlowchartShapeExtractor


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    width: int = 3,
    head_len: int = 14,
    head_half_w: int = 7,
) -> None:
    x1, y1 = start
    x2, y2 = end
    draw.line((x1, y1, x2, y2), fill="black", width=width)
    dx = x2 - x1
    dy = y2 - y1
    length = max(1e-6, math.hypot(dx, dy))
    ux, uy = dx / length, dy / length
    px, py = -uy, ux
    bx = x2 - ux * head_len
    by = y2 - uy * head_len
    draw.polygon(
        [(x2, y2), (bx + px * head_half_w, by + py * head_half_w), (bx - px * head_half_w, by - py * head_half_w)],
        fill="black",
    )


def _to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestGraphReconstructionAdapter(unittest.TestCase):
    def test_valid_simple_and_multi_activity_flowchart_end_to_end(self) -> None:
        img = Image.new("RGB", (1100, 260), "white")
        draw = ImageDraw.Draw(img)
        font = ImageFont.load_default(size=20)

        # Start terminator
        draw.rounded_rectangle((30, 85, 165, 165), radius=38, outline="black", width=3)
        draw.text((62, 112), "Start", fill="black", font=font)

        # Activity 1
        draw.rectangle((235, 80, 425, 170), outline="black", width=3)
        draw.text((260, 112), "Cutting", fill="black", font=font)

        # Activity 2
        draw.rectangle((495, 80, 695, 170), outline="black", width=3)
        draw.text((520, 112), "Assembly", fill="black", font=font)

        # End terminator
        draw.rounded_rectangle((765, 85, 900, 165), radius=38, outline="black", width=3)
        draw.text((805, 112), "End", fill="black", font=font)

        _draw_arrow(draw, (167, 125), (233, 125))
        _draw_arrow(draw, (427, 125), (493, 125))
        _draw_arrow(draw, (697, 125), (763, 125))

        adapter = ImageToSpecificationAdapter()
        res = adapter.process_image_bytes(_to_png(img), "simple_flow.png", graph_name="Simple Flow")

        self.assertIsNotNone(res.canonical_graph)
        self.assertTrue(res.bridge_result.mapping_success)
        self.assertIsNotNone(res.validation_result)
        self.assertTrue(res.validation_result.is_valid, f"Unexpected issues: {res.validation_result.issues}")
        # Never auto-confirmed before human review
        self.assertFalse(res.bridge_result.is_human_confirmed)
        self.assertFalse(res.canonical_graph.metadata.get("is_human_confirmed"))
        self.assertEqual(res.canonical_graph.provenance.container_format, ContainerFormat.PNG)
        self.assertEqual(res.canonical_graph.provenance.input_representation, InputRepresentation.RASTER_IMAGE)

        node_types = [n.node_type for n in res.canonical_graph.nodes.values()]
        self.assertIn(NodeType.START_EVENT, node_types)
        self.assertIn(NodeType.END_EVENT, node_types)
        self.assertEqual(node_types.count(NodeType.OPERATION), 2)
        names = " | ".join(n.name.lower() for n in res.canonical_graph.nodes.values())
        self.assertIn("cutting", names)
        self.assertIn("assembly", names)

    def test_decision_diamond_with_two_branches_validates(self) -> None:
        img = Image.new("RGB", (1100, 440), "white")
        draw = ImageDraw.Draw(img)
        font = ImageFont.load_default(size=18)

        draw.rounded_rectangle((30, 175, 165, 255), radius=38, outline="black", width=3)
        draw.text((62, 202), "Start", fill="black", font=font)

        # Diamond at center-left
        draw.polygon([(350, 130), (450, 215), (350, 300), (250, 215)], outline="black", width=3)
        draw.text((322, 202), "Pass?", fill="black", font=font)

        # Upper branch activity
        draw.rectangle((540, 60, 720, 140), outline="black", width=3)
        draw.text((575, 88), "Pack", fill="black", font=font)

        # Lower branch activity
        draw.rectangle((540, 290, 720, 370), outline="black", width=3)
        draw.text((570, 318), "Rework", fill="black", font=font)

        # End terminator
        draw.rounded_rectangle((810, 175, 945, 255), radius=38, outline="black", width=3)
        draw.text((852, 202), "End", fill="black", font=font)

        _draw_arrow(draw, (167, 215), (248, 215))
        _draw_arrow(draw, (405, 168), (538, 100))
        _draw_arrow(draw, (405, 262), (538, 330))
        _draw_arrow(draw, (722, 100), (835, 173))
        _draw_arrow(draw, (722, 330), (835, 257))

        res = ImageToSpecificationAdapter().process_image_bytes(_to_png(img), "decision_flow.png")
        self.assertIsNotNone(res.canonical_graph)
        self.assertIsNotNone(res.validation_result)
        self.assertTrue(res.validation_result.is_valid, f"Validation issues: {res.validation_result.issues}")
        self.assertTrue(
            any(n.node_type == NodeType.DECISION_GATEWAY_XOR for n in res.canonical_graph.nodes.values())
        )
        self.assertGreaterEqual(len(res.canonical_graph.edges), 5)

    def test_missing_start_end_and_ambiguous_nodes_fail_validation_honestly(self) -> None:
        img = Image.new("RGB", (600, 240), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((60, 70, 220, 160), outline="black", width=3)
        draw.rectangle((340, 70, 500, 160), outline="black", width=3)
        _draw_arrow(draw, (222, 115), (338, 115))

        res = ImageToSpecificationAdapter().process_image_bytes(_to_png(img), "no_terminators.png")
        self.assertIsNotNone(res.canonical_graph)
        self.assertIsNotNone(res.validation_result)
        self.assertFalse(res.validation_result.is_valid)
        codes = {i.issue_code for i in res.validation_result.issues}
        self.assertIn(ValidationIssueCode.NO_START_EVENT, codes)
        self.assertIn(ValidationIssueCode.NO_END_EVENT, codes)
        # Missing labels flagged uncertain without fabrication
        self.assertTrue(all(n.metadata.get("is_uncertain") for n in res.canonical_graph.nodes.values()))
        # Cannot human-confirm an invalid graph
        with self.assertRaises(ValueError):
            confirm_graph_review(res.canonical_graph, reviewer="tester")

    def test_dangling_edge_in_strict_bundle_fails_bridge_mapping(self) -> None:
        img = Image.new("RGB", (520, 220), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((40, 70, 170, 150), outline="black", width=3)
        # Detached arrow pointing to nowhere
        _draw_arrow(draw, (250, 110), (380, 110))

        artifact = load_and_preprocess_image(_to_png(img), "dangling.png")
        ocr_res = OfflineOcrEngine(ocr_callable=lambda _: ([], [])).extract(artifact)
        geom_res = FlowchartShapeExtractor().extract(artifact, ocr_result=ocr_res)

        adapter = ImageToSpecificationAdapter()
        strict_res = adapter.reconstruct_from_components(
            artifact, ocr_res, geom_res, include_dangling_edges=True
        )
        self.assertFalse(strict_res.bridge_result.mapping_success)
        self.assertIsNone(strict_res.canonical_graph)

        # Default interactive mode isolates unmapped connectors cleanly for repair
        ui_res = adapter.reconstruct_from_components(
            artifact, ocr_res, geom_res, include_dangling_edges=False
        )
        self.assertIsNotNone(ui_res.canonical_graph)
        self.assertGreaterEqual(len(ui_res.unmapped_connectors), 1)

    def test_human_review_mutations_and_confirmation_after_repair(self) -> None:
        img = Image.new("RGB", (620, 240), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((60, 70, 220, 160), outline="black", width=3)
        draw.rectangle((360, 70, 520, 160), outline="black", width=3)
        # No arrow drawn (missing connector!)

        res = ImageToSpecificationAdapter().process_image_bytes(_to_png(img), "repair_me.png")
        graph = res.canonical_graph
        self.assertIsNotNone(graph)
        nids = list(graph.nodes.keys())

        # Rename, change types to START and OPERATION, add missing END + edges, remove extra edge
        graph = rename_graph_node(graph, nids[0], "Order Release", reviewer="student1")
        graph = change_graph_node_type(graph, nids[0], NodeType.START_EVENT, reviewer="student1")
        graph = rename_graph_node(graph, nids[1], "CNC Turning", reviewer="student1")
        graph = add_graph_node(graph, "MAN_END", "Dispatch", NodeType.END_EVENT, reviewer="student1")
        graph = add_graph_edge(graph, nids[0], nids[1], reviewer="student1")
        graph = add_graph_edge(graph, nids[1], "MAN_END", reviewer="student1")

        # Temporary extra node/edge add+remove
        graph = add_graph_node(graph, "TEMP_N", "Temp", NodeType.OPERATION, reviewer="student1")
        graph = add_graph_edge(graph, nids[1], "TEMP_N", edge_id="E_TEMP", reviewer="student1")
        graph = remove_graph_edge(graph, "E_TEMP", reviewer="student1")
        graph = remove_graph_node(graph, "TEMP_N", reviewer="student1")

        confirmed, val = confirm_graph_review(graph, reviewer="student1")
        self.assertTrue(val.is_valid)
        self.assertTrue(confirmed.metadata["is_human_confirmed"])
        summary = summarize_graph_review_state(confirmed)
        self.assertGreaterEqual(summary["corrected"], 1)
        self.assertEqual(summary["uncertain"], 0)
        self.assertEqual(confirmed.nodes[nids[0]].metadata["review_status"], ReviewStatus.HUMAN_OVERRIDDEN.value)


if __name__ == "__main__":
    unittest.main()
