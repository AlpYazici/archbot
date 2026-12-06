"""The layered part classes (archbot/engine/, archbot/eventstore/): each part
class holds a slice of its object's methods on the same `self`; its bases are
parts it calls, and every part it calls is in its MRO (a base, or below one).
Python enforces the module layers (an upward import is a cycle); this checks
what it does not. A call into a part not yet in the caller's MRO: add that
part to the caller's bases, highest layer first. If Python then refuses the
classes at import (`Cannot create a consistent method resolution order`), make
the lower of the two parts it names a base of the other and add the pair to
that object's `order_only`.

AgentRunner is a chain of one class per module (agent_command, then
agent_execution, then agent_runner), each class defining methods of its own;
it is checked for the one rule of a chain: no class uses a member that only a
class above it defines."""

import ast
import importlib
import pkgutil
import sys
from pathlib import Path

import pytest

import archbot.engine
import archbot.eventstore
from archbot.agent_runner import AgentRunner
from archbot.engine import Engine
from archbot.engine.core import EngineCore
from archbot.eventstore import EventStore
from archbot.eventstore.base import EventStoreBase


class Layers:
    """One composed class (`whole`), its parts (the subclasses of `core` that
    its package's modules define) and what each part defines and uses, read
    from the source. `order_only`: (part, base) pairs that only fix the order
    of the MRO, no member used."""

    def __init__(self, package, core: type, whole: type, order_only=frozenset()):
        self.core, self.whole, self.order_only = core, whole, order_only
        modules = [importlib.import_module(f"{package.__name__}.{m.name}")
                   for m in pkgutil.iter_modules(package.__path__)]
        self.parts = [c for mod in modules for c in vars(mod).values()
                      if isinstance(c, type) and issubclass(c, core)
                      and c.__module__ == mod.__name__]
        self.nodes = {c: self._class_node(c) for c in [*self.parts, whole]}
        self.own = {c: {n.name for n in node.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                    for c, node in self.nodes.items()}
        self.uses = {c: {n.attr for n in ast.walk(self.nodes[c]) if isinstance(n, ast.Attribute)
                         and isinstance(n.value, ast.Name) and n.value.id == "self"}
                     for c in self.parts}
        self.members = {name: c.__name__ for c in self.parts for name in self.own[c]}

    @staticmethod
    def _class_node(c: type) -> ast.ClassDef:
        tree = ast.parse(Path(sys.modules[c.__module__].__file__).read_text())
        return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == c.__name__)


each_object = pytest.mark.parametrize("layers", [
    Layers(archbot.engine, EngineCore, Engine, {("TrackerPart", "RecordsPart")}),
    Layers(archbot.eventstore, EventStoreBase, EventStore),
], ids=lambda layers: layers.whole.__name__)


@each_object
def test_a_part_uses_only_members_of_its_own_mro(layers):
    wrong = [f"{p.__name__} -> self.{name} ({layers.members[name]})" for p in layers.parts
             for name in sorted(layers.uses[p] & layers.members.keys())
             if not any(name in layers.own.get(k, ()) for k in p.__mro__)]
    assert not wrong, (f"a part uses a member of a part outside its MRO: {wrong}. Add that part "
                       "to its bases (see this file's docstring); when that part inherits the "
                       "caller, the call goes upward: move the member down instead")


@each_object
def test_every_base_is_a_part_the_part_uses(layers):
    idle = [f"{p.__name__}({b.__name__})" for p in layers.parts for b in p.__bases__
            if b not in (layers.core, object) and (p.__name__, b.__name__) not in layers.order_only
            and not layers.uses[p] & layers.own.get(b, set())]
    assert not idle, (f"bases the part uses no member of: {idle}. Drop them; a base that only "
                      "fixes the MRO's order goes into the object's order_only")


@each_object
def test_every_member_is_defined_once_and_the_whole_defines_none(layers):
    twice = sorted({n for c in layers.parts for n in layers.own[c]
                    if sum(n in layers.own[k] for k in layers.parts) > 1})
    assert not twice, f"members defined in two parts: {twice}. Keep one, in the part that owns it"
    body = [n for n in layers.nodes[layers.whole].body if not isinstance(n, ast.Expr)]
    assert not body, (f"{layers.whole.__name__} defines nothing itself: put the member into the "
                      "part it belongs to")


@each_object
def test_the_whole_inherits_the_parts_no_other_part_inherits(layers):
    tops = {p for p in layers.parts if not any(p in q.__bases__ for q in layers.parts)}
    assert set(layers.whole.__bases__) == tops, (
        f"{layers.whole.__name__}'s bases {[b.__name__ for b in layers.whole.__bases__]} must be "
        f"the parts no other part inherits: {sorted(p.__name__ for p in tops)}")


def test_no_class_of_the_runner_chain_uses_a_member_of_a_class_above_it():
    chain = [c for c in reversed(AgentRunner.__mro__) if c is not object]   # lowest first
    nodes = [Layers._class_node(c) for c in chain]
    selfs = [[n for n in ast.walk(node) if isinstance(n, ast.Attribute)
              and isinstance(n.value, ast.Name) and n.value.id == "self"] for node in nodes]
    defines = [{n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
               | {a.attr for a in attrs if isinstance(a.ctx, ast.Store)}
               for node, attrs in zip(nodes, selfs, strict=True)]
    wrong = [f"{c.__name__} -> self.{name}" for i, c in enumerate(chain)
             for name in sorted({a.attr for a in selfs[i]} - set().union(*defines[:i + 1]))
             if any(name in d for d in defines[i + 1:])]
    assert not wrong, (f"a class of AgentRunner's chain uses a member only a class above it "
                       f"defines: {wrong}. Move the member down to the lowest class using it")
