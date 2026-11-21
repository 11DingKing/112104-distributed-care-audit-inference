"""检查交换资料的结构和记录间引用。"""
import json
import subprocess
import sys
from pathlib import Path
import unittest

from catalog import read_table

ROOT = Path(__file__).resolve().parents[1]
TABLE_KEYS = {'frame_lines': ['round', 'line'], 'match_evidence': ['round', 'left', 'right'], 'sample_register': ['round', 'line', 'origin'], 'field_results': ['evidence'], 'office_findings': ['finding'], 'audit_policy': ['round', 'care'], 'notices': ['notice']}


class MaterialsTest(unittest.TestCase):
    def rows(self, name):
        return list(read_table(name))

    def assert_subset(self, left, reference, right, key):
        self.assertLessEqual({r[reference] for r in self.rows(left)},
                             {r[key] for r in self.rows(right)})

    def test_structure(self):
        for name, columns in TABLE_KEYS.items():
            with self.subTest(name=name):
                rows = self.rows(name)
                self.assertTrue(rows)
                keys = []
                for row in rows:
                    self.assertNotIn(None, row)
                    self.assertNotIn(None, row.values())
                    value = tuple(row[field] for field in columns)
                    self.assertTrue(all(value))
                    keys.append(value)
                self.assertEqual(len(keys), len(set(keys)))

    def test_catalog_reports_input_counts(self):
        result = subprocess.check_output([sys.executable, "catalog.py"], cwd=ROOT, text=True)
        self.assertEqual(json.loads(result), {name: len(self.rows(name)) for name in TABLE_KEYS})

    def test_business_references(self):
        self.assert_subset("sample_register", "evidence", "field_results", "evidence")
        self.assert_subset("match_evidence", "left", "frame_lines", "line")
        self.assertEqual({row["origin"] for row in self.rows("sample_register")}, {"random", "directed"})
        self.assertTrue(any(row["scope"] == "individual" and row["evidence"] == "D1" for row in self.rows("notices")))
