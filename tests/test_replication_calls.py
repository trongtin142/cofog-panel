"""The replication scripts keep the 1.2.x zero rule, so every call to resolve_value must say so."""
import ast
from pathlib import Path

REPLICATION = Path(__file__).resolve().parents[1] / "replication"


def test_replication_calls_keep_constructed_zeros() -> None:
    """A call without constructed_zero_as_missing=False would silently take the 2.0.0 default."""
    calls, missing = 0, []
    for path in sorted(REPLICATION.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "resolve_value"):
                continue
            calls += 1
            if not any(k.arg == "constructed_zero_as_missing" and getattr(k.value, "value", None) is False
                       for k in node.keywords):
                missing.append(f"{path.name}:{node.lineno}")
    assert calls, "no resolve_value calls found"
    assert not missing
