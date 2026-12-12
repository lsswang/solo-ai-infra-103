"""跨境医药冷链嵌套运单流式校验器与口岸放行台。

仅依赖 Python 标准库（expat / ElementTree / sqlite3），单线程运行。
"""

from .markup import (
    build_waybill,
    canonical_digest,
    chop_stream,
    tamper_waybill,
    truncate_stream,
)
from .validator import AuditError, StreamValidator, ValidationCounters
from .legacy import LegacyIngestor
from .port import PortDesk, ReleaseDecision

__all__ = [
    "build_waybill",
    "canonical_digest",
    "chop_stream",
    "tamper_waybill",
    "truncate_stream",
    "AuditError",
    "StreamValidator",
    "ValidationCounters",
    "LegacyIngestor",
    "PortDesk",
    "ReleaseDecision",
]
