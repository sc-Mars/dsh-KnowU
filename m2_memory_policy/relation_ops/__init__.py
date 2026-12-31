"""Relation operation orchestration: merge/split/rollback confirmation and audit records.

component_id: m2_memory_policy.relation_ops
change_reason: 编排替代关系 merge/split/rollback 的 preview→confirm→apply 流程、一次性确认token绑定与只读操作记录写入。
"""

from .confirmation import RelationConfirmationAuthority, RelationConfirmationRef
from .errors import RelationOpsError
from .service import RelationOpsService

__all__ = [
    "RelationConfirmationAuthority",
    "RelationConfirmationRef",
    "RelationOpsError",
    "RelationOpsService",
]
