"""Public facade for incremental bilingual UTF-8 boundary decoding."""

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import (
    DecodedCharUnit,
    DecodedSlice,
    DecodeFaultReason,
    IndexedDecodedRun,
    LegacyDecodeNotice,
    OffsetSpan,
    Utf8DecodeFault,
)
from turbine_taskcard_nlp.bilingual_utf8_bridge.service import (
    REPLACEMENT_CHAR,
    UTF8_BOM,
    BilingualUtf8Bridge,
)

__all__ = [
    "BilingualUtf8Bridge",
    "DecodedCharUnit",
    "DecodedSlice",
    "DecodeFaultReason",
    "IndexedDecodedRun",
    "LegacyDecodeNotice",
    "OffsetSpan",
    "REPLACEMENT_CHAR",
    "UTF8_BOM",
    "Utf8DecodeFault",
]
