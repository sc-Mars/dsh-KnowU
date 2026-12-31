"""Read-only provenance tracing for memory nodes (KU-PRD-C-5784, T-1833).

``ProvenanceService.trace`` exposes node source_refs, reference_pointers and
original_index_refs with four-element host pointers (host/session/turn/offset
+ sha256) and live readback verification.  It never writes source records,
edge events or relation-op records; those keep separate read-only views.

component_id: m3_data_governance.provenance
change_reason: 提供只读四元出处溯源与参考原文回读状态，不改写任何源记录或关系账本。
"""

from .service import (
    POINTER_ONLY_POLICY,
    PROVENANCE_QUADRUPLE_KEYS,
    ProvenanceError,
    ProvenanceService,
)

__all__ = [
    "POINTER_ONLY_POLICY",
    "PROVENANCE_QUADRUPLE_KEYS",
    "ProvenanceError",
    "ProvenanceService",
]
