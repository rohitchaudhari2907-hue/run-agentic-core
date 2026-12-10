"""Static checks that enforce the Clean Architecture dependency direction (ADR-0001)."""

import ast
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "run_agentic"

# layer -> first-party layers it may import
ALLOWED: dict[str, set[str]] = {
    "domain": set(),
    "application": {"domain"},
    "infrastructure": {"domain", "application"},
    "core": set(),
    "api": {"domain", "application", "infrastructure", "core"},
}
# Third-party packages permitted per layer (domain and application stay framework-free).
THIRD_PARTY: dict[str, set[str]] = {
    "domain": set(),
    "application": set(),
    "infrastructure": set(),
    "core": {"pydantic", "pydantic_settings"},
    "api": {"fastapi", "starlette", "pydantic"},
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


@pytest.mark.parametrize("layer", sorted(ALLOWED))
def test_layer_imports_respect_dependency_direction(layer: str) -> None:
    for path in (SRC / layer).rglob("*.py"):
        for module in _imports(path):
            top = module.split(".")[0]
            if top == "run_agentic":
                parts = module.split(".")
                target = parts[1] if len(parts) > 1 else ""
                allowed = ALLOWED[layer] | {layer}
                assert target in allowed or target == "", f"{path.name}: {layer} imports {module}"
            elif top not in sys.stdlib_module_names:
                assert top in THIRD_PARTY[layer], f"{path.name}: {layer} imports {module}"
