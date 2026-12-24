"""Image processing package for local flowchart understanding and graph reconstruction."""

from src.specification.image_processing.input_handler import (
    DEFAULT_MAX_IMAGE_DIM,
    DEFAULT_MAX_IMAGE_FILE_BYTES,
    DEFAULT_MAX_IMAGE_PIXELS,
    DEFAULT_MIN_IMAGE_DIM,
    DEFAULT_TARGET_MAX_WORK_DIM,
    CoordinateMapper,
    CorruptedImageError,
    ImageInputError,
    ImageSizeLimitError,
    ImageValidationLimits,
    PreprocessedImageArtifact,
    PreprocessingConfig,
    UnsupportedImageFormatError,
    encode_image_array_to_png_bytes,
    load_and_preprocess_image,
)
from src.specification.image_processing.graph_adapter import (
    FlowchartExtractionPipelineResult,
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
from src.specification.image_processing.ocr_engine import (
    DEFAULT_LOW_CONFIDENCE_THRESHOLD,
    OcrExtractionResult,
    OcrTextRegion,
    OfflineOcrEngine,
)
from src.specification.image_processing.shape_extractor import (
    CandidateConnector,
    CandidateShape,
    CandidateShapeType,
    FlowchartShapeExtractor,
    GeometryExtractionResult,
    ShapeExtractorConfig,
)

__all__ = [
    "DEFAULT_LOW_CONFIDENCE_THRESHOLD",
    "DEFAULT_MAX_IMAGE_DIM",
    "DEFAULT_MAX_IMAGE_FILE_BYTES",
    "DEFAULT_MAX_IMAGE_PIXELS",
    "DEFAULT_MIN_IMAGE_DIM",
    "DEFAULT_TARGET_MAX_WORK_DIM",
    "CoordinateMapper",
    "CorruptedImageError",
    "ImageInputError",
    "ImageSizeLimitError",
    "ImageValidationLimits",
    "OcrExtractionResult",
    "OcrTextRegion",
    "OfflineOcrEngine",
    "PreprocessedImageArtifact",
    "PreprocessingConfig",
    "UnsupportedImageFormatError",
    "encode_image_array_to_png_bytes",
    "load_and_preprocess_image",
]
