"""XLSX process specification adapter for SE-AI-VSM.

Extracts structured Excel (XLSX) process data into an ExtractionBundle contract:
- Sheet selection with ambiguous sheet detection.
- Dual-table layout (Nodes and Edges worksheets).
- Single-table layout (one row per step with explicit predecessor/successor relationships).
- Formula detection, cached result verification, and macro/external link security checks.
- Empty worksheet and missing header detection.
- Non-silent retention of unsupported columns.
- Preserves worksheet name, row number, and column name in SourceLocation provenance.
"""

from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import openpyxl

from src.specification.enums import (
    ClassificationCategory,
    ContainerFormat,
    InputRepresentation,
    NodeType,
    SetupAllocationBasis,
)
from src.specification.ingestion.models import (
    AttributePresence,
    ExtractionBundle,
    IngestionIssue,
    IngestionIssueCode,
    IngestionSeverity,
    RawExtractedAttribute,
    RawExtractedEdge,
    RawExtractedNode,
)
from src.specification.ingestion.tabular_schema import (
    CanonicalColumn,
    build_edge_buffer_evidence_metadata,
    normalize_column_name,
    parse_boolean_field,
    parse_classification_field,
    parse_duration_field,
    parse_integer_field,
    parse_node_type_field,
    parse_probability_field,
    parse_relation_identifiers,
    parse_setup_allocation_field,
    parse_string_field,
    resolve_edge_buffer_attribute,
    validate_na_policy,
)
from src.specification.provenance import SourceLocation


class XlsxProcessAdapter:
    """Adapter converting structured process XLSX workbooks into an ExtractionBundle."""

    def __init__(self, parser_version: str = "1.0.0", na_policy: str = "unknown"):
        self.parser_name = "xlsx_process_adapter"
        self.parser_version = parser_version
        self.na_policy = validate_na_policy(na_policy)

    def parse(
        self,
        content: Union[bytes, io.BytesIO],
        filename: str = "process.xlsx",
        sheet_name: Optional[str] = None,
        edge_sheet: Optional[str] = None,
        layout: Optional[str] = None,
        na_policy: Optional[str] = None,
    ) -> ExtractionBundle:
        """Parse an XLSX workbook into an ExtractionBundle."""
        effective_na_policy = validate_na_policy(na_policy) if na_policy is not None else self.na_policy
        raw_bytes = content.getvalue() if isinstance(content, io.BytesIO) else content
        sha256_hash = hashlib.sha256(raw_bytes).hexdigest()
        issues: List[IngestionIssue] = []

        # 1. Load workbooks (both data_only=True and data_only=False)
        try:
            wb_data = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=False)
            wb_formula = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=False, read_only=False)
        except Exception as exc:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.BLOCKING,
                    code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                    message=f"Failed to open XLSX workbook '{filename}': {exc}",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, source_sha256=sha256_hash),
                )
            )
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.XLSX,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        # 2. Security checks (macros and external links)
        if getattr(wb_data, "vba_archive", None) is not None:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.SECURITY_VIOLATION,
                    message=f"Workbook '{filename}' contains macros/VBA code. Macro execution is disabled and ignored.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, source_sha256=sha256_hash),
                )
            )

        # 3. Sheet resolution
        target_node_sheet, target_edge_sheet, sheet_issues = self._resolve_worksheets(
            wb_data, filename, sha256_hash, sheet_name, edge_sheet
        )
        issues.extend(sheet_issues)
        if any(i.severity in (IngestionSeverity.BLOCKING, IngestionSeverity.ERROR) for i in sheet_issues):
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.XLSX,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        # 4. Extract data
        node_headers: List[str] = []
        edge_headers: List[str] = []
        if target_edge_sheet is not None:
            # Dual-table layout
            nodes, node_issues, node_headers = self._extract_nodes_from_sheet(
                wb_data[target_node_sheet], wb_formula[target_node_sheet], filename, sha256_hash, target_node_sheet
            )
            edges, edge_issues, edge_headers = self._extract_edges_from_sheet(
                wb_data[target_edge_sheet],
                wb_formula[target_edge_sheet],
                filename,
                sha256_hash,
                target_edge_sheet,
                na_policy=effective_na_policy,
            )
            issues.extend(node_issues)
            issues.extend(edge_issues)
        else:
            # Single sheet: could be single-table layout or node-only sheet
            ws_data = wb_data[target_node_sheet]
            ws_formula = wb_formula[target_node_sheet]
            nodes, edges, single_issues, sheet_headers = self._extract_from_single_sheet(
                ws_data,
                ws_formula,
                filename,
                sha256_hash,
                target_node_sheet,
                layout,
                na_policy=effective_na_policy,
            )
            node_headers = sheet_headers
            edge_headers = sheet_headers
            issues.extend(single_issues)

        return ExtractionBundle(
            source_file_name=filename,
            container_format=ContainerFormat.XLSX,
            input_representation=InputRepresentation.STRUCTURED_TABULAR,
            file_sha256=sha256_hash,
            raw_nodes=nodes,
            raw_edges=edges,
            issues=issues,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata={
                "node_sheet": target_node_sheet,
                "edge_sheet": target_edge_sheet,
                "available_sheets": wb_data.sheetnames,
                "node_headers": node_headers,
                "edge_headers": edge_headers,
                "na_policy": effective_na_policy,
            },
        )

    # =========================================================================
    # Worksheet Resolution & Ambiguity Detection
    # =========================================================================

    def _resolve_worksheets(
        self,
        wb: openpyxl.Workbook,
        filename: str,
        sha256_hash: str,
        explicit_sheet: Optional[str],
        explicit_edge_sheet: Optional[str],
    ) -> Tuple[Optional[str], Optional[str], List[IngestionIssue]]:
        issues: List[IngestionIssue] = []
        all_sheets = wb.sheetnames

        if explicit_sheet:
            if explicit_sheet not in all_sheets:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.BLOCKING,
                        code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                        message=f"Specified sheet '{explicit_sheet}' not found in '{filename}'. Available: {all_sheets}",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, source_sha256=sha256_hash),
                    )
                )
                return None, None, issues

            ws_explicit = wb[explicit_sheet]
            if getattr(ws_explicit, "sheet_state", "visible") != "visible":
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.INFO,
                        code=IngestionIssueCode.UNSUPPORTED_CONSTRUCT,
                        message=f"Worksheet '{explicit_sheet}' is marked as {getattr(ws_explicit, 'sheet_state', 'hidden')} in workbook '{filename}'; extracted per explicit user request.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=explicit_sheet, source_sha256=sha256_hash),
                    )
                )

            if explicit_edge_sheet:
                if explicit_edge_sheet not in all_sheets:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.BLOCKING,
                            code=IngestionIssueCode.MISSING_REQUIRED_FIELD,
                            message=f"Specified edge sheet '{explicit_edge_sheet}' not found in '{filename}'. Available: {all_sheets}",
                            location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, source_sha256=sha256_hash),
                        )
                    )
                    return None, None, issues

                ws_edge = wb[explicit_edge_sheet]
                if getattr(ws_edge, "sheet_state", "visible") != "visible":
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.INFO,
                            code=IngestionIssueCode.UNSUPPORTED_CONSTRUCT,
                            message=f"Worksheet '{explicit_edge_sheet}' is marked as {getattr(ws_edge, 'sheet_state', 'hidden')} in workbook '{filename}'; extracted per explicit user request.",
                            location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=explicit_edge_sheet, source_sha256=sha256_hash),
                        )
                    )
                return explicit_sheet, explicit_edge_sheet, issues

            return explicit_sheet, None, issues

        # No explicit sheet provided: check plausible sheets (visible only)
        non_empty_sheets: List[str] = []
        for s in all_sheets:
            ws = wb[s]
            # Inspect ONLY visible worksheets for automatic selection
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue

            if ws.max_row and ws.max_row > 1 and ws.max_column and ws.max_column >= 1:
                # Check if at least one cell has data
                has_data = any(ws.cell(r, c).value is not None for r in range(1, min(ws.max_row + 1, 5)) for c in range(1, min(ws.max_column + 1, 5)))
                if has_data:
                    non_empty_sheets.append(s)

        if not non_empty_sheets:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"Workbook '{filename}' contains no non-empty worksheets.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, source_sha256=sha256_hash),
                )
            )
            return None, None, issues

        if len(non_empty_sheets) == 1:
            return non_empty_sheets[0], None, issues

        # Check for dual-table sheet naming convention
        node_candidates = [s for s in non_empty_sheets if re.search(r"\b(nodes?|operations?|steps?|tasks?)\b", s, re.I)]
        edge_candidates = [s for s in non_empty_sheets if re.search(r"\b(edges?|links?|flows?|transitions?)\b", s, re.I)]

        if len(node_candidates) == 1 and len(edge_candidates) == 1 and node_candidates[0] != edge_candidates[0]:
            return node_candidates[0], edge_candidates[0], issues

        # Multiple plausible worksheets exist without explicit selection
        issues.append(
            IngestionIssue(
                severity=IngestionSeverity.BLOCKING,
                code=IngestionIssueCode.AMBIGUOUS_FORMAT,
                message=(
                    f"Multiple plausible worksheets detected in '{filename}': {non_empty_sheets}. "
                    "Please specify 'sheet_name' explicitly rather than relying on silent selection."
                ),
                location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, source_sha256=sha256_hash),
            )
        )
        return None, None, issues

    # =========================================================================
    # Sheet Table Extraction
    # =========================================================================

    def _extract_from_single_sheet(
        self,
        ws_data: Any,
        ws_formula: Any,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
        layout: Optional[str],
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedNode], List[RawExtractedEdge], List[IngestionIssue], List[str]]:
        issues: List[IngestionIssue] = []
        rows_data, rows_formula, read_issues = self._read_sheet_grid(ws_data, ws_formula, filename, sha256_hash, sheet_name)
        issues.extend(read_issues)

        if not rows_data:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"Worksheet '{sheet_name}' in '{filename}' contains no data.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, source_sha256=sha256_hash),
                )
            )
            return [], [], issues, []

        headers = [str(c or "").strip() for c in rows_data[0]]
        data_rows_data = rows_data[1:]
        data_rows_formula = rows_formula[1:]

        if not data_rows_data:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"Worksheet '{sheet_name}' in '{filename}' contains headers but 0 data rows.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=1, source_sha256=sha256_hash),
                )
            )
            return [], [], issues, headers

        col_map, header_issues = self._map_headers(headers, filename, sha256_hash, sheet_name)
        issues.extend(header_issues)
        if any(i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING) for i in header_issues):
            return [], [], issues, headers

        is_single_table = (
            CanonicalColumn.PREDECESSOR in col_map
            or CanonicalColumn.SUCCESSOR in col_map
        )
        is_edge_table = (
            CanonicalColumn.SOURCE_NODE_ID in col_map
            and CanonicalColumn.TARGET_NODE_ID in col_map
            and CanonicalColumn.NODE_ID not in col_map
        )

        if layout == "single_table" or is_single_table:
            nodes, edges, extract_issues = self._parse_single_table_grid(
                data_rows_data,
                data_rows_formula,
                col_map,
                headers,
                filename,
                sha256_hash,
                sheet_name,
                na_policy=na_policy,
            )
            issues.extend(extract_issues)
            return nodes, edges, issues, headers
        elif is_edge_table:
            edges, extract_issues = self._parse_edge_table_grid(
                data_rows_data,
                data_rows_formula,
                col_map,
                headers,
                filename,
                sha256_hash,
                sheet_name,
                na_policy=na_policy,
            )
            issues.extend(extract_issues)
            return [], edges, issues, headers
        else:
            nodes, extract_issues = self._parse_node_table_grid(
                data_rows_data, data_rows_formula, col_map, headers, filename, sha256_hash, sheet_name
            )
            issues.extend(extract_issues)
            if layout != "nodes_only":
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.WARNING,
                        code=IngestionIssueCode.UNCONNECTED_FLOW,
                        message=(
                            f"Worksheet '{sheet_name}' contains node declarations but no predecessor/successor columns. "
                            "Relationships cannot be inferred from row order. Pair with an edge worksheet."
                        ),
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, source_sha256=sha256_hash),
                    )
                )
            return nodes, [], issues, headers

    def _extract_nodes_from_sheet(
        self,
        ws_data: Any,
        ws_formula: Any,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
    ) -> Tuple[List[RawExtractedNode], List[IngestionIssue], List[str]]:
        issues: List[IngestionIssue] = []
        rows_data, rows_formula, read_issues = self._read_sheet_grid(ws_data, ws_formula, filename, sha256_hash, sheet_name)
        issues.extend(read_issues)
        if not rows_data:
            return [], issues, []

        if len(rows_data) <= 1:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"Nodes worksheet '{sheet_name}' in '{filename}' contains headers but 0 data rows.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=1, source_sha256=sha256_hash),
                )
            )
            return [], issues, [str(c or "").strip() for c in rows_data[0]]

        headers = [str(c or "").strip() for c in rows_data[0]]
        col_map, header_issues = self._map_headers(headers, filename, sha256_hash, sheet_name)
        issues.extend(header_issues)

        nodes, extract_issues = self._parse_node_table_grid(
            rows_data[1:], rows_formula[1:], col_map, headers, filename, sha256_hash, sheet_name
        )
        issues.extend(extract_issues)
        return nodes, issues, headers

    def _extract_edges_from_sheet(
        self,
        ws_data: Any,
        ws_formula: Any,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedEdge], List[IngestionIssue], List[str]]:
        issues: List[IngestionIssue] = []
        rows_data, rows_formula, read_issues = self._read_sheet_grid(ws_data, ws_formula, filename, sha256_hash, sheet_name)
        issues.extend(read_issues)
        if not rows_data:
            return [], issues, []

        if len(rows_data) <= 1:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"Edges worksheet '{sheet_name}' in '{filename}' contains headers but 0 data rows.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=1, source_sha256=sha256_hash),
                )
            )
            return [], issues, [str(c or "").strip() for c in rows_data[0]]

        headers = [str(c or "").strip() for c in rows_data[0]]
        col_map, header_issues = self._map_headers(headers, filename, sha256_hash, sheet_name)
        issues.extend(header_issues)

        edges, extract_issues = self._parse_edge_table_grid(
            rows_data[1:], rows_formula[1:], col_map, headers, filename, sha256_hash, sheet_name, na_policy=na_policy
        )
        issues.extend(extract_issues)
        return edges, issues, headers

    # =========================================================================
    # Grid Readers & Formula Integrity
    # =========================================================================

    def _read_sheet_grid(
        self,
        ws_data: Any,
        ws_formula: Any,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
    ) -> Tuple[List[List[Any]], List[List[Any]], List[IngestionIssue]]:
        issues: List[IngestionIssue] = []
        rows_data: List[List[Any]] = []
        rows_formula: List[List[Any]] = []

        max_r = ws_data.max_row or 0
        max_c = ws_data.max_column or 0
        if max_r == 0 or max_c == 0:
            return [], [], issues

        # Check for hidden rows/columns
        hidden_rows = [
            r_idx for r_idx in range(1, max_r + 1)
            if r_idx in ws_data.row_dimensions and ws_data.row_dimensions[r_idx].hidden
        ]
        hidden_cols = [
            col_letter for col_letter, dim in ws_data.column_dimensions.items()
            if dim.hidden
        ]

        if hidden_rows:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.UNSUPPORTED_CONSTRUCT,
                    message=f"Worksheet '{sheet_name}' contains {len(hidden_rows)} hidden row(s) (indices: {hidden_rows[:5]}{'...' if len(hidden_rows) > 5 else ''}); extracted per standard tabular policy.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, source_sha256=sha256_hash),
                )
            )

        if hidden_cols:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.UNSUPPORTED_CONSTRUCT,
                    message=f"Worksheet '{sheet_name}' contains hidden column(s) ({', '.join(hidden_cols[:5])}); extracted per standard tabular policy.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, source_sha256=sha256_hash),
                )
            )

        for r_idx in range(1, max_r + 1):
            r_data = [ws_data.cell(r_idx, c_idx).value for c_idx in range(1, max_c + 1)]
            r_formula = [ws_formula.cell(r_idx, c_idx).value for c_idx in range(1, max_c + 1)]

            # Check for non-empty row
            if not any(v is not None and str(v).strip() != "" for v in r_data) and not any(
                v is not None and str(v).strip() != "" for v in r_formula
            ):
                continue

            # Check formula cells for missing evaluated results or external links
            for c_idx, (d_val, f_val) in enumerate(zip(r_data, r_formula), start=1):
                if isinstance(f_val, str) and f_val.startswith("="):
                    # Check external link
                    if "[" in f_val and "]" in f_val:
                        issues.append(
                            IngestionIssue(
                                severity=IngestionSeverity.WARNING,
                                code=IngestionIssueCode.SECURITY_VIOLATION,
                                message=f"Cell {ws_data.cell(r_idx, c_idx).coordinate} in sheet '{sheet_name}' references an external workbook link.",
                                location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=r_idx, source_sha256=sha256_hash),
                                raw_snippet=f_val,
                            )
                        )

                    # Check missing cached result or error result
                    if d_val is None or str(d_val).startswith("#"):
                        issues.append(
                            IngestionIssue(
                                severity=IngestionSeverity.ERROR,
                                code=IngestionIssueCode.UNSUPPORTED_CONSTRUCT,
                                message=f"Cell {ws_data.cell(r_idx, c_idx).coordinate} in sheet '{sheet_name}' contains formula '{f_val}' with missing or error cached result ('{d_val}').",
                                location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=r_idx, source_sha256=sha256_hash),
                                raw_snippet=f_val,
                            )
                        )

            rows_data.append(r_data)
            rows_formula.append(r_formula)

        return rows_data, rows_formula, issues

    def _map_headers(
        self,
        headers: List[str],
        filename: str,
        sha256_hash: str,
        sheet_name: str,
    ) -> Tuple[Dict[CanonicalColumn, int], List[IngestionIssue]]:
        issues: List[IngestionIssue] = []
        col_map: Dict[CanonicalColumn, int] = {}
        seen_headers: Dict[str, int] = {}
        unmapped_headers: List[str] = []

        for idx, raw_h in enumerate(headers):
            h_clean = str(raw_h or "").strip()
            if not h_clean:
                continue

            h_lower = h_clean.lower()
            if h_lower in seen_headers:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                        message=f"Duplicate column header '{h_clean}' at column indices {seen_headers[h_lower] + 1} and {idx + 1} in sheet '{sheet_name}'.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=1, column_name=h_clean, source_sha256=sha256_hash),
                    )
                )
                continue
            seen_headers[h_lower] = idx

            canon_col = normalize_column_name(h_clean)
            if canon_col:
                col_map[canon_col] = idx
            else:
                unmapped_headers.append(h_clean)

        if unmapped_headers:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.INFO,
                    code=IngestionIssueCode.UNSUPPORTED_CONSTRUCT,
                    message=f"Sheet '{sheet_name}' preserving {len(unmapped_headers)} unsupported extra column(s) in metadata: {', '.join(unmapped_headers)}.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.XLSX, sheet_name=sheet_name, row_number=1, source_sha256=sha256_hash),
                )
            )

        return col_map, issues

    # =========================================================================
    # Row Parsing Implementation
    # =========================================================================

    def _parse_node_table_grid(
        self,
        data_rows: List[List[Any]],
        formula_rows: List[List[Any]],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        filename: str,
        sha256_hash: str,
        sheet_name: str,
    ) -> Tuple[List[RawExtractedNode], List[IngestionIssue]]:
        nodes: List[RawExtractedNode] = []
        issues: List[IngestionIssue] = []
        seen_node_ids: Set[str] = set()

        for row_idx, row in enumerate(data_rows, start=2):
            node, row_issues = self._extract_node_from_row(row, col_map, headers, row_idx, filename, sha256_hash, sheet_name)
            issues.extend(row_issues)

            if node.node_id:
                if node.node_id in seen_node_ids:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.DUPLICATE_NODE_ID,
                            message=f"Duplicate node ID '{node.node_id}' in row {row_idx} of sheet '{sheet_name}'.",
                            location=node.location,
                            entity_id=node.node_id,
                        )
                    )
                seen_node_ids.add(node.node_id)

            nodes.append(node)

        return nodes, issues

    def _parse_edge_table_grid(
        self,
        data_rows: List[List[Any]],
        formula_rows: List[List[Any]],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        filename: str,
        sha256_hash: str,
        sheet_name: str,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedEdge], List[IngestionIssue]]:
        edges: List[RawExtractedEdge] = []
        issues: List[IngestionIssue] = []
        seen_edge_ids: Set[str] = set()

        for row_idx, row in enumerate(data_rows, start=2):
            edge, row_issues = self._extract_edge_from_row(
                row, col_map, headers, row_idx, filename, sha256_hash, sheet_name, na_policy=na_policy
            )
            issues.extend(row_issues)

            if edge.edge_id:
                if edge.edge_id in seen_edge_ids:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.DUPLICATE_EDGE_ID,
                            message=f"Duplicate edge ID '{edge.edge_id}' in row {row_idx} of sheet '{sheet_name}'.",
                            location=edge.location,
                            entity_id=edge.edge_id,
                        )
                    )
                seen_edge_ids.add(edge.edge_id)

            edges.append(edge)

        return edges, issues

    def _parse_single_table_grid(
        self,
        data_rows: List[List[Any]],
        formula_rows: List[List[Any]],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        filename: str,
        sha256_hash: str,
        sheet_name: str,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedNode], List[RawExtractedEdge], List[IngestionIssue]]:
        nodes: List[RawExtractedNode] = []
        edges: List[RawExtractedEdge] = []
        issues: List[IngestionIssue] = []
        seen_node_ids: Set[str] = set()
        seen_edges: Set[Tuple[str, str]] = set()

        for row_idx, row in enumerate(data_rows, start=2):
            node, node_issues = self._extract_node_from_row(row, col_map, headers, row_idx, filename, sha256_hash, sheet_name)
            issues.extend(node_issues)

            if node.node_id:
                if node.node_id in seen_node_ids:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.DUPLICATE_NODE_ID,
                            message=f"Duplicate node ID '{node.node_id}' in row {row_idx} of sheet '{sheet_name}'.",
                            location=node.location,
                            entity_id=node.node_id,
                        )
                    )
                seen_node_ids.add(node.node_id)

            nodes.append(node)

            node_id_ref = node.node_id or f"row_{row_idx}"
            row_edges, edge_issues = self._extract_single_table_edges(
                row, col_map, node_id_ref, row_idx, filename, sha256_hash, sheet_name, headers=headers, na_policy=na_policy
            )
            issues.extend(edge_issues)

            for e in row_edges:
                edge_key = (e.source_node_id or "", e.target_node_id or "")
                if edge_key not in seen_edges:
                    seen_edges.add(edge_key)
                    edges.append(e)

        return nodes, edges, issues

    def _extract_node_from_row(
        self,
        row: List[Any],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        row_idx: int,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
    ) -> Tuple[RawExtractedNode, List[IngestionIssue]]:
        issues: List[IngestionIssue] = []

        def get_val(col: CanonicalColumn) -> Any:
            if col in col_map and col_map[col] < len(row):
                return row[col_map[col]]
            return None

        def make_loc(col: CanonicalColumn) -> SourceLocation:
            col_name = headers[col_map[col]] if col in col_map and col_map[col] < len(headers) else col.value
            return SourceLocation(
                source_file_name=filename,
                source_format=ContainerFormat.XLSX,
                sheet_name=sheet_name,
                row_number=row_idx,
                column_name=col_name,
                source_sha256=sha256_hash,
            )

        raw_id = get_val(CanonicalColumn.NODE_ID)
        node_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None

        node_loc = SourceLocation(
            source_file_name=filename,
            source_format=ContainerFormat.XLSX,
            sheet_name=sheet_name,
            row_number=row_idx,
            column_name=headers[col_map[CanonicalColumn.NODE_ID]] if CanonicalColumn.NODE_ID in col_map else None,
            source_sha256=sha256_hash,
        )

        name_attr = parse_string_field(
            get_val(CanonicalColumn.NAME),
            location=make_loc(CanonicalColumn.NAME) if CanonicalColumn.NAME in col_map else None,
            field_name="name",
            entity_id=node_id,
        )

        node_type_attr = parse_node_type_field(
            get_val(CanonicalColumn.NODE_TYPE),
            location=make_loc(CanonicalColumn.NODE_TYPE) if CanonicalColumn.NODE_TYPE in col_map else None,
            issues=issues,
            entity_id=node_id,
        )

        cycle_time_attr = parse_duration_field(
            get_val(CanonicalColumn.CYCLE_TIME),
            unit_val=get_val(CanonicalColumn.CYCLE_TIME_UNIT),
            location=make_loc(CanonicalColumn.CYCLE_TIME) if CanonicalColumn.CYCLE_TIME in col_map else None,
            issues=issues,
            field_name="cycle_time",
            entity_id=node_id,
        )

        setup_time_attr = parse_duration_field(
            get_val(CanonicalColumn.SETUP_TIME),
            unit_val=get_val(CanonicalColumn.SETUP_TIME_UNIT),
            location=make_loc(CanonicalColumn.SETUP_TIME) if CanonicalColumn.SETUP_TIME in col_map else None,
            issues=issues,
            field_name="setup_time",
            entity_id=node_id,
        )

        setup_alloc_attr = parse_setup_allocation_field(
            get_val(CanonicalColumn.SETUP_ALLOCATION_BASIS),
            location=make_loc(CanonicalColumn.SETUP_ALLOCATION_BASIS) if CanonicalColumn.SETUP_ALLOCATION_BASIS in col_map else None,
            issues=issues,
            entity_id=node_id,
        )

        queue_time_attr = parse_duration_field(
            get_val(CanonicalColumn.QUEUE_TIME),
            unit_val=get_val(CanonicalColumn.QUEUE_TIME_UNIT),
            location=make_loc(CanonicalColumn.QUEUE_TIME) if CanonicalColumn.QUEUE_TIME in col_map else None,
            issues=issues,
            field_name="queue_time",
            entity_id=node_id,
        )

        transport_time_attr = parse_duration_field(
            get_val(CanonicalColumn.TRANSPORT_TIME),
            unit_val=get_val(CanonicalColumn.TRANSPORT_TIME_UNIT),
            location=make_loc(CanonicalColumn.TRANSPORT_TIME) if CanonicalColumn.TRANSPORT_TIME in col_map else None,
            issues=issues,
            field_name="transport_time",
            entity_id=node_id,
        )

        buffer_time_attr = parse_duration_field(
            get_val(CanonicalColumn.BUFFER_TIME),
            unit_val=get_val(CanonicalColumn.BUFFER_TIME_UNIT),
            location=make_loc(CanonicalColumn.BUFFER_TIME) if CanonicalColumn.BUFFER_TIME in col_map else None,
            issues=issues,
            field_name="buffer_time",
            entity_id=node_id,
        )

        classification_attr = parse_classification_field(
            get_val(CanonicalColumn.CLASSIFICATION),
            location=make_loc(CanonicalColumn.CLASSIFICATION) if CanonicalColumn.CLASSIFICATION in col_map else None,
            issues=issues,
            entity_id=node_id,
        )

        operator_count_attr = parse_integer_field(
            get_val(CanonicalColumn.OPERATOR_COUNT),
            location=make_loc(CanonicalColumn.OPERATOR_COUNT) if CanonicalColumn.OPERATOR_COUNT in col_map else None,
            issues=issues,
            field_name="operator_count",
            entity_id=node_id,
        )

        machine_id_attr = parse_string_field(
            get_val(CanonicalColumn.MACHINE_ID),
            location=make_loc(CanonicalColumn.MACHINE_ID) if CanonicalColumn.MACHINE_ID in col_map else None,
            field_name="machine_id",
            entity_id=node_id,
        )
        work_center_attr = parse_string_field(
            get_val(CanonicalColumn.WORK_CENTER),
            location=make_loc(CanonicalColumn.WORK_CENTER) if CanonicalColumn.WORK_CENTER in col_map else None,
            field_name="work_center",
            entity_id=node_id,
        )
        department_attr = parse_string_field(
            get_val(CanonicalColumn.DEPARTMENT),
            location=make_loc(CanonicalColumn.DEPARTMENT) if CanonicalColumn.DEPARTMENT in col_map else None,
            field_name="department",
            entity_id=node_id,
        )
        operator_role_attr = parse_string_field(
            get_val(CanonicalColumn.OPERATOR_ROLE),
            location=make_loc(CanonicalColumn.OPERATOR_ROLE) if CanonicalColumn.OPERATOR_ROLE in col_map else None,
            field_name="operator_role",
            entity_id=node_id,
        )

        desc_raw = get_val(CanonicalColumn.DESCRIPTION)
        desc = str(desc_raw).strip() if desc_raw is not None and str(desc_raw).strip() else None

        extra_metadata: Dict[str, Any] = {}
        for c_idx, raw_val in enumerate(row):
            if c_idx < len(headers):
                h = headers[c_idx]
                if normalize_column_name(h) is None and raw_val is not None and str(raw_val).strip() != "":
                    extra_metadata[h] = raw_val

        node = RawExtractedNode(
            node_id=node_id,
            node_type=node_type_attr,
            name=name_attr,
            description=desc,
            cycle_time=cycle_time_attr,
            setup_time=setup_time_attr,
            setup_allocation_basis=setup_alloc_attr,
            queue_time=queue_time_attr,
            transport_time=transport_time_attr,
            buffer_time=buffer_time_attr,
            classification=classification_attr,
            operator_count=operator_count_attr,
            machine_id=machine_id_attr,
            work_center=work_center_attr,
            department=department_attr,
            operator_role=operator_role_attr,
            location=node_loc,
            metadata=extra_metadata,
        )
        return node, issues

    def _extract_edge_from_row(
        self,
        row: List[Any],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        row_idx: int,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
        na_policy: str = "unknown",
    ) -> Tuple[RawExtractedEdge, List[IngestionIssue]]:
        issues: List[IngestionIssue] = []

        def get_val(col: CanonicalColumn) -> Any:
            if col in col_map and col_map[col] < len(row):
                return row[col_map[col]]
            return None

        def make_loc(col: CanonicalColumn) -> SourceLocation:
            col_name = headers[col_map[col]] if col in col_map and col_map[col] < len(headers) else col.value
            return SourceLocation(
                source_file_name=filename,
                source_format=ContainerFormat.XLSX,
                sheet_name=sheet_name,
                row_number=row_idx,
                column_name=col_name,
                source_sha256=sha256_hash,
            )

        raw_id = get_val(CanonicalColumn.EDGE_ID)
        edge_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None

        edge_loc = SourceLocation(
            source_file_name=filename,
            source_format=ContainerFormat.XLSX,
            sheet_name=sheet_name,
            row_number=row_idx,
            column_name=headers[col_map[CanonicalColumn.EDGE_ID]] if CanonicalColumn.EDGE_ID in col_map else None,
            source_sha256=sha256_hash,
        )

        src_raw = get_val(CanonicalColumn.SOURCE_NODE_ID)
        src = str(src_raw).strip() if src_raw is not None and str(src_raw).strip() else None

        tgt_raw = get_val(CanonicalColumn.TARGET_NODE_ID)
        tgt = str(tgt_raw).strip() if tgt_raw is not None and str(tgt_raw).strip() else None

        route_prob_attr = parse_probability_field(
            get_val(CanonicalColumn.ROUTE_SELECTION_PROBABILITY),
            location=make_loc(CanonicalColumn.ROUTE_SELECTION_PROBABILITY) if CanonicalColumn.ROUTE_SELECTION_PROBABILITY in col_map else None,
            issues=issues,
            field_name="route_selection_probability",
            entity_id=edge_id,
        )

        fail_prob_attr = parse_probability_field(
            get_val(CanonicalColumn.PROCESS_FAILURE_PROBABILITY),
            location=make_loc(CanonicalColumn.PROCESS_FAILURE_PROBABILITY) if CanonicalColumn.PROCESS_FAILURE_PROBABILITY in col_map else None,
            issues=issues,
            field_name="process_failure_probability",
            entity_id=edge_id,
        )

        # Buffer time resolution with alias support and dual-column conflict detection
        has_edge_bt = CanonicalColumn.EDGE_BUFFER_TIME in col_map
        has_node_bt = CanonicalColumn.BUFFER_TIME in col_map
        has_edge_unit = CanonicalColumn.EDGE_BUFFER_TIME_UNIT in col_map
        has_node_unit = CanonicalColumn.BUFFER_TIME_UNIT in col_map

        buffer_time_attr = resolve_edge_buffer_attribute(
            val_edge_bt=get_val(CanonicalColumn.EDGE_BUFFER_TIME),
            val_node_bt=get_val(CanonicalColumn.BUFFER_TIME),
            unit_edge_bt=get_val(CanonicalColumn.EDGE_BUFFER_TIME_UNIT),
            unit_node_bt=get_val(CanonicalColumn.BUFFER_TIME_UNIT),
            has_edge_bt_col=has_edge_bt,
            has_node_bt_col=has_node_bt,
            has_edge_unit_col=has_edge_unit,
            has_node_unit_col=has_node_unit,
            loc_edge_bt=make_loc(CanonicalColumn.EDGE_BUFFER_TIME) if has_edge_bt else None,
            loc_node_bt=make_loc(CanonicalColumn.BUFFER_TIME) if has_node_bt else None,
            loc_edge_unit=make_loc(CanonicalColumn.EDGE_BUFFER_TIME_UNIT) if has_edge_unit else None,
            loc_node_unit=make_loc(CanonicalColumn.BUFFER_TIME_UNIT) if has_node_unit else None,
            issues=issues,
            row_idx=row_idx,
            entity_id=edge_id,
            na_policy=na_policy,
        )
        orig_buffer_header = (
            headers[col_map[CanonicalColumn.EDGE_BUFFER_TIME]]
            if has_edge_bt and col_map[CanonicalColumn.EDGE_BUFFER_TIME] < len(headers)
            else (
                headers[col_map[CanonicalColumn.BUFFER_TIME]]
                if has_node_bt and col_map[CanonicalColumn.BUFFER_TIME] < len(headers)
                else None
            )
        )

        batch_size_attr = parse_integer_field(
            get_val(CanonicalColumn.TRANSFER_BATCH_SIZE),
            location=make_loc(CanonicalColumn.TRANSFER_BATCH_SIZE) if CanonicalColumn.TRANSFER_BATCH_SIZE in col_map else None,
            issues=issues,
            field_name="transfer_batch_size",
            entity_id=edge_id,
        )

        feedback_val = get_val(CanonicalColumn.IS_FEEDBACK_LOOP)
        feedback_attr = parse_boolean_field(
            feedback_val,
            location=edge_loc,
            issues=issues,
            field_name="is_feedback_loop",
            entity_id=edge_id,
        )
        is_feedback = feedback_attr.parsed_value if feedback_attr.presence == AttributePresence.PROVIDED else None

        cond_raw = get_val(CanonicalColumn.CONDITION_LABEL)
        cond = str(cond_raw).strip() if cond_raw is not None and str(cond_raw).strip() else None

        extra_metadata: Dict[str, Any] = build_edge_buffer_evidence_metadata(
            buffer_attr=buffer_time_attr,
            has_buffer_column=(has_edge_bt or has_node_bt),
            original_header=orig_buffer_header,
            na_policy=na_policy,
        )
        for c_idx, raw_val in enumerate(row):
            if c_idx < len(headers):
                h = headers[c_idx]
                if normalize_column_name(h) is None and raw_val is not None and str(raw_val).strip() != "":
                    extra_metadata[h] = raw_val

        if feedback_attr.presence == AttributePresence.AMBIGUOUS:
            extra_metadata["is_feedback_loop_ambiguous"] = True
            extra_metadata["ambiguous_feedback"] = True
            if feedback_attr.ambiguity_candidates:
                extra_metadata["feedback_loop_candidates"] = list(feedback_attr.ambiguity_candidates)

        edge = RawExtractedEdge(
            edge_id=edge_id,
            source_node_id=src,
            target_node_id=tgt,
            condition_label=cond,
            route_selection_probability=route_prob_attr,
            process_failure_probability=fail_prob_attr,
            buffer_time=buffer_time_attr,
            transfer_batch_size=batch_size_attr,
            is_feedback_loop=is_feedback,
            feedback_loop=feedback_attr,
            location=edge_loc,
            metadata=extra_metadata,
        )
        return edge, issues

    def _extract_single_table_edges(
        self,
        row: List[Any],
        col_map: Dict[CanonicalColumn, int],
        current_node_id: str,
        row_idx: int,
        filename: str,
        sha256_hash: str,
        sheet_name: str,
        headers: Optional[List[str]] = None,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedEdge], List[IngestionIssue]]:
        edges: List[RawExtractedEdge] = []
        issues: List[IngestionIssue] = []

        def get_val(col: CanonicalColumn) -> Any:
            if col in col_map and col_map[col] < len(row):
                return row[col_map[col]]
            return None

        def make_col_loc(col: CanonicalColumn) -> Optional[SourceLocation]:
            if col not in col_map:
                return None
            idx = col_map[col]
            col_name = headers[idx] if headers and idx < len(headers) else col.value
            return SourceLocation(
                source_file_name=filename,
                source_format=ContainerFormat.XLSX,
                sheet_name=sheet_name,
                row_number=row_idx,
                column_name=col_name,
                source_sha256=sha256_hash,
            )

        edge_loc = SourceLocation(
            source_file_name=filename,
            source_format=ContainerFormat.XLSX,
            sheet_name=sheet_name,
            row_number=row_idx,
            source_sha256=sha256_hash,
        )

        route_prob_attr = parse_probability_field(get_val(CanonicalColumn.ROUTE_SELECTION_PROBABILITY), location=edge_loc, issues=issues, field_name="route_selection_probability", entity_id=current_node_id)
        fail_prob_attr = parse_probability_field(get_val(CanonicalColumn.PROCESS_FAILURE_PROBABILITY), location=edge_loc, issues=issues, field_name="process_failure_probability", entity_id=current_node_id)

        has_edge_bt = CanonicalColumn.EDGE_BUFFER_TIME in col_map
        orig_buffer_header = (
            headers[col_map[CanonicalColumn.EDGE_BUFFER_TIME]]
            if has_edge_bt and headers and col_map[CanonicalColumn.EDGE_BUFFER_TIME] < len(headers)
            else None
        )
        buffer_time_attr = parse_duration_field(
            get_val(CanonicalColumn.EDGE_BUFFER_TIME),
            unit_val=get_val(CanonicalColumn.EDGE_BUFFER_TIME_UNIT),
            location=make_col_loc(CanonicalColumn.EDGE_BUFFER_TIME),
            issues=issues,
            field_name="buffer_time",
            entity_id=current_node_id,
            has_column=has_edge_bt,
            na_policy=na_policy,
        )
        batch_size_attr = parse_integer_field(get_val(CanonicalColumn.TRANSFER_BATCH_SIZE), location=edge_loc, issues=issues, field_name="transfer_batch_size", entity_id=current_node_id)
        feedback_val = get_val(CanonicalColumn.IS_FEEDBACK_LOOP)
        feedback_attr = parse_boolean_field(
            feedback_val,
            location=edge_loc,
            issues=issues,
            field_name="is_feedback_loop",
            entity_id=current_node_id,
        )

        # Predecessors
        pred_val = get_val(CanonicalColumn.PREDECESSOR)
        preds = parse_relation_identifiers(pred_val) if pred_val is not None else []

        # Successors
        succ_val = get_val(CanonicalColumn.SUCCESSOR)
        succs = parse_relation_identifiers(succ_val) if succ_val is not None else []

        total_relationships = len(preds) + len(succs)
        has_specified_attributes = (
            (route_prob_attr.presence != AttributePresence.MISSING)
            or (fail_prob_attr.presence != AttributePresence.MISSING)
            or (buffer_time_attr.presence != AttributePresence.MISSING)
            or (batch_size_attr.presence != AttributePresence.MISSING)
            or (feedback_attr.presence != AttributePresence.MISSING)
        )

        if total_relationships > 1 and has_specified_attributes:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=(
                        f"Row {row_idx} in sheet '{sheet_name}' for '{current_node_id}' defines multiple relationships ({total_relationships}) "
                        "with row-level edge attribute(s). Attributes cannot be unambiguously assigned to specific edges; "
                        "attributes marked AMBIGUOUS."
                    ),
                    location=edge_loc,
                    entity_id=current_node_id,
                )
            )
            route_val_raw = get_val(CanonicalColumn.ROUTE_SELECTION_PROBABILITY)
            final_route_prob = (
                RawExtractedAttribute.ambiguous(candidates=[str(route_val_raw).strip()] if route_val_raw is not None else ["ambiguous"], raw_text=str(route_val_raw).strip() if route_val_raw is not None else None, location=edge_loc)
                if route_prob_attr.presence != AttributePresence.MISSING
                else RawExtractedAttribute.missing()
            )
            fail_val_raw = get_val(CanonicalColumn.PROCESS_FAILURE_PROBABILITY)
            final_fail_prob = (
                RawExtractedAttribute.ambiguous(candidates=[str(fail_val_raw).strip()] if fail_val_raw is not None else ["ambiguous"], raw_text=str(fail_val_raw).strip() if fail_val_raw is not None else None, location=edge_loc)
                if fail_prob_attr.presence != AttributePresence.MISSING
                else RawExtractedAttribute.missing()
            )
            bt_val_raw = get_val(CanonicalColumn.EDGE_BUFFER_TIME)
            bt_str_clean = str(bt_val_raw).strip() if bt_val_raw is not None else ""
            final_buffer_time = (
                RawExtractedAttribute.ambiguous(
                    candidates=[bt_str_clean],
                    raw_text=bt_str_clean,
                    location=make_col_loc(CanonicalColumn.EDGE_BUFFER_TIME) or edge_loc,
                    notes="multi_relationship_broadcast",
                )
                if bt_str_clean != ""
                else buffer_time_attr
            )
            batch_val_raw = get_val(CanonicalColumn.TRANSFER_BATCH_SIZE)
            final_batch_size = (
                RawExtractedAttribute.ambiguous(candidates=[str(batch_val_raw).strip()] if batch_val_raw is not None else ["ambiguous"], raw_text=str(batch_val_raw).strip() if batch_val_raw is not None else None, location=edge_loc)
                if batch_size_attr.presence != AttributePresence.MISSING
                else RawExtractedAttribute.missing()
            )
            if feedback_attr.presence != AttributePresence.MISSING:
                final_feedback = None
                raw_fb_str = str(feedback_attr.raw_value if feedback_attr.raw_value is not None else feedback_val).strip()
                final_feedback_attr = (
                    feedback_attr if feedback_attr.presence == AttributePresence.AMBIGUOUS else
                    RawExtractedAttribute[bool].ambiguous(
                        candidates=[raw_fb_str],
                        raw_text=raw_fb_str,
                        location=edge_loc,
                    )
                )
            else:
                final_feedback = None
                final_feedback_attr = RawExtractedAttribute[bool].missing()
        else:
            final_route_prob = route_prob_attr
            final_fail_prob = fail_prob_attr
            final_buffer_time = buffer_time_attr
            final_batch_size = batch_size_attr
            final_feedback_attr = feedback_attr
            final_feedback = feedback_attr.parsed_value if feedback_attr.presence == AttributePresence.PROVIDED else None

        edge_metadata: Dict[str, Any] = build_edge_buffer_evidence_metadata(
            buffer_attr=final_buffer_time,
            has_buffer_column=has_edge_bt,
            original_header=orig_buffer_header,
            na_policy=na_policy,
        )
        if final_feedback_attr.presence == AttributePresence.AMBIGUOUS:
            edge_metadata["is_feedback_loop_ambiguous"] = True
            edge_metadata["ambiguous_feedback"] = True
            if final_feedback_attr.ambiguity_candidates:
                edge_metadata["feedback_loop_candidates"] = list(final_feedback_attr.ambiguity_candidates)

        for p_id in preds:
            edges.append(
                RawExtractedEdge(
                    edge_id=None,
                    source_node_id=p_id,
                    target_node_id=current_node_id,
                    route_selection_probability=final_route_prob,
                    process_failure_probability=final_fail_prob,
                    buffer_time=final_buffer_time,
                    transfer_batch_size=final_batch_size,
                    is_feedback_loop=final_feedback,
                    feedback_loop=final_feedback_attr,
                    location=edge_loc,
                    metadata=edge_metadata.copy(),
                )
            )

        for s_id in succs:
            edges.append(
                RawExtractedEdge(
                    edge_id=None,
                    source_node_id=current_node_id,
                    target_node_id=s_id,
                    route_selection_probability=final_route_prob,
                    process_failure_probability=final_fail_prob,
                    buffer_time=final_buffer_time,
                    transfer_batch_size=final_batch_size,
                    is_feedback_loop=final_feedback,
                    feedback_loop=final_feedback_attr,
                    location=edge_loc,
                    metadata=edge_metadata.copy(),
                )
            )

        return edges, issues
