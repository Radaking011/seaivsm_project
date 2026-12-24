"""Unit tests for Stage 6 local SQLite + artifact directory project persistence."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.specification.enums import ContainerFormat, InformationType, InputRepresentation, NodeType, ProcessingRoute
from src.specification.image_processing.graph_adapter import (
    add_graph_edge,
    add_graph_node,
    confirm_graph_review,
    rename_graph_node,
)
from src.specification.persistence.project_store import (
    PROJECTS_DIR_ENV_VAR,
    ProjectIntegrityError,
    ProjectNotFoundError,
    ProjectPersistenceError,
    ProjectStore,
    resolve_default_projects_dir,
)
from src.specification.process_models import ProcessEdge, ProcessGraph, ProcessNode
from src.specification.provenance import GraphProvenance


def _sample_graph(valid: bool = True) -> ProcessGraph:
    from datetime import datetime, timezone

    prov = GraphProvenance(
        source_file_name="sample_flow.png",
        file_sha256="a" * 64,
        container_format=ContainerFormat.PNG,
        input_representation=InputRepresentation.RASTER_IMAGE,
        information_type=InformationType.PROCESS_SPECIFICATION,
        processing_route=ProcessingRoute.SPECIFICATION_ANALYTICS,
        ingested_at_utc=datetime.now(timezone.utc),
        extractor_engine_version="1.0.0",
    )
    g = ProcessGraph(graph_id="G_TEST", name="Test Flowchart", provenance=prov)
    g.add_node(ProcessNode(node_id="N1", node_type=NodeType.START_EVENT, name="Start"))
    g.add_node(ProcessNode(node_id="N2", node_type=NodeType.OPERATION, name="Cutting"))
    if valid:
        g.add_node(ProcessNode(node_id="N3", node_type=NodeType.END_EVENT, name="End"))
        g.add_edge(ProcessEdge(edge_id="E1", source_node_id="N1", target_node_id="N2"))
        g.add_edge(ProcessEdge(edge_id="E2", source_node_id="N2", target_node_id="N3"))
    else:
        g.add_edge(ProcessEdge(edge_id="E1", source_node_id="N1", target_node_id="N2"))
    return g


class TestLocalProjectPersistence(unittest.TestCase):
    def test_resolve_default_projects_dir_uses_override_or_localappdata(self) -> None:
        prev = os.environ.get(PROJECTS_DIR_ENV_VAR)
        with tempfile.TemporaryDirectory() as tmp:
            os.environ[PROJECTS_DIR_ENV_VAR] = tmp
            try:
                self.assertEqual(resolve_default_projects_dir(), Path(tmp).resolve())
            finally:
                if prev is None:
                    os.environ.pop(PROJECTS_DIR_ENV_VAR, None)
                else:
                    os.environ[PROJECTS_DIR_ENV_VAR] = prev

    def test_create_save_reopen_preserves_image_graph_and_revisions(self) -> None:
        img_bytes = b"\x89PNG\r\n\x1a\nFAKE_PNG_PAYLOAD_FOR_STORAGE_CHECK"
        img_sha = hashlib.sha256(img_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            store = ProjectStore(root_dir=tmp)
            draft_graph = _sample_graph(valid=False)
            opened = store.create_project(
                name="Gearbox Shaft Flow",
                original_image_bytes=img_bytes,
                original_image_filename="gearbox_diagram.png",
                process_graph=draft_graph,
                extraction_metadata={"ocr_region_count": 3, "shape_count": 2},
                created_by="mentor.demo",
            )
            self.assertEqual(opened.summary.current_revision, 1)
            self.assertEqual(opened.summary.original_image_sha256, img_sha)
            self.assertEqual(opened.original_image_bytes, img_bytes)
            self.assertTrue(opened.image_integrity_ok)
            self.assertFalse(opened.validation_result.is_valid)

            # Repair & save revision 2
            repaired = rename_graph_node(opened.process_graph, "N2", "CNC Turning", reviewer="mentor.demo")
            repaired = add_graph_node(repaired, "N3", "Dispatch", NodeType.END_EVENT, reviewer="mentor.demo")
            repaired = add_graph_edge(repaired, "N2", "N3", reviewer="mentor.demo")
            confirmed, _ = confirm_graph_review(repaired, reviewer="mentor.demo")

            rev2 = store.save_revision(
                opened.summary.project_id,
                process_graph=confirmed,
                saved_by="mentor.demo",
                change_note="Added End event and confirmed",
            )
            self.assertEqual(rev2.summary.current_revision, 2)
            self.assertTrue(rev2.validation_result.is_valid)
            self.assertTrue(rev2.revision.is_human_confirmed)

            # Reopen via a brand new ProjectStore handle
            reopened_store = ProjectStore(root_dir=tmp)
            listed = reopened_store.list_projects()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0].current_revision, 2)
            self.assertTrue(listed[0].latest_is_confirmed)

            reopened_latest = reopened_store.open_project(opened.summary.project_id)
            self.assertEqual(reopened_latest.original_image_bytes, img_bytes)
            self.assertEqual(reopened_latest.process_graph.nodes["N2"].name, "CNC Turning")
            self.assertEqual(len(reopened_latest.revisions), 2)

            # Can still open historical revision 1 cleanly
            reopened_v1 = reopened_store.open_project(opened.summary.project_id, revision_number=1)
            self.assertEqual(reopened_v1.process_graph.nodes["N2"].name, "Cutting")
            self.assertFalse(reopened_v1.revision.is_human_confirmed)

    def test_failed_save_preserves_previous_valid_revision(self) -> None:
        img_bytes = b"\x89PNG\r\n\x1a\nIMMUTABLE_BYTES"
        with tempfile.TemporaryDirectory() as tmp:
            store = ProjectStore(root_dir=tmp)
            opened = store.create_project(
                name="Rollback Safety",
                original_image_bytes=img_bytes,
                original_image_filename="rollback.png",
                process_graph=_sample_graph(valid=True),
            )
            proj_id = opened.summary.project_id

            # Attempt invalid object save -> fails before DB mutation
            with self.assertRaises(ProjectPersistenceError):
                store.save_revision(proj_id, process_graph="not-a-graph")  # type: ignore[arg-type]

            # Simulate DB write failure mid-transaction -> rolls back cleanly
            real_connect = store._connect
            with mock.patch.object(store, "_connect", wraps=real_connect) as _:
                with mock.patch(
                    "src.specification.persistence.project_store.json.dumps",
                    side_effect=RuntimeError("Disk write simulation error"),
                ):
                    with self.assertRaises(RuntimeError):
                        store.save_revision(proj_id, process_graph=_sample_graph(valid=True))

            # Latest valid revision 1 remains intact and untouched
            after_fail = store.open_project(proj_id)
            self.assertEqual(after_fail.summary.current_revision, 1)
            self.assertEqual(len(after_fail.revisions), 1)
            self.assertEqual(after_fail.original_image_bytes, img_bytes)

    def test_corrupted_artifact_on_disk_detected_on_reopen(self) -> None:
        img_bytes = b"\x89PNG\r\n\x1a\nORIGINAL"
        with tempfile.TemporaryDirectory() as tmp:
            store = ProjectStore(root_dir=tmp)
            opened = store.create_project(
                name="Tamper Check",
                original_image_bytes=img_bytes,
                original_image_filename="orig.png",
                process_graph=_sample_graph(valid=True),
            )
            opened.original_image_path.write_bytes(b"TAMPERED")
            with self.assertRaises(ProjectIntegrityError):
                store.open_project(opened.summary.project_id)

            with self.assertRaises(ProjectNotFoundError):
                store.open_project("proj_does_not_exist")


if __name__ == "__main__":
    unittest.main()
