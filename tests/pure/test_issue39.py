"""#39 cleanup: dead helpers are gone and the HCI has one implementation."""

from __future__ import annotations

import ast
import unittest

from tests.pure._load import PACKAGE_DIR

DEAD = {
    "const.py": ("RANGE_ONLY_HALF_SPAN_C", "FILTER_STATE_SIZE"),
    "control/plan.py": ("curve_rates", "_allowed_first", "_vp"),
    "economics.py": ("battery_power",),
    "hci.py": ("index_slope",),
    "linalg.py": ("column",),
    "model/physics.py": ("time_constants_h",),
    "model/trust.py": ("six_hour_trusted_days",),
    "models.py": ("total_cost",),
    "evidence.py": ("lost",),
}


def defined_names(path: str) -> set[str]:
    tree = ast.parse((PACKAGE_DIR / path).read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out.add(node.target.id)
    return out


class NoDeadSymbols(unittest.TestCase):
    def test_dead_helpers_and_constants_are_removed(self) -> None:
        for path, names in DEAD.items():
            found = defined_names(path)
            for name in names:
                self.assertNotIn(name, found, f"{path} still defines {name}")


class OneHciImplementation(unittest.TestCase):
    def test_plan_imports_the_shared_arithmetic(self) -> None:
        source = (PACKAGE_DIR / "control/plan.py").read_text(encoding="utf-8")
        self.assertIn("from ..hci import", source)
        self.assertIn("index_from_e", source)
        self.assertIn("vapour_pressure as _vp", source)
        self.assertNotIn("_E_COEFF, _OFFSET =", source)
        self.assertNotIn("def _vp(", source)


if __name__ == "__main__":
    unittest.main()
