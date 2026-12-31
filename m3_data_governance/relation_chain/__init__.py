"""Read-only relation chain and operation record views (5788 / 5789).

component_id: m3_data_governance.relation_chain
change_reason: 提供替代链双向只读视图（防环/max_hops/截断）与 append-only 关系操作记录追溯查询。
"""

from .view import RelationChainView, RelationOpsRecordView

__all__ = ["RelationChainView", "RelationOpsRecordView"]
