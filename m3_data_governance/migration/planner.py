"""Pure row-range planner shared by one-time migration and reconciliation tools.

Execution, backup/rollback and reconciliation are implemented by later tasks
(storage and archive/migration work); this component only plans half-open-free,
inclusive row ranges so every batch can be verified independently.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RowBatch:
    """One inclusive, one-based row range."""

    index: int
    start_row: int
    end_row: int


class MigrationPlanner:
    """Deterministic batch planner; the batch size is injected from M2 parameters."""

    def __init__(self, batch_rows: int) -> None:
        if not isinstance(batch_rows, int) or isinstance(batch_rows, bool) or batch_rows <= 0:
            raise ValueError("batch_rows must be a positive integer")
        self._batch_rows = batch_rows

    @property
    def batch_rows(self) -> int:
        return self._batch_rows

    def plan(self, total_rows: int) -> tuple[RowBatch, ...]:
        if not isinstance(total_rows, int) or isinstance(total_rows, bool) or total_rows < 0:
            raise ValueError("total_rows must be a non-negative integer")
        batches: list[RowBatch] = []
        start = 1
        index = 0
        while start <= total_rows:
            end = min(start + self._batch_rows - 1, total_rows)
            batches.append(RowBatch(index=index, start_row=start, end_row=end))
            index += 1
            start = end + 1
        return tuple(batches)
