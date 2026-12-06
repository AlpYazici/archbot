"""The package's import graph, read from the source (ast) without importing it.

Every import counts: at module level, inside a function, and under
`if TYPE_CHECKING:`. Python refuses a cycle of module-level imports at start-up
only; an import inside a function runs when the function is called, so a cycle
through one never fails at import and stays hidden. Such a cycle still binds
the modules together, and moving the import to module level (or a type
checker following it) exposes it. So no cycle of any kind is allowed: a module
needing a name of a module that imports it means the name belongs in a lower
module both import.

`archbot.config` (Settings) is the environment only: of the package it imports
`agent_cli` and `runtimes`, nothing else. The configuration held in the
database is read through `projects.Projects`.
"""

import ast
from itertools import pairwise
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "archbot"


def _modules() -> dict[str, Path]:
    """Every module of the package by its dotted name (a package's `__init__` by the package's)."""
    mods = {}
    for path in sorted(PKG.rglob("*.py")):
        parts = path.relative_to(PKG.parent).with_suffix("").parts
        mods[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    return mods


def _targets(mods: dict[str, Path], name: str, node: ast.stmt) -> set[str]:
    """The package modules the import statement `node` of module `name` loads."""
    if isinstance(node, ast.Import):
        found = [a.name for a in node.names]
    else:
        base = name.split(".") if mods[name].name == "__init__.py" else name.split(".")[:-1]
        if node.level:
            prefix = ".".join(base[:len(base) - node.level + 1])
            module = f"{prefix}.{node.module}" if node.module else prefix
        else:
            module = node.module or ""
        found = [f"{module}.{a.name}" if f"{module}.{a.name}" in mods else module
                 for a in node.names]
    out = set()
    for target in found:
        while target and target not in mods:
            target = target.rpartition(".")[0]
        if target and target != name:
            out.add(target)
    return out


def _graph() -> dict[str, dict[str, str]]:
    """module -> {each package module it imports: where (line, kind of import)}."""
    mods, graph = _modules(), {}
    for name, path in mods.items():
        edges = graph[name] = {}

        def walk(node, kind, name=name, edges=edges):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    for target in _targets(mods, name, child):
                        edges.setdefault(target, f"line {child.lineno}, {kind}")
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    walk(child, "in a function" if kind == "module level" else kind)
                elif isinstance(child, ast.If) and "TYPE_CHECKING" in ast.dump(child.test):
                    walk(child, "TYPE_CHECKING")
                else:
                    walk(child, kind)
        walk(ast.parse(path.read_text()), "module level")
    return graph


def _cycles(graph: dict[str, dict[str, str]]) -> list[list[str]]:
    """One cycle per back edge of a depth-first walk, each closed (first == last)."""
    cycles, state, path = [], {}, []

    def visit(module):
        state[module] = "open"
        path.append(module)
        for target in sorted(graph[module]):
            if state.get(target) == "open":
                cycles.append([*path[path.index(target):], target])
            elif target not in state:
                visit(target)
        path.pop()
        state[module] = "done"

    for module in sorted(graph):
        if module not in state:
            visit(module)
    return cycles


def test_no_import_cycle_of_any_kind():
    graph = _graph()
    found = ["\n".join(f"  {a} -> {b} ({graph[a][b]})" for a, b in pairwise(c))
             for c in _cycles(graph)]
    assert not found, ("import cycles (move the shared name into a lower module):\n"
                       + "\n\n".join(found))


def test_config_imports_only_the_agent_cli_and_the_runtimes():
    extra = set(_graph()["archbot.config"]) - {"archbot.agent_cli", "archbot.runtimes"}
    assert not extra, f"archbot.config imports {sorted(extra)}: Settings is the environment only"
