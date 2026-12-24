"""Format detection for SE-AI-VSM specification ingestion.

Identifies ContainerFormat and InputRepresentation using deterministic content sniffing:
- Never relies on filename extension alone when content inspection is possible.
- Distinguishes Phase 1 supported formats from Phase 2 / Phase 3 candidates.
- Returns explicit ambiguous or unsupported format results.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from pydantic import BaseModel, ConfigDict, Field

from src.specification.enums import ContainerFormat, InputRepresentation

# Phase 1 supported formats in the approved roadmap
PHASE_1_FORMATS = {
    ContainerFormat.BPMN_XML,
    ContainerFormat.DRAWIO_XML,
    ContainerFormat.MERMAID_TXT,
    ContainerFormat.CSV,
    ContainerFormat.XLSX,
    ContainerFormat.TXT,
}

# Formats with currently implemented, active parser adapters in the codebase.
# Implemented in Checkpoint 4.2: CSV and XLSX tabular adapters.
IMPLEMENTED_PARSER_FORMATS: Set[ContainerFormat] = {
    ContainerFormat.CSV,
    ContainerFormat.XLSX,
}

# Regex patterns for content inspection
_MERMAID_PATTERN = re.compile(
    r"^\s*(graph\s+(TD|TB|BT|RL|LR)|flowchart\s+(TD|TB|BT|RL|LR)|sequenceDiagram|classDiagram|stateDiagram)",
    re.IGNORECASE | re.MULTILINE,
)

_GUIDED_TEXT_PATTERN = re.compile(
    r"\bPROCESS\s*:.*\b(NODE|OPERATION|GATEWAY|STEP)\s*:",
    re.IGNORECASE | re.DOTALL,
)

_BPMN_XML_PATTERN = re.compile(
    r"(xmlns[^\"]*=\"[^\"]*bpmn|<bpmn2?:definitions|<bpmn2?:process|<definitions[^\>]*bpmn)",
    re.IGNORECASE,
)

_DRAWIO_XML_PATTERN = re.compile(
    r"(<mxfile|<mxGraphModel|<diagram)",
    re.IGNORECASE,
)

_SVG_PATTERN = re.compile(
    r"(<svg[\s>]|xmlns=\"http://www.w3.org/2000/svg\")",
    re.IGNORECASE,
)


class FormatDetectionResult(BaseModel):
    """Outcome of format identification distinguishing roadmap scope from active implementation."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    container_format: ContainerFormat
    input_representation: InputRepresentation
    is_supported: bool  # Included in Phase 1 approved roadmap
    implementation_available: bool = False  # Parser adapter implemented and active in current codebase
    is_recognized: bool = True  # Format is identified (not UNKNOWN)
    is_ambiguous: bool = False
    confidence: float = 1.0
    detected_by: str = "UNKNOWN"
    candidate_formats: List[ContainerFormat] = Field(default_factory=list)
    phase_roadmap: str = "PHASE_1"
    details: Optional[str] = None
    file_sha256: Optional[str] = None


class FormatDetector:
    """Deterministic format detection prioritizing deep content inspection."""

    @classmethod
    def _build_result(
        cls,
        container_format: ContainerFormat,
        input_representation: InputRepresentation,
        detected_by: str,
        confidence: float = 1.0,
        phase_roadmap: Optional[str] = None,
        is_ambiguous: bool = False,
        details: Optional[str] = None,
        candidate_formats: Optional[List[ContainerFormat]] = None,
        file_sha256: Optional[str] = None,
        active_parsers: Optional[Set[ContainerFormat]] = None,
    ) -> FormatDetectionResult:
        """Construct a standardized FormatDetectionResult enforcing capability boundaries."""
        if active_parsers is None:
            active_parsers = IMPLEMENTED_PARSER_FORMATS

        is_recognized = (container_format != ContainerFormat.UNKNOWN)
        is_supported = (container_format in PHASE_1_FORMATS)
        impl_avail = (container_format in active_parsers)

        if phase_roadmap is None:
            if is_supported:
                phase_roadmap = "PHASE_1"
            elif container_format in (ContainerFormat.VSDX, ContainerFormat.SVG):
                phase_roadmap = "PHASE_2"
            elif container_format in (
                ContainerFormat.PDF,
                ContainerFormat.PNG,
                ContainerFormat.JPG,
                ContainerFormat.TIFF,
            ):
                phase_roadmap = "PHASE_3"
            else:
                phase_roadmap = "UNSUPPORTED"

        return FormatDetectionResult(
            container_format=container_format,
            input_representation=input_representation,
            is_supported=is_supported,
            implementation_available=impl_avail,
            is_recognized=is_recognized,
            is_ambiguous=is_ambiguous,
            confidence=confidence,
            detected_by=detected_by,
            candidate_formats=candidate_formats or ([] if not is_recognized else [container_format]),
            phase_roadmap=phase_roadmap,
            details=details,
            file_sha256=file_sha256,
        )

    @classmethod
    def detect(
        cls,
        content: Optional[Union[bytes, str]] = None,
        filename: Optional[str] = None,
        active_parsers: Optional[Set[ContainerFormat]] = None,
    ) -> FormatDetectionResult:
        """Detect the container format and structural representation.
        
        Args:
            content: Raw file bytes or text.
            filename: Optional source file name or path.
            active_parsers: Optional set of formats with implemented parsers (defaults to IMPLEMENTED_PARSER_FORMATS).
            
        Returns:
            FormatDetectionResult describing the identified format, roadmap phase, and parser availability.
        """
        # Calculate SHA-256 if content is provided
        raw_bytes: Optional[bytes] = None
        sha256_hash: Optional[str] = None

        if content is not None:
            if isinstance(content, str):
                raw_bytes = content.encode("utf-8", errors="replace")
            else:
                raw_bytes = content
            sha256_hash = hashlib.sha256(raw_bytes).hexdigest()

        # Handle empty payload
        if raw_bytes is not None and len(raw_bytes.strip()) == 0:
            return cls._build_result(
                container_format=ContainerFormat.UNKNOWN,
                input_representation=InputRepresentation.GUIDED_TEXT,
                detected_by="CONTENT_EMPTY",
                confidence=0.0,
                is_ambiguous=False,
                phase_roadmap="UNSUPPORTED",
                details="Input content is empty.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 1. Content inspection (Magic bytes / binary inspection)
        if raw_bytes is not None:
            binary_result = cls._inspect_binary_magic(raw_bytes, sha256_hash, active_parsers)
            if binary_result is not None:
                return binary_result

            # 2. Textual content inspection
            text_str = raw_bytes.decode("utf-8", errors="replace")
            text_result = cls._inspect_text_content(text_str, sha256_hash, filename, active_parsers)
            if text_result is not None:
                return text_result

            # Content was inspected but failed to match known signatures
            ext_format = cls._extension_to_format(filename)
            if ext_format != ContainerFormat.UNKNOWN:
                return cls._build_result(
                    container_format=ContainerFormat.UNKNOWN,
                    input_representation=InputRepresentation.GUIDED_TEXT,
                    detected_by="CONTENT_CONTRADICTS_EXTENSION",
                    confidence=0.2,
                    is_ambiguous=True,
                    candidate_formats=[ext_format],
                    phase_roadmap="UNSUPPORTED",
                    details=(
                        f"Content failed validation for extension '{filename}'. "
                        f"Expected {ext_format.value} structure was not found in content."
                    ),
                    file_sha256=sha256_hash,
                    active_parsers=active_parsers,
                )

            return cls._build_result(
                container_format=ContainerFormat.UNKNOWN,
                input_representation=InputRepresentation.GUIDED_TEXT,
                detected_by="UNRECOGNIZED_CONTENT",
                confidence=0.0,
                is_ambiguous=True,
                phase_roadmap="UNSUPPORTED",
                details="Unrecognized content structure.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 3. Filename-only fallback (when content is NOT provided)
        if filename:
            ext_format, ext_rep = cls._extension_mapping(filename)
            is_supp = ext_format in PHASE_1_FORMATS
            phase = "PHASE_1" if is_supp else ("PHASE_2" if ext_format in (ContainerFormat.VSDX, ContainerFormat.SVG) else "PHASE_3")
            return cls._build_result(
                container_format=ext_format,
                input_representation=ext_rep,
                detected_by="EXTENSION_ONLY_NO_CONTENT",
                confidence=0.5,
                is_ambiguous=(ext_format == ContainerFormat.UNKNOWN),
                candidate_formats=[ext_format] if ext_format != ContainerFormat.UNKNOWN else [],
                phase_roadmap=phase,
                details="Format inferred strictly from file extension without content verification.",
                file_sha256=None,
                active_parsers=active_parsers,
            )

        return cls._build_result(
            container_format=ContainerFormat.UNKNOWN,
            input_representation=InputRepresentation.GUIDED_TEXT,
            detected_by="NO_INPUT",
            confidence=0.0,
            is_ambiguous=True,
            phase_roadmap="UNSUPPORTED",
            details="Neither content nor filename was provided.",
            file_sha256=None,
            active_parsers=active_parsers,
        )

    @classmethod
    def _inspect_binary_magic(
        cls,
        raw_bytes: bytes,
        sha256_hash: Optional[str],
        active_parsers: Optional[Set[ContainerFormat]] = None,
    ) -> Optional[FormatDetectionResult]:
        """Inspect binary headers and ZIP package manifests."""
        # PDF Header
        if raw_bytes.startswith(b"%PDF-"):
            return cls._build_result(
                container_format=ContainerFormat.PDF,
                input_representation=InputRepresentation.HYBRID_DOCUMENT,
                detected_by="MAGIC_BYTES",
                confidence=1.0,
                phase_roadmap="PHASE_3",
                details="PDF documents are scheduled for Phase 3 ingestion.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # PNG Header
        if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return cls._build_result(
                container_format=ContainerFormat.PNG,
                input_representation=InputRepresentation.RASTER_IMAGE,
                detected_by="MAGIC_BYTES",
                confidence=1.0,
                phase_roadmap="PHASE_3",
                details="Raster PNG images require OCR/CV scheduled for Phase 3.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # JPG Header
        if raw_bytes.startswith(b"\xff\xd8\xff"):
            return cls._build_result(
                container_format=ContainerFormat.JPG,
                input_representation=InputRepresentation.RASTER_IMAGE,
                detected_by="MAGIC_BYTES",
                confidence=1.0,
                phase_roadmap="PHASE_3",
                details="Raster JPG images require OCR/CV scheduled for Phase 3.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # ZIP Container (XLSX, VSDX)
        if raw_bytes.startswith(b"PK\x03\x04"):
            try:
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                    namelist = zf.namelist()
                    # Check for Excel
                    if any(name.startswith("xl/") for name in namelist) or "[Content_Types].xml" in namelist:
                        if any("workbook" in name.lower() for name in namelist):
                            return cls._build_result(
                                container_format=ContainerFormat.XLSX,
                                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                                detected_by="ZIP_MANIFEST_EXCEL",
                                confidence=1.0,
                                phase_roadmap="PHASE_1",
                                details="Excel OpenXML spreadsheet verified.",
                                file_sha256=sha256_hash,
                                active_parsers=active_parsers,
                            )
                    # Check for Visio VSDX
                    if any(name.startswith("visio/") for name in namelist):
                        return cls._build_result(
                            container_format=ContainerFormat.VSDX,
                            input_representation=InputRepresentation.VECTOR_DIAGRAM,
                            detected_by="ZIP_MANIFEST_VISIO",
                            confidence=1.0,
                            phase_roadmap="PHASE_2",
                            details="Visio VSDX diagrams are scheduled for Phase 2 ingestion.",
                            file_sha256=sha256_hash,
                            active_parsers=active_parsers,
                        )
            except Exception:
                pass

        return None

    @classmethod
    def _inspect_text_content(
        cls,
        text: str,
        sha256_hash: Optional[str],
        filename: Optional[str] = None,
        active_parsers: Optional[Set[ContainerFormat]] = None,
    ) -> Optional[FormatDetectionResult]:
        """Inspect textual patterns, XML roots, and diagram DSL keywords."""
        stripped = text.strip()

        # 1. BPMN XML Check
        if _BPMN_XML_PATTERN.search(stripped):
            return cls._build_result(
                container_format=ContainerFormat.BPMN_XML,
                input_representation=InputRepresentation.VECTOR_DIAGRAM,
                detected_by="CONTENT_XML_BPMN",
                confidence=1.0,
                phase_roadmap="PHASE_1",
                details="BPMN 2.0 XML schema verified.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 2. Draw.io XML Check
        if _DRAWIO_XML_PATTERN.search(stripped):
            return cls._build_result(
                container_format=ContainerFormat.DRAWIO_XML,
                input_representation=InputRepresentation.VECTOR_DIAGRAM,
                detected_by="CONTENT_XML_DRAWIO",
                confidence=1.0,
                phase_roadmap="PHASE_1",
                details="Draw.io XML diagram schema verified.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 3. SVG Vector Graphic Check
        if _SVG_PATTERN.search(stripped):
            return cls._build_result(
                container_format=ContainerFormat.SVG,
                input_representation=InputRepresentation.VECTOR_DIAGRAM,
                detected_by="CONTENT_XML_SVG",
                confidence=1.0,
                phase_roadmap="PHASE_2",
                details="SVG vector diagrams are scheduled for Phase 2 ingestion.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 4. Mermaid Flowchart Check
        if _MERMAID_PATTERN.search(stripped):
            return cls._build_result(
                container_format=ContainerFormat.MERMAID_TXT,
                input_representation=InputRepresentation.VECTOR_DIAGRAM,
                detected_by="CONTENT_MERMAID_DSL",
                confidence=1.0,
                phase_roadmap="PHASE_1",
                details="Mermaid flowchart definition verified.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 5. Guided Manufacturing Text Check
        if _GUIDED_TEXT_PATTERN.search(stripped):
            return cls._build_result(
                container_format=ContainerFormat.TXT,
                input_representation=InputRepresentation.GUIDED_TEXT,
                detected_by="CONTENT_GUIDED_TEXT_DSL",
                confidence=0.95,
                phase_roadmap="PHASE_1",
                details="Structured manufacturing process DSL keywords verified.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        # 6. CSV Tabular Check
        if cls._is_csv_content(stripped):
            return cls._build_result(
                container_format=ContainerFormat.CSV,
                input_representation=InputRepresentation.STRUCTURED_TABULAR,
                detected_by="CONTENT_CSV_DELIMITERS",
                confidence=0.90,
                phase_roadmap="PHASE_1",
                details="Delimited tabular rows verified.",
                file_sha256=sha256_hash,
                active_parsers=active_parsers,
            )

        return None

    @classmethod
    def _is_csv_content(cls, text: str) -> bool:
        """Heuristic check for CSV text structure with consistent delimiters."""
        lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
        if len(lines) < 2:
            return False

        header = lines[0]
        # Check standard delimiters: comma, semicolon, tab
        for delimiter in [",", ";", "\t"]:
            header_parts = header.split(delimiter)
            if len(header_parts) >= 2:
                # Check next 3 rows for consistent column count
                matching_rows = 0
                sample_rows = lines[1:min(5, len(lines))]
                for r in sample_rows:
                    if len(r.split(delimiter)) == len(header_parts):
                        matching_rows += 1
                if matching_rows == len(sample_rows):
                    return True
        return False

    @classmethod
    def _extension_mapping(cls, filename: str) -> Tuple[ContainerFormat, InputRepresentation]:
        """Map filename extension to canonical taxonomy."""
        fn = filename.lower()
        if fn.endswith(".bpmn") or fn.endswith(".bpmn2") or fn.endswith(".bpmn.xml"):
            return ContainerFormat.BPMN_XML, InputRepresentation.VECTOR_DIAGRAM
        if fn.endswith(".drawio") or fn.endswith(".drawio.xml"):
            return ContainerFormat.DRAWIO_XML, InputRepresentation.VECTOR_DIAGRAM
        if fn.endswith(".mmd") or fn.endswith(".mermaid"):
            return ContainerFormat.MERMAID_TXT, InputRepresentation.VECTOR_DIAGRAM
        if fn.endswith(".csv"):
            return ContainerFormat.CSV, InputRepresentation.STRUCTURED_TABULAR
        if fn.endswith(".xlsx") or fn.endswith(".xls"):
            return ContainerFormat.XLSX, InputRepresentation.STRUCTURED_TABULAR
        if fn.endswith(".txt"):
            return ContainerFormat.TXT, InputRepresentation.GUIDED_TEXT
        if fn.endswith(".pdf"):
            return ContainerFormat.PDF, InputRepresentation.HYBRID_DOCUMENT
        if fn.endswith(".png"):
            return ContainerFormat.PNG, InputRepresentation.RASTER_IMAGE
        if fn.endswith(".jpg") or fn.endswith(".jpeg"):
            return ContainerFormat.JPG, InputRepresentation.RASTER_IMAGE
        if fn.endswith(".vsdx"):
            return ContainerFormat.VSDX, InputRepresentation.VECTOR_DIAGRAM
        if fn.endswith(".svg"):
            return ContainerFormat.SVG, InputRepresentation.VECTOR_DIAGRAM

        return ContainerFormat.UNKNOWN, InputRepresentation.GUIDED_TEXT

    @classmethod
    def _extension_to_format(cls, filename: Optional[str]) -> ContainerFormat:
        if not filename:
            return ContainerFormat.UNKNOWN
        fmt, _ = cls._extension_mapping(filename)
        return fmt
