"""Application packages must not depend on scripts/ (scripts are CLI wrappers only)."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("universal_supplier", "competitor_intel", "content_studio", "sterbrust_matching")


def _imports_scripts(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "scripts" or node.module.startswith("scripts."):
                lines.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(a.name == "scripts" or a.name.startswith("scripts.") for a in node.names):
                lines.append(node.lineno)
    return lines


def test_application_packages_do_not_import_scripts():
    offenders = [f"{path.relative_to(ROOT)}:{line}"
                 for package in PACKAGES
                 for path in sorted((ROOT / package).rglob("*.py"))
                 for line in _imports_scripts(path)]
    assert offenders == []
