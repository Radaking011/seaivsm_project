"""Modular Streamlit workspace UI for process flowchart ingestion, review, and persistence."""

from __future__ import annotations

import hashlib
import io
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw
import pandas as pd
import streamlit as st

from src.config import PROJECT_ROOT
from src.specification.enums import NodeType, ReviewStatus
from src.specification.graph_validation import ValidationResult, validate_process_graph
from src.specification.image_processing import (
    FlowchartExtractionPipelineResult,
    ImageInputError,
    ImageToSpecificationAdapter,
    add_graph_edge,
    add_graph_node,
    change_graph_node_type,
    confirm_graph_review,
    remove_graph_edge,
    remove_graph_node,
    rename_graph_node,
    summarize_graph_review_state,
    update_graph_edge,
)
from src.specification.persistence import (
    ProjectPersistenceError,
    ProjectStore,
)
from src.specification.process_models import ProcessGraph

_SAMPLE_FLOWCHART_REL = PROJECT_ROOT / "data" / "samples" / "sample_manufacturing_flowchart.png"

_STATE_PROJECT_ID = "spec_active_project_id"
_STATE_PROJECT_NAME = "spec_active_project_name"
_STATE_PROJECT_DESC = "spec_active_project_desc"
_STATE_REVISION_NUM = "spec_active_revision_number"
_STATE_IMAGE_BYTES = "spec_active_image_bytes"
_STATE_IMAGE_NAME = "spec_active_image_filename"
_STATE_IMAGE_SHA = "spec_active_image_sha256"
_STATE_EXTRACTION_META = "spec_active_extraction_meta"
_STATE_PROCESS_GRAPH = "spec_active_process_graph"
_STATE_VALIDATION = "spec_active_validation_result"
_STATE_UNMAPPED_CONNS = "spec_active_unmapped_connectors"
_STATE_OCR_ROWS = "spec_active_ocr_rows"
_STATE_SHAPE_ROWS = "spec_active_shape_rows"
_STATE_LAST_NOTICE = "spec_last_status_notice"


def build_annotated_overlay_png(
    image_bytes: bytes,
    graph: Optional[ProcessGraph] = None,
    ocr_rows: Optional[List[Dict[str, Any]]] = None,
) -> Optional[bytes]:
    """Draw color-coded detection and review status boxes over a separate copy of the original image."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            canvas = img.convert("RGB")
    except Exception:
        return None

    draw = ImageDraw.Draw(canvas)

    # Overlay OCR regions lightly in cyan/amber
    if ocr_rows:
        for row in ocr_rows:
            bbox = row.get("bbox_original_xyxy")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                x1, y1, x2, y2 = [float(v) for v in bbox]
                color = (217, 119, 6) if row.get("uncertain") else (14, 165, 233)
                draw.rectangle((x1, y1, x2, y2), outline=color, width=2)

    # Overlay reconstructed graph nodes color-coded by review & certainty state
    if graph is not None:
        for node_id, node in graph.nodes.items():
            bbox = node.metadata.get("bbox_original_xyxy")
            if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
                continue
            x1, y1, x2, y2 = [float(v) for v in bbox]
            status = node.metadata.get("review_status", ReviewStatus.DRAFT_EXTRACTION.value)
            is_uncertain = bool(node.metadata.get("is_uncertain"))
            if status == ReviewStatus.HUMAN_CONFIRMED.value:
                color = (22, 163, 74)  # green
            elif status == ReviewStatus.HUMAN_OVERRIDDEN.value:
                color = (37, 99, 235)  # blue
            elif is_uncertain:
                color = (220, 38, 38)  # red/amber warning
            else:
                color = (245, 158, 11)  # draft amber
            draw.rectangle((x1, y1, x2, y2), outline=color, width=4)
            label_y = max(2.0, y1 - 16.0)
            draw.rectangle((x1, label_y, min(float(canvas.width), x1 + 110.0), label_y + 15.0), fill=color)
            draw.text((x1 + 3.0, label_y + 1.0), f"{node_id}", fill=(255, 255, 255))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def _format_status_badge(status: str, *, is_uncertain: bool = False) -> str:
    if is_uncertain and status == ReviewStatus.DRAFT_EXTRACTION.value:
        return "⚠️ Ambiguous / Low Confidence"
    if status == ReviewStatus.HUMAN_CONFIRMED.value:
        return "✅ User-Confirmed"
    if status == ReviewStatus.HUMAN_OVERRIDDEN.value:
        return "✏️ User-Corrected"
    return "🟡 Auto-Extracted (Draft)"


def _pipeline_result_to_session(
    res: FlowchartExtractionPipelineResult,
    *,
    project_name: Optional[str] = None,
) -> Tuple[Optional[ProcessGraph], Optional[ValidationResult], Dict[str, Any]]:
    ocr_rows = [
        {
            "Region ID": r.region_id,
            "Extracted Text": r.text,
            "Confidence": r.confidence,
            "Uncertain?": bool(r.is_low_confidence or r.is_unreadable_or_noise),
            "Status": _format_status_badge(r.review_status.value, is_uncertain=(r.is_low_confidence or r.is_unreadable_or_noise)),
            "Normalized BBox": str(r.bbox_norm_yxyx),
            "bbox_original_xyxy": [round(float(x), 2) for x in r.bbox_original_xyxy],
            "uncertain": bool(r.is_low_confidence or r.is_unreadable_or_noise),
        }
        for r in res.ocr_result.regions
    ]
    shape_rows = [
        {
            "Element": s.shape_id,
            "Kind": f"Shape:{s.shape_type.value}",
            "Confidence": s.confidence,
            "Uncertain?": s.is_ambiguous,
            "Details": "; ".join(s.ambiguity_reasons) if s.ambiguity_reasons else "Closed boundary detected",
        }
        for s in res.geometry_result.shapes
    ] + [
        {
            "Element": c.connector_id,
            "Kind": "Arrow" if c.direction_known else "Ambiguous Connector",
            "Confidence": c.confidence,
            "Uncertain?": c.is_ambiguous,
            "Details": (
                f"{c.source_shape_id or '?'} -> {c.target_shape_id or '?'}"
                + (f" ({'; '.join(c.ambiguity_reasons)})" if c.ambiguity_reasons else "")
            ),
        }
        for c in res.geometry_result.connectors
    ]
    unmapped_rows = [
        {
            "Connector ID": c.connector_id,
            "Source Candidate": c.source_shape_id or "<detached>",
            "Target Candidate": c.target_shape_id or "<detached>",
            "Reasons": "; ".join(c.ambiguity_reasons) or "Undirected or disconnected",
        }
        for c in res.unmapped_connectors
    ]
    meta: Dict[str, Any] = {
        **res.extraction_bundle.metadata,
        "ocr_rows": ocr_rows,
        "shape_rows": shape_rows,
        "unmapped_connectors": unmapped_rows,
        "extraction_warnings": [i.message for i in res.bridge_result.issues],
        "ocr_succeeded": res.ocr_result.ocr_succeeded,
        "ocr_error": res.ocr_result.error_message,
    }
    st.session_state[_STATE_IMAGE_BYTES] = res.preprocessed.original_bytes
    st.session_state[_STATE_IMAGE_NAME] = res.preprocessed.source_filename
    st.session_state[_STATE_IMAGE_SHA] = res.preprocessed.original_sha256
    st.session_state[_STATE_EXTRACTION_META] = meta
    st.session_state[_STATE_OCR_ROWS] = ocr_rows
    st.session_state[_STATE_SHAPE_ROWS] = shape_rows
    st.session_state[_STATE_UNMAPPED_CONNS] = unmapped_rows
    st.session_state[_STATE_PROCESS_GRAPH] = res.canonical_graph
    val_res = (
        validate_process_graph(res.canonical_graph)
        if res.canonical_graph is not None
        else res.validation_result
    )
    st.session_state[_STATE_VALIDATION] = val_res
    if project_name and not st.session_state.get(_STATE_PROJECT_NAME):
        st.session_state[_STATE_PROJECT_NAME] = project_name
    return res.canonical_graph, val_res, meta


def load_opened_project_into_session(opened: Any) -> None:
    """Populate Streamlit workspace session state cleanly from a reopened ProjectStore record."""
    meta = opened.extraction_metadata or {}
    st.session_state[_STATE_PROJECT_ID] = opened.summary.project_id
    st.session_state[_STATE_PROJECT_NAME] = opened.summary.name
    st.session_state[_STATE_PROJECT_DESC] = opened.summary.description or ""
    st.session_state[_STATE_REVISION_NUM] = opened.revision.revision_number
    st.session_state[_STATE_IMAGE_BYTES] = opened.original_image_bytes
    st.session_state[_STATE_IMAGE_NAME] = opened.summary.original_image_filename
    st.session_state[_STATE_IMAGE_SHA] = opened.summary.original_image_sha256
    st.session_state[_STATE_EXTRACTION_META] = meta
    st.session_state[_STATE_OCR_ROWS] = list(meta.get("ocr_rows", []))
    st.session_state[_STATE_SHAPE_ROWS] = list(meta.get("shape_rows", []))
    st.session_state[_STATE_UNMAPPED_CONNS] = list(meta.get("unmapped_connectors", []))
    st.session_state[_STATE_PROCESS_GRAPH] = opened.process_graph
    st.session_state[_STATE_VALIDATION] = opened.validation_result


def render_process_diagram_workspace(
    *,
    current_username: str,
    project_store: Optional[ProjectStore] = None,
) -> None:
    """Render the interactive image-based flowchart workspace separated from empirical VSM."""
    try:
        store = project_store or ProjectStore()
    except OSError as err:
        st.warning(f"📂 Local project storage is unavailable in this environment: {err}")
        return

    st.subheader("📐 Process Flowchart Studio & Local Projects")
    st.caption(
        "Milestone 1 Specification Pipeline (Strictly Isolated from Empirical VSM Logs): "
        "Create Project → Upload PNG/JPG Flowchart → Offline OCR & Geometry Extraction → "
        "Human Review & Repair → Structural Validation → Save & Reopen Revisions."
    )

    notice = st.session_state.pop(_STATE_LAST_NOTICE, None)
    if notice:
        st.success(notice)

    # ------------------------------------------------------------------
    # 1. Project Selection / Creation Bar
    # ------------------------------------------------------------------
    existing_projects = store.list_projects()
    col_new, col_open = st.columns(2)

    with col_new:
        with st.container(border=True):
            st.markdown("#### 🆕 Create or Start Project")
            proj_name_in = st.text_input(
                "Project Name",
                value=st.session_state.get(_STATE_PROJECT_NAME, "Demo Flowchart Project"),
                key="spec_new_project_name",
            )
            proj_desc_in = st.text_input(
                "Project Description (Optional)",
                value=st.session_state.get(_STATE_PROJECT_DESC, ""),
                key="spec_new_project_desc",
            )
            if st.button("✨ Start Blank Project Draft", key="spec_btn_new_project", width="stretch"):
                clean_n = (proj_name_in or "").strip() or "Untitled Flowchart Project"
                st.session_state.pop(_STATE_PROJECT_ID, None)
                st.session_state[_STATE_PROJECT_NAME] = clean_n
                st.session_state[_STATE_PROJECT_DESC] = (proj_desc_in or "").strip()
                st.session_state.pop(_STATE_REVISION_NUM, None)
                st.session_state.pop(_STATE_PROCESS_GRAPH, None)
                st.session_state.pop(_STATE_VALIDATION, None)
                st.session_state.pop(_STATE_IMAGE_BYTES, None)
                st.session_state[_STATE_LAST_NOTICE] = f"Started new project workspace: '{clean_n}'. Upload a PNG/JPG diagram below."
                st.rerun()

    with col_open:
        with st.container(border=True):
            st.markdown("#### 📂 Reopen Saved Project")
            if existing_projects:
                proj_labels = {
                    p.project_id: (
                        f"{p.name} (Rev {p.current_revision} • "
                        f"{'Confirmed' if p.latest_is_confirmed else 'Valid Draft' if p.latest_is_valid else 'Needs Fix'})"
                    )
                    for p in existing_projects
                }
                selected_pid = st.selectbox(
                    "Saved Local Projects",
                    options=[p.project_id for p in existing_projects],
                    format_func=lambda pid: proj_labels.get(pid, pid),
                    key="spec_open_project_select",
                )
                revisions_for_sel = store.list_revisions(selected_pid)
                rev_choices = [r.revision_number for r in revisions_for_sel]
                chosen_rev = st.selectbox(
                    "Revision to Load",
                    options=rev_choices,
                    format_func=lambda rn: next(
                        (
                            f"Rev {r.revision_number} — {r.change_note} "
                            f"({'Confirmed' if r.is_human_confirmed else 'Valid' if r.is_structurally_valid else 'Invalid'})"
                            for r in revisions_for_sel
                            if r.revision_number == rn
                        ),
                        f"Rev {rn}",
                    ),
                    key="spec_open_revision_select",
                )
                if st.button("📂 Open Selected Project", key="spec_btn_open_project", width="stretch"):
                    try:
                        opened = store.open_project(selected_pid, revision_number=chosen_rev)
                        load_opened_project_into_session(opened)
                        st.session_state[_STATE_LAST_NOTICE] = (
                            f"✅ Reopened '{opened.summary.name}' (Revision {opened.revision.revision_number})."
                        )
                        st.rerun()
                    except ProjectPersistenceError as err:
                        st.error(f"❌ Failed to open project: {err}")
            else:
                st.info("No saved projects yet in local store. Extract a flowchart and click Save below.")

    active_pid = st.session_state.get(_STATE_PROJECT_ID)
    active_pname = st.session_state.get(_STATE_PROJECT_NAME) or (proj_name_in.strip() if proj_name_in else "Untitled Flowchart")
    active_rev = st.session_state.get(_STATE_REVISION_NUM)
    if active_pid:
        st.info(
            f"📌 **Active Saved Project:** `{active_pname}` (`{active_pid}`) • **Loaded Revision:** `Rev {active_rev}`"
        )

    st.markdown("---")

    # ------------------------------------------------------------------
    # 2. Image Upload, Sample Flowchart, & Offline Extraction
    # ------------------------------------------------------------------
    st.markdown("#### 🖼️ 1. Upload & Extract Flowchart Image (Offline)")
    col_up, col_sample = st.columns([3, 1])
    with col_up:
        uploaded_img = st.file_uploader(
            "Upload Flowchart Diagram (PNG, JPG, JPEG)",
            type=["png", "jpg", "jpeg"],
            help="Images are processed strictly offline on this computer using OpenCV + RapidOCR.",
            key="spec_flowchart_uploader",
        )
    with col_sample:
        st.markdown("&nbsp;", unsafe_allow_html=True)
        if _SAMPLE_FLOWCHART_REL.is_file():
            if st.button("🧪 Load Sample Flowchart", key="spec_btn_load_sample_img", width="stretch"):
                try:
                    sample_bytes = _SAMPLE_FLOWCHART_REL.read_bytes()
                    res = ImageToSpecificationAdapter().process_image_bytes(
                        sample_bytes,
                        _SAMPLE_FLOWCHART_REL.name,
                        graph_name=active_pname,
                    )
                    st.session_state.pop(_STATE_PROJECT_ID, None)
                    st.session_state.pop(_STATE_REVISION_NUM, None)
                    _pipeline_result_to_session(res, project_name=active_pname or "Sample CNC Flowchart")
                    st.session_state[_STATE_LAST_NOTICE] = (
                        f"✅ Extracted sample diagram '{_SAMPLE_FLOWCHART_REL.name}' offline. "
                        "Inspect uncertain elements, repair or confirm below, then save."
                    )
                    st.rerun()
                except ImageInputError as err:
                    st.error(f"❌ Sample image error: {err}")

    if uploaded_img is not None:
        up_bytes = uploaded_img.getvalue()
        up_name = uploaded_img.name
        if st.button("🔍 Run Offline OCR & Shape Extraction", type="primary", key="spec_btn_run_extraction", width="stretch"):
            try:
                with st.spinner("Running local preprocessing, RapidOCR, OpenCV shape/arrow extraction, and canonical graph reconstruction..."):
                    res = ImageToSpecificationAdapter().process_image_bytes(
                        up_bytes,
                        up_name,
                        graph_name=active_pname or up_name,
                    )
                st.session_state[_STATE_PROJECT_NAME] = (proj_name_in or "").strip() or up_name
                _pipeline_result_to_session(res, project_name=st.session_state[_STATE_PROJECT_NAME])
                st.session_state[_STATE_LAST_NOTICE] = (
                    f"✅ Offline extraction finished for '{up_name}'. All items start as Draft until human review."
                )
                st.rerun()
            except ImageInputError as err:
                st.error(f"❌ Invalid image upload: {err}")

    active_graph: Optional[ProcessGraph] = st.session_state.get(_STATE_PROCESS_GRAPH)
    active_img_bytes: Optional[bytes] = st.session_state.get(_STATE_IMAGE_BYTES)
    active_meta: Dict[str, Any] = st.session_state.get(_STATE_EXTRACTION_META, {})

    if not active_img_bytes:
        st.info("👆 Upload a PNG/JPG flowchart above, load the sample diagram, or open an existing saved project.")
        return

    # ------------------------------------------------------------------
    # 3. Side-by-Side Image Evidence & Detection Tables
    # ------------------------------------------------------------------
    st.markdown("#### 🔬 2. Source Image vs. Extracted Candidates")
    col_orig, col_overlay = st.columns(2)
    with col_orig:
        st.markdown("**Original Preserved Image**")
        st.image(active_img_bytes, caption=f"{st.session_state.get(_STATE_IMAGE_NAME, 'flowchart')} (Original)")
    with col_overlay:
        st.markdown("**Overlay (Amber=Draft, Red=Ambiguous, Blue=Corrected, Green=Confirmed)**")
        overlay_bytes = build_annotated_overlay_png(
            active_img_bytes,
            graph=active_graph,
            ocr_rows=st.session_state.get(_STATE_OCR_ROWS, []),
        )
        if overlay_bytes:
            st.image(overlay_bytes, caption="Detected Regions & Review State Overlay")

    exp_ocr, exp_geom = st.columns(2)
    with exp_ocr:
        with st.expander("🔤 OCR Extracted Text Regions", expanded=False):
            ocr_rows = st.session_state.get(_STATE_OCR_ROWS, [])
            if ocr_rows:
                clean_ocr = [
                    {k: v for k, v in r.items() if k not in ("bbox_original_xyxy", "uncertain")}
                    for r in ocr_rows
                ]
                st.dataframe(pd.DataFrame(clean_ocr), width="stretch", hide_index=True)
            else:
                st.info("No OCR text regions detected.")

    with exp_geom:
        with st.expander("🔷 Detected Shapes & Connectors", expanded=False):
            shape_rows = st.session_state.get(_STATE_SHAPE_ROWS, [])
            if shape_rows:
                st.dataframe(pd.DataFrame(shape_rows), width="stretch", hide_index=True)
            else:
                st.info("No geometric elements recorded.")
            unmapped_rows = st.session_state.get(_STATE_UNMAPPED_CONNS, [])
            if unmapped_rows:
                st.warning("⚠️ Unmapped / Ambiguous Connectors (Require Manual Review)")
                st.dataframe(pd.DataFrame(unmapped_rows), width="stretch", hide_index=True)

    if active_graph is None:
        st.error("❌ Canonical ProcessGraph could not be initialized from extraction. Check warnings or upload a clearer diagram.")
        for msg in active_meta.get("extraction_warnings", []):
            st.warning(msg)
        return

    # ------------------------------------------------------------------
    # 4. Graph Review Status, Validation Diagnostics, & Human Repair
    # ------------------------------------------------------------------
    st.markdown("---")
    st.markdown("#### ✏️ 3. Review, Correct & Validate Reconstructed Process Graph")

    val_result: ValidationResult = validate_process_graph(active_graph)
    st.session_state[_STATE_VALIDATION] = val_result
    review_summary = summarize_graph_review_state(active_graph)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Auto-Extracted (Draft)", review_summary["draft"])
    m2.metric("Ambiguous / Low Conf", review_summary["uncertain"])
    m3.metric("User-Corrected", review_summary["corrected"])
    m4.metric("User-Confirmed", review_summary["confirmed"])
    m5.metric(
        "Graph Status",
        "✅ Confirmed"
        if review_summary["is_human_confirmed"]
        else ("🟢 Valid Draft" if val_result.is_valid else "🔴 Validation Errors"),
    )

    if not review_summary["is_human_confirmed"]:
        st.warning(
            "🟡 This reconstructed graph is currently an unconfirmed draft. Review flagged ambiguities, "
            "correct any errors, verify validation passes, and confirm before relying on it."
        )
    else:
        st.success("✅ Graph is structurally valid and explicitly confirmed by human review.")

    if val_result.issues:
        with st.expander(
            f"🛡️ Structural Validation Report ({val_result.error_count} error(s), {val_result.warning_count} warning(s))",
            expanded=not val_result.is_valid,
        ):
            for vi in val_result.issues:
                if vi.severity.value == "ERROR":
                    st.error(f"**[{vi.issue_code.value}]** {vi.message}")
                elif vi.severity.value == "WARNING":
                    st.warning(f"**[{vi.issue_code.value}]** {vi.message}")
                else:
                    st.info(f"**[{vi.issue_code.value}]** {vi.message}")
    else:
        st.success("🛡️ Structural graph validation passed with 0 errors and 0 warnings.")

    # Display Nodes & Edges Tables
    t_nodes, t_edges = st.columns(2)
    with t_nodes:
        st.markdown("**Process Nodes**")
        node_table = [
            {
                "Node ID": nid,
                "Name": n.name,
                "Node Type": n.node_type.value,
                "Review Status": _format_status_badge(
                    str(n.metadata.get("review_status", ReviewStatus.DRAFT_EXTRACTION.value)),
                    is_uncertain=bool(n.metadata.get("is_uncertain")),
                ),
                "Notes": "; ".join(n.metadata.get("review_reasons", []))[:120],
            }
            for nid, n in active_graph.nodes.items()
        ]
        st.dataframe(pd.DataFrame(node_table), width="stretch", hide_index=True)

    with t_edges:
        st.markdown("**Directed Edges (Sequence Flows)**")
        edge_table = [
            {
                "Edge ID": e.edge_id,
                "From": e.source_node_id,
                "To": e.target_node_id,
                "Condition": e.condition_label or "-",
                "Feedback?": "Yes" if e.is_feedback_loop else "No",
                "Review Status": _format_status_badge(
                    str(e.metadata.get("review_status", ReviewStatus.DRAFT_EXTRACTION.value)),
                    is_uncertain=bool(e.metadata.get("is_uncertain")),
                ),
            }
            for e in active_graph.edges
        ]
        if edge_table:
            st.dataframe(pd.DataFrame(edge_table), width="stretch", hide_index=True)
        else:
            st.info("No directed edges currently exist in this graph. Add edges below.")

    # Interactive Editing Panels
    edit_col_node, edit_col_edge = st.columns(2)
    all_node_ids = list(active_graph.nodes.keys())
    all_node_types = [nt.value for nt in NodeType]

    with edit_col_node:
        with st.expander("🛠️ Edit / Add / Remove Nodes", expanded=True):
            if all_node_ids:
                sel_nid = st.selectbox(
                    "Select Node to Edit",
                    options=all_node_ids,
                    format_func=lambda nid: f"{nid}: {active_graph.nodes[nid].name} ({active_graph.nodes[nid].node_type.value})",
                    key="spec_edit_node_select",
                )
                curr_node = active_graph.nodes[sel_nid]
                if st.session_state.get("spec_edit_node_last_sel") != sel_nid:
                    st.session_state["spec_edit_node_last_sel"] = sel_nid
                    st.session_state["spec_edit_node_name"] = curr_node.name
                    st.session_state["spec_edit_node_type"] = curr_node.node_type.value
                new_n_name = st.text_input(
                    "Activity / Node Name",
                    value=curr_node.name,
                    key="spec_edit_node_name",
                )
                type_idx = all_node_types.index(curr_node.node_type.value)
                new_n_type_str = st.selectbox(
                    "Node Type",
                    options=all_node_types,
                    index=type_idx,
                    key="spec_edit_node_type",
                )
                b_upd, b_rem = st.columns(2)
                with b_upd:
                    if st.button("✏️ Apply Node Changes", key="spec_btn_apply_node_edit", width="stretch"):
                        try:
                            updated_g = rename_graph_node(
                                active_graph, sel_nid, new_n_name, reviewer=current_username
                            )
                            updated_g = change_graph_node_type(
                                updated_g, sel_nid, NodeType(new_n_type_str), reviewer=current_username
                            )
                            st.session_state[_STATE_PROCESS_GRAPH] = updated_g
                            st.session_state[_STATE_LAST_NOTICE] = f"✏️ Updated node '{sel_nid}' ({new_n_name})."
                            st.rerun()
                        except (ValueError, KeyError) as err:
                            st.error(f"❌ {err}")
                with b_rem:
                    if st.button("🗑️ Remove Selected Node", key="spec_btn_remove_node", width="stretch"):
                        if len(active_graph.nodes) <= 1:
                            st.error("Cannot remove the last remaining node.")
                        else:
                            updated_g = remove_graph_node(active_graph, sel_nid, reviewer=current_username)
                            st.session_state[_STATE_PROCESS_GRAPH] = updated_g
                            st.session_state[_STATE_LAST_NOTICE] = f"🗑️ Removed node '{sel_nid}' and incident edges."
                            st.rerun()

            st.markdown("---")
            st.markdown("**Add Missing Node**")
            add_nid_default = f"MAN_N_{len(all_node_ids) + 1:03d}"
            add_nid = st.text_input("New Node ID", value=add_nid_default, key="spec_add_node_id")
            add_nname = st.text_input("New Node Name", placeholder="e.g. Packaging / End", key="spec_add_node_name")
            add_ntype_str = st.selectbox("New Node Type", options=all_node_types, key="spec_add_node_type")
            if st.button("➕ Add Node", key="spec_btn_add_node", width="stretch"):
                try:
                    updated_g = add_graph_node(
                        active_graph,
                        add_nid,
                        add_nname,
                        NodeType(add_ntype_str),
                        reviewer=current_username,
                    )
                    st.session_state[_STATE_PROCESS_GRAPH] = updated_g
                    st.session_state[_STATE_LAST_NOTICE] = f"➕ Added node '{add_nid}' ({add_nname})."
                    st.rerun()
                except ValueError as err:
                    st.error(f"❌ {err}")

    with edit_col_edge:
        with st.expander("🔗 Add / Update / Remove Connections", expanded=True):
            if len(all_node_ids) >= 2:
                st.markdown("**Add Missing Connection**")
                src_sel = st.selectbox(
                    "From Node",
                    options=all_node_ids,
                    format_func=lambda nid: f"{nid}: {active_graph.nodes[nid].name}",
                    key="spec_add_edge_source",
                )
                tgt_sel = st.selectbox(
                    "To Node",
                    options=all_node_ids,
                    index=min(1, len(all_node_ids) - 1),
                    format_func=lambda nid: f"{nid}: {active_graph.nodes[nid].name}",
                    key="spec_add_edge_target",
                )
                edge_cond = st.text_input("Branch / Condition Label (Optional)", key="spec_add_edge_cond")
                edge_fb = st.checkbox("Mark as Rework Feedback Loop", value=False, key="spec_add_edge_feedback")
                if st.button("➕ Add Connection", key="spec_btn_add_edge", width="stretch"):
                    try:
                        updated_g = add_graph_edge(
                            active_graph,
                            src_sel,
                            tgt_sel,
                            condition_label=edge_cond or None,
                            is_feedback_loop=edge_fb,
                            reviewer=current_username,
                        )
                        st.session_state[_STATE_PROCESS_GRAPH] = updated_g
                        st.session_state[_STATE_LAST_NOTICE] = f"➕ Connected '{src_sel}' → '{tgt_sel}'."
                        st.rerun()
                    except (ValueError, KeyError) as err:
                        st.error(f"❌ {err}")

            if active_graph.edges:
                st.markdown("---")
                st.markdown("**Edit / Remove Existing Edge**")
                edge_ids = [e.edge_id for e in active_graph.edges]
                sel_eid = st.selectbox(
                    "Select Edge",
                    options=edge_ids,
                    format_func=lambda eid: next(
                        (f"{e.edge_id}: {e.source_node_id} → {e.target_node_id}" for e in active_graph.edges if e.edge_id == eid),
                        eid,
                    ),
                    key="spec_edit_edge_select",
                )
                curr_edge = next(e for e in active_graph.edges if e.edge_id == sel_eid)
                if st.session_state.get("spec_edit_edge_last_sel") != sel_eid:
                    st.session_state["spec_edit_edge_last_sel"] = sel_eid
                    st.session_state["spec_edit_edge_cond"] = curr_edge.condition_label or ""
                    st.session_state["spec_edit_edge_feedback"] = curr_edge.is_feedback_loop
                upd_cond = st.text_input(
                    "Condition Label",
                    value=curr_edge.condition_label or "",
                    key="spec_edit_edge_cond",
                )
                upd_fb = st.checkbox(
                    "Feedback Loop",
                    value=curr_edge.is_feedback_loop,
                    key="spec_edit_edge_feedback",
                )
                be1, be2 = st.columns(2)
                with be1:
                    if st.button("✏️ Update Edge", key="spec_btn_update_edge", width="stretch"):
                        updated_g = update_graph_edge(
                            active_graph,
                            sel_eid,
                            condition_label=upd_cond,
                            is_feedback_loop=upd_fb,
                            reviewer=current_username,
                        )
                        st.session_state[_STATE_PROCESS_GRAPH] = updated_g
                        st.session_state[_STATE_LAST_NOTICE] = f"✏️ Updated edge '{sel_eid}'."
                        st.rerun()
                with be2:
                    if st.button("🗑️ Remove Edge", key="spec_btn_remove_edge", width="stretch"):
                        updated_g = remove_graph_edge(active_graph, sel_eid, reviewer=current_username)
                        st.session_state[_STATE_PROCESS_GRAPH] = updated_g
                        st.session_state[_STATE_LAST_NOTICE] = f"🗑️ Removed edge '{sel_eid}'."
                        st.rerun()

    # ------------------------------------------------------------------
    # 5. Confirm Verification & Persist Project Revision
    # ------------------------------------------------------------------
    st.markdown("---")
    st.markdown("#### 💾 4. Confirm Validation & Save Project Locally")

    save_note = st.text_input(
        "Revision Change Note",
        value="Reviewed and updated extracted process graph",
        key="spec_save_change_note",
    )

    col_act1, col_act2, col_act3 = st.columns(3)
    with col_act1:
        if st.button(
            "✅ Confirm Verified Graph",
            key="spec_btn_confirm_graph",
            disabled=not val_result.is_valid,
            width="stretch",
        ):
            try:
                confirmed_g, _ = confirm_graph_review(active_graph, reviewer=current_username)
                st.session_state[_STATE_PROCESS_GRAPH] = confirmed_g
                st.session_state[_STATE_LAST_NOTICE] = "✅ Graph explicitly confirmed by human review."
                st.rerun()
            except ValueError as err:
                st.error(f"❌ {err}")

    with col_act2:
        if st.button("💾 Save Project Revision", type="primary", key="spec_btn_save_project", width="stretch"):
            try:
                if active_pid:
                    opened = store.save_revision(
                        active_pid,
                        process_graph=active_graph,
                        extraction_metadata=active_meta,
                        saved_by=current_username,
                        change_note=save_note,
                        rename_project_to=(proj_name_in or "").strip() or active_pname,
                    )
                else:
                    opened = store.create_project(
                        name=(proj_name_in or "").strip() or active_pname,
                        description=(proj_desc_in or "").strip() or None,
                        original_image_bytes=active_img_bytes,
                        original_image_filename=str(st.session_state.get(_STATE_IMAGE_NAME, "flowchart.png")),
                        process_graph=active_graph,
                        extraction_metadata=active_meta,
                        created_by=current_username,
                        change_note=save_note,
                    )
                load_opened_project_into_session(opened)
                st.session_state[_STATE_LAST_NOTICE] = (
                    f"💾 Saved project '{opened.summary.name}' ({opened.summary.project_id}) — Revision {opened.revision.revision_number}."
                )
                st.rerun()
            except ProjectPersistenceError as err:
                st.error(f"❌ Save failed safely (previous saved revision untouched): {err}")

    with col_act3:
        st.download_button(
            label="📥 Export Canonical ProcessGraph (JSON)",
            data=active_graph.to_json(indent=2).encode("utf-8"),
            file_name=f"{active_graph.graph_id}.json",
            mime="application/json",
            key="spec_download_graph_json",
            width="stretch",
        )

    if active_pid:
        revs = store.list_revisions(active_pid)
        if revs:
            with st.expander(f"📜 Revision History ({len(revs)} saved revision(s))", expanded=False):
                rev_df = pd.DataFrame(
                    [
                        {
                            "Revision": f"Rev {r.revision_number}",
                            "Saved At (UTC)": r.saved_at_utc,
                            "Saved By": r.saved_by or "-",
                            "Valid?": "Yes" if r.is_structurally_valid else "No",
                            "Confirmed?": "Yes" if r.is_human_confirmed else "No",
                            "Note": r.change_note,
                        }
                        for r in revs
                    ]
                )
                st.dataframe(rev_df, width="stretch", hide_index=True)
