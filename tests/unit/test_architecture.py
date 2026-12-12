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
# Narrowly scoped exceptions (ADR-0009): only the JSON Schema adapter may import these.
FILE_THIRD_PARTY: dict[str, set[str]] = {
    "infrastructure/json_schema_validator.py": {"jsonschema", "referencing"},
    # D3 (ADR-0016): the OpenAI adapter calls the official client directly; no other module may.
    "infrastructure/llm/openai_responses.py": {"openai"},
    "infrastructure/llm/anthropic_messages.py": {"anthropic"},
    "infrastructure/llm/bedrock_converse.py": {"aiobotocore", "botocore"},
    # M5 Phase 6 (ADR-0019): the only module that opens a connection for a tool (`rest` extra).
    "infrastructure/rest_tool_executor.py": {"httpx2"},
    # M5 Phase 7: the only module that imports the MCP SDK (`mcp` extra).
    "infrastructure/mcp_tool_executor.py": {"mcp", "mcp_types", "httpx2"},
}
# Directory-scoped exceptions (ADR-0012): only the PostgreSQL adapter package may import the ORM.
# psycopg is never imported directly (SQLAlchemy loads the driver from the URL) and Alembic lives
# outside the package, in ``migrations/``.
DIRECTORY_THIRD_PARTY: dict[str, set[str]] = {
    "infrastructure/postgres/": {"sqlalchemy"},
}
NEVER_IMPORTED_IN_SRC = {"psycopg", "alembic", "asyncpg"}
# Dynamic code execution and import primitives are forbidden anywhere in the source tree.
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_MODULES = {"importlib", "runpy", "pkgutil"}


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
                relative = path.relative_to(SRC).as_posix()
                allowed_third_party = THIRD_PARTY[layer] | FILE_THIRD_PARTY.get(relative, set())
                for directory, packages in DIRECTORY_THIRD_PARTY.items():
                    if relative.startswith(directory):
                        allowed_third_party |= packages
                assert top in allowed_third_party, f"{path.name}: {layer} imports {module}"


def test_third_party_exceptions_are_scoped_to_existing_infrastructure_files() -> None:
    for relative, packages in FILE_THIRD_PARTY.items():
        assert relative.startswith("infrastructure/")
        assert (SRC / relative).is_file()
        assert packages <= {
            "jsonschema",
            "referencing",
            "openai",
            "anthropic",
            "aiobotocore",
            "botocore",
            "httpx2",
            "mcp",
            "mcp_types",
        }


def test_directory_scoped_third_party_exceptions_point_at_infrastructure_packages() -> None:
    for relative, packages in DIRECTORY_THIRD_PARTY.items():
        assert relative.startswith("infrastructure/")
        assert relative.endswith("/")
        assert packages == {"sqlalchemy"}


def test_database_libraries_stay_inside_the_postgres_adapter_package() -> None:
    allowed_directory = SRC / "infrastructure" / "postgres"
    for path in SRC.rglob("*.py"):
        tops = {m.split(".")[0] for m in _imports(path)}
        assert not tops & NEVER_IMPORTED_IN_SRC, f"{path.name} imports a forbidden DB package"
        if "sqlalchemy" in tops:
            assert allowed_directory in path.parents, f"{path.name} imports sqlalchemy"


def test_vendor_sdks_are_imported_only_by_their_own_adapter_module() -> None:
    owners = {
        "openai": SRC / "infrastructure" / "llm" / "openai_responses.py",
        "anthropic": SRC / "infrastructure" / "llm" / "anthropic_messages.py",
        "aiobotocore": SRC / "infrastructure" / "llm" / "bedrock_converse.py",
        "botocore": SRC / "infrastructure" / "llm" / "bedrock_converse.py",
    }
    for path in SRC.rglob("*.py"):
        tops = {m.split(".")[0] for m in _imports(path)}
        for package, owner in owners.items():
            if package in tops:
                assert path == owner, f"{path.name} imports {package}"
        # the Agents SDK is not used by RUN's adapters (decision D3)
        assert not tops & {"agents", "boto3"}, path.name


def test_domain_and_application_never_import_database_libraries() -> None:
    for layer in ("domain", "application", "core"):
        for path in (SRC / layer).rglob("*.py"):
            tops = {m.split(".")[0] for m in _imports(path)}
            assert not tops & {"sqlalchemy", "psycopg", "alembic"}, path.name


def test_no_dynamic_code_execution_or_dynamic_imports_in_source() -> None:
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in FORBIDDEN_CALLS, f"{path.name}: {node.func.id}()"
        assert not _imports(path) & FORBIDDEN_MODULES, f"{path.name} imports a dynamic loader"


def test_core_never_imports_business_agents() -> None:
    for path in SRC.rglob("*.py"):
        assert not {m.split(".")[0] for m in _imports(path)} & {"run_agentic_agents"}


def _module_graph() -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(SRC.parent).with_suffix("")
        name = ".".join(relative.parts).removesuffix(".__init__")
        graph[name] = {m for m in _imports(path) if m.startswith("run_agentic")}
    return graph


def test_no_circular_module_dependencies() -> None:
    graph = _module_graph()
    state: dict[str, int] = {}  # 1 = visiting, 2 = done

    def visit(node: str, trail: list[str]) -> None:
        if state.get(node) == 2 or node not in graph:
            return
        assert state.get(node) != 1, "import cycle: " + " -> ".join([*trail, node])
        state[node] = 1
        for dependency in graph[node]:
            visit(dependency, [*trail, node])
        state[node] = 2

    for module in graph:
        visit(module, [])
