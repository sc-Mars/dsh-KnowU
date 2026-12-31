"""Derived hierarchy views and the one-time legacy hierarchy migration (v5.1 5740/5741).

No hierarchy node type, edge type or table is created by this package: summaries
are read-only views over explicit ``structural`` parent/child edges and the
migration only appends ``structural`` edges with legacy provenance evidence.

component_id: m3_data_governance.hierarchy
change_reason: 提供层级摘要派生视图与旧层级结构边一次性受控迁移（零删除、可回滚）。
"""

from .migration import (
    LegacyHierarchyMigration,
    MIGRATION_CREATED_BY,
    HierarchyMigrationError,
    migrate_legacy_hierarchy,
    rollback_hierarchy_migration,
)
from .summary_service import HierarchySummaryService

__all__ = [
    "HierarchyMigrationError",
    "HierarchySummaryService",
    "LegacyHierarchyMigration",
    "MIGRATION_CREATED_BY",
    "migrate_legacy_hierarchy",
    "rollback_hierarchy_migration",
]
