"""CSV process specification adapter for SE-AI-VSM.

Extracts structured CSV process data into an ExtractionBundle contract:
- Supports UTF-8 and UTF-8 with BOM (utf-8-sig).
- Unambiguous delimiter detection (comma, semicolon, tab, pipe).
- Dual-table layout (separate node and edge tables).
- Single-table layout (row-per-step with explicit predecessor/successor relationships).
- Header validation, duplicate header detection, malformed row detection.
- Non-silent retention of unsupported columns.
- Epistemic preservation (PROVIDED, MISSING, UNKNOWN, AMBIGUOUS).
- Zero-fabrication discipline (no invented edges from row order, no defaulted timings).
"""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union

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


class CsvProcessAdapter:
    """Adapter converting structured process CSV streams into an ExtractionBundle."""

    def __init__(self, parser_version: str = "1.0.0", na_policy: str = "unknown"):
        self.parser_name = "csv_process_adapter"
        self.parser_version = parser_version
        self.na_policy = validate_na_policy(na_policy)

    def parse(
        self,
        content: Union[str, bytes],
        filename: str = "process.csv",
        delimiter: Optional[str] = None,
        layout: Optional[str] = None,
        na_policy: Optional[str] = None,
    ) -> ExtractionBundle:
        """Parse a single CSV file (either single-table layout or dual-table nodes table)."""
        effective_na_policy = validate_na_policy(na_policy) if na_policy is not None else self.na_policy
        text, sha256_hash, issues = self._decode_content(content, filename)
        if issues and any(i.severity == IngestionSeverity.BLOCKING for i in issues):
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.CSV,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        rows, delim, delim_issues = self._read_csv_rows(text, filename, delimiter)
        issues.extend(delim_issues)
        if any(i.severity == IngestionSeverity.BLOCKING for i in issues):
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.CSV,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        if not rows:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"CSV file '{filename}' contains no data.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, source_sha256=sha256_hash),
                )
            )
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.CSV,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        headers = rows[0]
        data_rows = rows[1:]

        if not data_rows:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.ERROR,
                    code=IngestionIssueCode.PAYLOAD_EMPTY,
                    message=f"CSV file '{filename}' contains headers but 0 data rows.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=1, source_sha256=sha256_hash),
                )
            )
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.CSV,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        # Validate headers
        col_map, header_issues = self._map_and_validate_headers(headers, filename, sha256_hash)
        issues.extend(header_issues)
        if any(i.severity in (IngestionSeverity.ERROR, IngestionSeverity.BLOCKING) for i in header_issues):
            return ExtractionBundle(
                source_file_name=filename,
                container_format=ContainerFormat.CSV,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                file_sha256=sha256_hash,
                issues=issues,
                parser_name=self.parser_name,
                parser_version=self.parser_version,
            )

        # Determine table layout
        is_edge_table = (
            CanonicalColumn.SOURCE_NODE_ID in col_map
            and CanonicalColumn.TARGET_NODE_ID in col_map
            and CanonicalColumn.NODE_ID not in col_map
        )
        is_single_table = (
            CanonicalColumn.PREDECESSOR in col_map
            or CanonicalColumn.SUCCESSOR in col_map
        )

        if layout == "single_table" or is_single_table:
            nodes, edges, row_issues = self._parse_single_table(
                data_rows, col_map, headers, filename, sha256_hash, na_policy=effective_na_policy
            )
            issues.extend(row_issues)
        elif is_edge_table:
            # Standalone edge table parsed with 0 nodes
            edges, row_issues = self._parse_edges_table(
                data_rows, col_map, headers, filename, sha256_hash, na_policy=effective_na_policy
            )
            nodes = []
            issues.extend(row_issues)
        else:
            # Dual-table node table
            nodes, row_issues = self._parse_nodes_table(data_rows, col_map, headers, filename, sha256_hash)
            edges = []
            issues.extend(row_issues)

            # Check if this single file has no relationships and caller expected a complete graph
            if not is_edge_table and not is_single_table and layout != "nodes_only":
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.WARNING,
                        code=IngestionIssueCode.UNCONNECTED_FLOW,
                        message=(
                            f"CSV file '{filename}' contains node declarations but no predecessor/successor columns. "
                            "Relationships cannot be inferred from row order. Pair with an edge table using parse_dual_table()."
                        ),
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, source_sha256=sha256_hash),
                    )
                )

        return ExtractionBundle(
            source_file_name=filename,
            container_format=ContainerFormat.CSV,
            input_representation=InputRepresentation.STRUCTURED_TABULAR,
            file_sha256=sha256_hash,
            raw_nodes=nodes,
            raw_edges=edges,
            issues=issues,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata={
                "headers": list(headers),
                "na_policy": effective_na_policy,
            },
        )

    def parse_dual_table(
        self,
        nodes_content: Union[str, bytes],
        edges_content: Union[str, bytes],
        nodes_filename: str = "nodes.csv",
        edges_filename: str = "edges.csv",
        delimiter: Optional[str] = None,
        na_policy: Optional[str] = None,
    ) -> ExtractionBundle:
        """Parse separate nodes and edges CSV tables into a unified ExtractionBundle."""
        effective_na_policy = validate_na_policy(na_policy) if na_policy is not None else self.na_policy
        bundle_nodes = self.parse(
            nodes_content, filename=nodes_filename, delimiter=delimiter, layout="nodes_only", na_policy=effective_na_policy
        )
        bundle_edges = self.parse(
            edges_content, filename=edges_filename, delimiter=delimiter, layout="edges_only", na_policy=effective_na_policy
        )

        combined_issues = list(bundle_nodes.issues)
        combined_issues.extend(bundle_edges.issues)

        # Primary hash based on combined inputs
        primary_hash = bundle_nodes.file_sha256 or bundle_edges.file_sha256

        return ExtractionBundle(
            source_file_name=f"{nodes_filename} + {edges_filename}",
            container_format=ContainerFormat.CSV,
            input_representation=InputRepresentation.STRUCTURED_TABULAR,
            file_sha256=primary_hash,
            raw_nodes=bundle_nodes.raw_nodes,
            raw_edges=bundle_edges.raw_edges,
            issues=combined_issues,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            metadata={
                "nodes_file": nodes_filename,
                "edges_file": edges_filename,
                "nodes_sha256": bundle_nodes.file_sha256,
                "edges_sha256": bundle_edges.file_sha256,
                "node_headers": bundle_nodes.metadata.get("headers", []),
                "edge_headers": bundle_edges.metadata.get("headers", []),
                "na_policy": effective_na_policy,
            },
        )

    # =========================================================================
    # Internal Decoding and Delimiter Detection
    # =========================================================================

    def _decode_content(
        self,
        content: Union[str, bytes],
        filename: str,
    ) -> Tuple[str, str, List[IngestionIssue]]:
        issues: List[IngestionIssue] = []
        if isinstance(content, str):
            raw_bytes = content.encode("utf-8")
            text = content
        else:
            raw_bytes = content
            # Check UTF-8 BOM vs standard UTF-8
            if raw_bytes.startswith(b"\xef\xbb\xbf"):
                try:
                    text = raw_bytes.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.BLOCKING,
                            code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                            message=f"Failed to decode CSV '{filename}' with UTF-8-BOM: {exc}",
                        )
                    )
                    return "", "", issues
            else:
                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.BLOCKING,
                            code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                            message=f"Failed to decode CSV '{filename}' as UTF-8: {exc}",
                        )
                    )
                    return "", "", issues

        sha256_hash = hashlib.sha256(raw_bytes).hexdigest()
        return text, sha256_hash, issues

    def _read_csv_rows(
        self,
        text: str,
        filename: str,
        explicit_delimiter: Optional[str],
    ) -> Tuple[List[List[str]], str, List[IngestionIssue]]:
        issues: List[IngestionIssue] = []
        if not text.strip():
            return [], ",", issues

        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return [], ",", issues

        # Delimiter resolution
        if explicit_delimiter:
            delim = explicit_delimiter
        else:
            delim, delim_err = self._detect_delimiter(lines[:20])
            if delim_err:
                if not delim:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.BLOCKING,
                            code=IngestionIssueCode.AMBIGUOUS_FORMAT,
                            message=(
                                f"Ambiguous delimiter detection for '{filename}': {delim_err}. Extraction halted. "
                                "Please supply an explicit delimiter parameter (e.g., delimiter=',') to proceed."
                            ),
                            location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV),
                        )
                    )
                    return [], ",", issues
                else:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.INFO,
                            code=IngestionIssueCode.AMBIGUOUS_FORMAT,
                            message=f"Delimiter detection note for '{filename}': {delim_err}. Defaulted to '{delim}'.",
                            location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV),
                        )
                    )

        reader = csv.reader(io.StringIO(text), delimiter=delim)
        rows: List[List[str]] = []
        try:
            for r_idx, row in enumerate(reader, start=1):
                if not any(cell.strip() for cell in row):
                    continue
                rows.append([cell.strip() for cell in row])
        except csv.Error as exc:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.BLOCKING,
                    code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                    message=f"CSV syntax error reading '{filename}': {exc}",
                )
            )
            return [], delim, issues

        return rows, delim, issues

    def _detect_delimiter(self, sample_lines: List[str]) -> Tuple[str, Optional[str]]:
        """Sniff delimiter strictly without ambiguity among comma, semicolon, tab, pipe."""
        candidates = [",", ";", "\t", "|"]
        first_line = sample_lines[0] if sample_lines else ""

        # Count frequencies in first line
        counts = {c: first_line.count(c) for c in candidates}
        positive_counts = {c: cnt for c, cnt in counts.items() if cnt > 0}

        if len(positive_counts) == 1:
            return next(iter(positive_counts)), None

        if not positive_counts:
            return ",", "No standard delimiter found in header line"

        # If comma is present and has most counts, verify consistency across lines
        sorted_candidates = sorted(positive_counts.items(), key=lambda x: x[1], reverse=True)
        top_cand, top_cnt = sorted_candidates[0]
        second_cand, second_cnt = sorted_candidates[1]

        if top_cnt == second_cnt:
            # Ambiguous equal-frequency tie between top candidates
            return "", f"Equal-frequency delimiter tie between '{top_cand}' and '{second_cand}' ({top_cnt} occurrences each)"

        return top_cand, None

    # =========================================================================
    # Header Mapping & Row Validation
    # =========================================================================

    def _map_and_validate_headers(
        self,
        headers: List[str],
        filename: str,
        sha256_hash: str,
    ) -> Tuple[Dict[CanonicalColumn, int], List[IngestionIssue]]:
        issues: List[IngestionIssue] = []
        col_map: Dict[CanonicalColumn, int] = {}
        seen_headers: Dict[str, int] = {}
        unmapped_headers: List[str] = []

        for idx, raw_h in enumerate(headers):
            h_clean = raw_h.strip()
            if not h_clean:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                        message=f"Empty column header at column index {idx + 1} in '{filename}'.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=1, column_name=f"col_{idx+1}", source_sha256=sha256_hash),
                    )
                )
                continue

            h_lower = h_clean.lower()
            if h_lower in seen_headers:
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                        message=f"Duplicate column header '{h_clean}' detected at column indices {seen_headers[h_lower] + 1} and {idx + 1} in '{filename}'.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=1, column_name=h_clean, source_sha256=sha256_hash),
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
                    message=f"Preserving {len(unmapped_headers)} unsupported/extra column(s) in metadata: {', '.join(unmapped_headers)}.",
                    location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=1, source_sha256=sha256_hash),
                )
            )

        return col_map, issues

    # =========================================================================
    # Layout Parsers
    # =========================================================================

    def _parse_nodes_table(
        self,
        rows: List[List[str]],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        filename: str,
        sha256_hash: str,
    ) -> Tuple[List[RawExtractedNode], List[IngestionIssue]]:
        nodes: List[RawExtractedNode] = []
        issues: List[IngestionIssue] = []
        seen_node_ids: Set[str] = set()

        for row_idx, row in enumerate(rows, start=2):  # 1-indexed, header is row 1
            if len(row) != len(headers):
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                        message=f"Row {row_idx} in '{filename}' has {len(row)} columns; expected {len(headers)}.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=row_idx, source_sha256=sha256_hash),
                    )
                )
                continue

            node, row_issues = self._extract_node_from_row(row, col_map, headers, row_idx, filename, sha256_hash)
            issues.extend(row_issues)

            if node.node_id:
                if node.node_id in seen_node_ids:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.DUPLICATE_NODE_ID,
                            message=f"Duplicate node ID '{node.node_id}' in row {row_idx} of '{filename}'.",
                            location=node.location,
                            entity_id=node.node_id,
                        )
                    )
                seen_node_ids.add(node.node_id)

            nodes.append(node)

        return nodes, issues

    def _parse_edges_table(
        self,
        rows: List[List[str]],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        filename: str,
        sha256_hash: str,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedEdge], List[IngestionIssue]]:
        edges: List[RawExtractedEdge] = []
        issues: List[IngestionIssue] = []
        seen_edge_ids: Set[str] = set()

        for row_idx, row in enumerate(rows, start=2):
            if len(row) != len(headers):
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                        message=f"Row {row_idx} in '{filename}' has {len(row)} columns; expected {len(headers)}.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=row_idx, source_sha256=sha256_hash),
                    )
                )
                continue

            edge, row_issues = self._extract_edge_from_row(
                row, col_map, headers, row_idx, filename, sha256_hash, na_policy=na_policy
            )
            issues.extend(row_issues)

            if edge.edge_id:
                if edge.edge_id in seen_edge_ids:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.DUPLICATE_EDGE_ID,
                            message=f"Duplicate edge ID '{edge.edge_id}' in row {row_idx} of '{filename}'.",
                            location=edge.location,
                            entity_id=edge.edge_id,
                        )
                    )
                seen_edge_ids.add(edge.edge_id)

            edges.append(edge)

        return edges, issues

    def _parse_single_table(
        self,
        rows: List[List[str]],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        filename: str,
        sha256_hash: str,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedNode], List[RawExtractedEdge], List[IngestionIssue]]:
        nodes: List[RawExtractedNode] = []
        edges: List[RawExtractedEdge] = []
        issues: List[IngestionIssue] = []
        seen_node_ids: Set[str] = set()
        seen_edges: Set[Tuple[str, str]] = set()

        for row_idx, row in enumerate(rows, start=2):
            if len(row) != len(headers):
                issues.append(
                    IngestionIssue(
                        severity=IngestionSeverity.ERROR,
                        code=IngestionIssueCode.PARSER_SYNTAX_ERROR,
                        message=f"Row {row_idx} in '{filename}' has {len(row)} columns; expected {len(headers)}.",
                        location=SourceLocation(source_file_name=filename, source_format=ContainerFormat.CSV, row_number=row_idx, source_sha256=sha256_hash),
                    )
                )
                continue

            node, node_issues = self._extract_node_from_row(row, col_map, headers, row_idx, filename, sha256_hash)
            issues.extend(node_issues)

            if node.node_id:
                if node.node_id in seen_node_ids:
                    issues.append(
                        IngestionIssue(
                            severity=IngestionSeverity.ERROR,
                            code=IngestionIssueCode.DUPLICATE_NODE_ID,
                            message=f"Duplicate node ID '{node.node_id}' in row {row_idx} of '{filename}'.",
                            location=node.location,
                            entity_id=node.node_id,
                        )
                    )
                seen_node_ids.add(node.node_id)

            nodes.append(node)

            # Extract edges from predecessor and successor columns
            node_id_ref = node.node_id or f"row_{row_idx}"
            row_edges, edge_issues = self._extract_single_table_edges(
                row, col_map, node_id_ref, row_idx, filename, sha256_hash, headers=headers, na_policy=na_policy
            )
            issues.extend(edge_issues)

            for e in row_edges:
                edge_key = (e.source_node_id or "", e.target_node_id or "")
                if edge_key not in seen_edges:
                    seen_edges.add(edge_key)
                    edges.append(e)

        return nodes, edges, issues

    # =========================================================================
    # Row Level Extractor Helpers
    # =========================================================================

    def _extract_node_from_row(
        self,
        row: List[str],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        row_idx: int,
        filename: str,
        sha256_hash: str,
    ) -> Tuple[RawExtractedNode, List[IngestionIssue]]:
        issues: List[IngestionIssue] = []

        def get_val(col: CanonicalColumn) -> Optional[str]:
            if col in col_map and col_map[col] < len(row):
                return row[col_map[col]].strip()
            return None

        def make_loc(col: CanonicalColumn) -> SourceLocation:
            col_name = headers[col_map[col]] if col in col_map and col_map[col] < len(headers) else col.value
            return SourceLocation(
                source_file_name=filename,
                source_format=ContainerFormat.CSV,
                row_number=row_idx,
                line_number=row_idx,
                column_name=col_name,
                source_sha256=sha256_hash,
            )

        raw_id = get_val(CanonicalColumn.NODE_ID)
        node_id = raw_id if raw_id else None

        node_loc = SourceLocation(
            source_file_name=filename,
            source_format=ContainerFormat.CSV,
            row_number=row_idx,
            line_number=row_idx,
            column_name=headers[col_map[CanonicalColumn.NODE_ID]] if CanonicalColumn.NODE_ID in col_map else None,
            source_sha256=sha256_hash,
        )

        # Name
        name_val = get_val(CanonicalColumn.NAME)
        name_attr = parse_string_field(
            name_val,
            location=make_loc(CanonicalColumn.NAME) if CanonicalColumn.NAME in col_map else None,
            field_name="name",
            entity_id=node_id,
        )

        # Node type
        type_val = get_val(CanonicalColumn.NODE_TYPE)
        node_type_attr = parse_node_type_field(
            type_val,
            location=make_loc(CanonicalColumn.NODE_TYPE) if CanonicalColumn.NODE_TYPE in col_map else None,
            issues=issues,
            entity_id=node_id,
        )

        # Cycle time
        ct_val = get_val(CanonicalColumn.CYCLE_TIME)
        ct_unit = get_val(CanonicalColumn.CYCLE_TIME_UNIT)
        cycle_time_attr = parse_duration_field(
            ct_val,
            unit_val=ct_unit,
            location=make_loc(CanonicalColumn.CYCLE_TIME) if CanonicalColumn.CYCLE_TIME in col_map else None,
            issues=issues,
            field_name="cycle_time",
            entity_id=node_id,
        )

        # Setup time & allocation
        st_val = get_val(CanonicalColumn.SETUP_TIME)
        st_unit = get_val(CanonicalColumn.SETUP_TIME_UNIT)
        setup_time_attr = parse_duration_field(
            st_val,
            unit_val=st_unit,
            location=make_loc(CanonicalColumn.SETUP_TIME) if CanonicalColumn.SETUP_TIME in col_map else None,
            issues=issues,
            field_name="setup_time",
            entity_id=node_id,
        )

        alloc_val = get_val(CanonicalColumn.SETUP_ALLOCATION_BASIS)
        setup_alloc_attr = parse_setup_allocation_field(
            alloc_val,
            location=make_loc(CanonicalColumn.SETUP_ALLOCATION_BASIS) if CanonicalColumn.SETUP_ALLOCATION_BASIS in col_map else None,
            issues=issues,
            entity_id=node_id,
        )

        # Queue time
        qt_val = get_val(CanonicalColumn.QUEUE_TIME)
        qt_unit = get_val(CanonicalColumn.QUEUE_TIME_UNIT)
        queue_time_attr = parse_duration_field(
            qt_val,
            unit_val=qt_unit,
            location=make_loc(CanonicalColumn.QUEUE_TIME) if CanonicalColumn.QUEUE_TIME in col_map else None,
            issues=issues,
            field_name="queue_time",
            entity_id=node_id,
        )

        # Transport time
        tt_val = get_val(CanonicalColumn.TRANSPORT_TIME)
        tt_unit = get_val(CanonicalColumn.TRANSPORT_TIME_UNIT)
        transport_time_attr = parse_duration_field(
            tt_val,
            unit_val=tt_unit,
            location=make_loc(CanonicalColumn.TRANSPORT_TIME) if CanonicalColumn.TRANSPORT_TIME in col_map else None,
            issues=issues,
            field_name="transport_time",
            entity_id=node_id,
        )

        # Buffer time
        bt_val = get_val(CanonicalColumn.BUFFER_TIME)
        bt_unit = get_val(CanonicalColumn.BUFFER_TIME_UNIT)
        buffer_time_attr = parse_duration_field(
            bt_val,
            unit_val=bt_unit,
            location=make_loc(CanonicalColumn.BUFFER_TIME) if CanonicalColumn.BUFFER_TIME in col_map else None,
            issues=issues,
            field_name="buffer_time",
            entity_id=node_id,
        )

        # Classification
        class_val = get_val(CanonicalColumn.CLASSIFICATION)
        classification_attr = parse_classification_field(
            class_val,
            location=make_loc(CanonicalColumn.CLASSIFICATION) if CanonicalColumn.CLASSIFICATION in col_map else None,
            issues=issues,
            entity_id=node_id,
        )

        # Resources
        op_count_val = get_val(CanonicalColumn.OPERATOR_COUNT)
        operator_count_attr = parse_integer_field(
            op_count_val,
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

        desc = get_val(CanonicalColumn.DESCRIPTION)

        # Store unsupported extra columns in metadata
        extra_metadata: Dict[str, Any] = {}
        for c_idx, raw_val in enumerate(row):
            if c_idx < len(headers):
                h = headers[c_idx]
                if normalize_column_name(h) is None and raw_val:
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
        row: List[str],
        col_map: Dict[CanonicalColumn, int],
        headers: List[str],
        row_idx: int,
        filename: str,
        sha256_hash: str,
        na_policy: str = "unknown",
    ) -> Tuple[RawExtractedEdge, List[IngestionIssue]]:
        issues: List[IngestionIssue] = []

        def get_val(col: CanonicalColumn) -> Optional[str]:
            if col in col_map and col_map[col] < len(row):
                return row[col_map[col]].strip()
            return None

        def make_loc(col: CanonicalColumn) -> SourceLocation:
            col_name = headers[col_map[col]] if col in col_map and col_map[col] < len(headers) else col.value
            return SourceLocation(
                source_file_name=filename,
                source_format=ContainerFormat.CSV,
                row_number=row_idx,
                line_number=row_idx,
                column_name=col_name,
                source_sha256=sha256_hash,
            )

        raw_id = get_val(CanonicalColumn.EDGE_ID)
        edge_id = raw_id if raw_id else None

        edge_loc = SourceLocation(
            source_file_name=filename,
            source_format=ContainerFormat.CSV,
            row_number=row_idx,
            line_number=row_idx,
            column_name=headers[col_map[CanonicalColumn.EDGE_ID]] if CanonicalColumn.EDGE_ID in col_map else None,
            source_sha256=sha256_hash,
        )

        src = get_val(CanonicalColumn.SOURCE_NODE_ID)
        tgt = get_val(CanonicalColumn.TARGET_NODE_ID)

        # Probabilities
        route_prob_val = get_val(CanonicalColumn.ROUTE_SELECTION_PROBABILITY)
        route_prob_attr = parse_probability_field(
            route_prob_val,
            location=make_loc(CanonicalColumn.ROUTE_SELECTION_PROBABILITY) if CanonicalColumn.ROUTE_SELECTION_PROBABILITY in col_map else None,
            issues=issues,
            field_name="route_selection_probability",
            entity_id=edge_id,
        )

        fail_prob_val = get_val(CanonicalColumn.PROCESS_FAILURE_PROBABILITY)
        fail_prob_attr = parse_probability_field(
            fail_prob_val,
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

        # Transfer batch size
        batch_val = get_val(CanonicalColumn.TRANSFER_BATCH_SIZE)
        batch_size_attr = parse_integer_field(
            batch_val,
            location=make_loc(CanonicalColumn.TRANSFER_BATCH_SIZE) if CanonicalColumn.TRANSFER_BATCH_SIZE in col_map else None,
            issues=issues,
            field_name="transfer_batch_size",
            entity_id=edge_id,
        )

        # Feedback loop boolean
        feedback_val = get_val(CanonicalColumn.IS_FEEDBACK_LOOP)
        feedback_attr = parse_boolean_field(
            feedback_val,
            location=edge_loc,
            issues=issues,
            field_name="is_feedback_loop",
            entity_id=edge_id,
        )
        is_feedback = feedback_attr.parsed_value if feedback_attr.presence == AttributePresence.PROVIDED else None

        cond = get_val(CanonicalColumn.CONDITION_LABEL)

        extra_metadata: Dict[str, Any] = build_edge_buffer_evidence_metadata(
            buffer_attr=buffer_time_attr,
            has_buffer_column=(has_edge_bt or has_node_bt),
            original_header=orig_buffer_header,
            na_policy=na_policy,
        )
        for c_idx, raw_val in enumerate(row):
            if c_idx < len(headers):
                h = headers[c_idx]
                if normalize_column_name(h) is None and raw_val:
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
        row: List[str],
        col_map: Dict[CanonicalColumn, int],
        current_node_id: str,
        row_idx: int,
        filename: str,
        sha256_hash: str,
        headers: Optional[List[str]] = None,
        na_policy: str = "unknown",
    ) -> Tuple[List[RawExtractedEdge], List[IngestionIssue]]:
        edges: List[RawExtractedEdge] = []
        issues: List[IngestionIssue] = []

        def get_val(col: CanonicalColumn) -> Optional[str]:
            if col in col_map and col_map[col] < len(row):
                return row[col_map[col]].strip()
            return None

        def make_col_loc(col: CanonicalColumn) -> Optional[SourceLocation]:
            if col not in col_map:
                return None
            idx = col_map[col]
            col_name = headers[idx] if headers and idx < len(headers) else col.value
            return SourceLocation(
                source_file_name=filename,
                source_format=ContainerFormat.CSV,
                row_number=row_idx,
                line_number=row_idx,
                column_name=col_name,
                source_sha256=sha256_hash,
            )

        edge_loc = SourceLocation(
            source_file_name=filename,
            source_format=ContainerFormat.CSV,
            row_number=row_idx,
            line_number=row_idx,
            source_sha256=sha256_hash,
        )

        # Shared edge attributes on row
        route_prob_val = get_val(CanonicalColumn.ROUTE_SELECTION_PROBABILITY)
        route_prob_attr = parse_probability_field(route_prob_val, location=edge_loc, issues=issues, field_name="route_selection_probability", entity_id=current_node_id)

        fail_prob_val = get_val(CanonicalColumn.PROCESS_FAILURE_PROBABILITY)
        fail_prob_attr = parse_probability_field(fail_prob_val, location=edge_loc, issues=issues, field_name="process_failure_probability", entity_id=current_node_id)

        has_edge_bt = CanonicalColumn.EDGE_BUFFER_TIME in col_map
        orig_buffer_header = (
            headers[col_map[CanonicalColumn.EDGE_BUFFER_TIME]]
            if has_edge_bt and headers and col_map[CanonicalColumn.EDGE_BUFFER_TIME] < len(headers)
            else None
        )
        bt_val = get_val(CanonicalColumn.EDGE_BUFFER_TIME)
        bt_unit = get_val(CanonicalColumn.EDGE_BUFFER_TIME_UNIT)
        buffer_time_attr = parse_duration_field(
            bt_val,
            unit_val=bt_unit,
            location=make_col_loc(CanonicalColumn.EDGE_BUFFER_TIME),
            issues=issues,
            field_name="buffer_time",
            entity_id=current_node_id,
            has_column=has_edge_bt,
            na_policy=na_policy,
        )

        batch_val = get_val(CanonicalColumn.TRANSFER_BATCH_SIZE)
        batch_size_attr = parse_integer_field(batch_val, location=edge_loc, issues=issues, field_name="transfer_batch_size", entity_id=current_node_id)

        feedback_val = get_val(CanonicalColumn.IS_FEEDBACK_LOOP)
        feedback_attr = parse_boolean_field(
            feedback_val,
            location=edge_loc,
            issues=issues,
            field_name="is_feedback_loop",
            entity_id=current_node_id,
        )

        # 1. Predecessors: pred -> current_node_id
        pred_val = get_val(CanonicalColumn.PREDECESSOR)
        preds = parse_relation_identifiers(pred_val) if pred_val else []

        # 2. Successors: current_node_id -> succ
        succ_val = get_val(CanonicalColumn.SUCCESSOR)
        succs = parse_relation_identifiers(succ_val) if succ_val else []

        total_relationships = len(preds) + len(succs)
        has_specified_attributes = (
            (route_prob_val is not None and str(route_prob_val).strip() != "")
            or (fail_prob_val is not None and str(fail_prob_val).strip() != "")
            or (bt_val is not None and str(bt_val).strip() != "")
            or (batch_val is not None and str(batch_val).strip() != "")
            or (feedback_attr.presence != AttributePresence.MISSING)
        )

        if total_relationships > 1 and has_specified_attributes:
            issues.append(
                IngestionIssue(
                    severity=IngestionSeverity.WARNING,
                    code=IngestionIssueCode.AMBIGUOUS_VALUE,
                    message=(
                        f"Row {row_idx} for '{current_node_id}' defines multiple relationships ({total_relationships}) "
                        "with row-level edge attribute(s). Attributes cannot be unambiguously assigned to specific edges; "
                        "attributes marked AMBIGUOUS."
                    ),
                    location=edge_loc,
                    entity_id=current_node_id,
                )
            )
            final_route_prob = (
                RawExtractedAttribute.ambiguous(candidates=[str(route_prob_val).strip()], raw_text=str(route_prob_val).strip(), location=edge_loc)
                if (route_prob_val is not None and str(route_prob_val).strip() != "")
                else RawExtractedAttribute.missing()
            )
            final_fail_prob = (
                RawExtractedAttribute.ambiguous(candidates=[str(fail_prob_val).strip()], raw_text=str(fail_prob_val).strip(), location=edge_loc)
                if (fail_prob_val is not None and str(fail_prob_val).strip() != "")
                else RawExtractedAttribute.missing()
            )
            final_buffer_time = (
                RawExtractedAttribute.ambiguous(
                    candidates=[str(bt_val).strip()],
                    raw_text=str(bt_val).strip(),
                    location=make_col_loc(CanonicalColumn.EDGE_BUFFER_TIME) or edge_loc,
                    notes="multi_relationship_broadcast",
                )
                if (bt_val is not None and str(bt_val).strip() != "")
                else buffer_time_attr
            )
            final_batch_size = (
                RawExtractedAttribute.ambiguous(candidates=[str(batch_val).strip()], raw_text=str(batch_val).strip(), location=edge_loc)
                if (batch_val is not None and str(batch_val).strip() != "")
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
