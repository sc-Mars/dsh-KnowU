import unittest

from m3_data_governance.migration import MigrationPlanner, RowBatch


class MigrationPlannerTests(unittest.TestCase):
    def test_empty_input_produces_no_batches(self):
        self.assertEqual(MigrationPlanner(1000).plan(0), ())

    def test_exact_multiple_produces_full_inclusive_batches(self):
        planner = MigrationPlanner(3)
        self.assertEqual(
            planner.plan(6),
            (RowBatch(0, 1, 3), RowBatch(1, 4, 6)),
        )

    def test_partial_last_batch_is_inclusive(self):
        planner = MigrationPlanner(3)
        batches = planner.plan(7)
        self.assertEqual(
            batches,
            (RowBatch(0, 1, 3), RowBatch(1, 4, 6), RowBatch(2, 7, 7)),
        )
        self.assertEqual(sum(batch.end_row - batch.start_row + 1 for batch in batches), 7)

    def test_large_batch_covers_whole_input(self):
        self.assertEqual(MigrationPlanner(1000).plan(1), (RowBatch(0, 1, 1),))
        self.assertEqual(MigrationPlanner(1000).plan(1000), (RowBatch(0, 1, 1000),))
        self.assertEqual(
            MigrationPlanner(1000).plan(1001),
            (RowBatch(0, 1, 1000), RowBatch(1, 1001, 1001)),
        )

    def test_invalid_batch_rows_are_rejected(self):
        for value in (0, -1, True, "3", 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    MigrationPlanner(value)

    def test_invalid_total_rows_are_rejected(self):
        planner = MigrationPlanner(10)
        for value in (-1, True, "5", 2.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    planner.plan(value)
