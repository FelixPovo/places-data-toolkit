import unittest

from main import _count_skipped_queries


class V2MainTests(unittest.TestCase):
    def test_count_skipped_queries_separates_done_and_empty_zip(self):
        queries = [
            ("07001", "logistics"),
            ("07001", "shipping"),
            ("07002", "logistics"),
            ("07003", "warehouse"),
        ]
        done = {"07001|logistics", "07002|logistics"}
        empty_zips = {"07001", "07003"}

        skipped_done, skipped_empty = _count_skipped_queries(queries, done, empty_zips)

        self.assertEqual(skipped_done, 2)
        self.assertEqual(skipped_empty, 2)


if __name__ == "__main__":
    unittest.main()
