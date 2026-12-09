"""Static CI hygiene guard preventing regressions to retired product-alias pockets (U7)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("core", "monitor", "x_monitor")

# Explicit narrow allowlists (U7):
# 1. merge_dossiers() skips historical frozen pulse-release-alias-v1 claims during merges.
ALLOW_RETIRED_RELEASE_ALIAS_VERSION = frozenset(
    {
        ("core/product_release_pipeline.py", "merge_dossiers"),
    }
)
# 2. review_catalog_mapping() explicitly raises ValueError when callers pass 'aliases'.
ALLOW_MAPPING_ALIASES_METADATA = frozenset(
    {
        ("core/collection_identity.py", "review_catalog_mapping"),
    }
)
# 3. Verified UI search/catalog export sites allowed to use direct Product display_name__iregex.
ALLOW_DIRECT_PRODUCT_IREGEX = frozenset(
    {
        "core/product_aliases.py",
        "monitor/single_brand_chart.py",
        "monitor/cycle.py",
        "monitor/trend_narrative_candidates.py",
    }
)

_RETIRED_METADATA_PATTERNS = (
    re.compile(r"""identifier_metadata\s*\[\s*['"]aliases['"]\s*\]"""),
    re.compile(r"""identifier_metadata\s*\.get\(\s*['"]aliases['"]"""),
    re.compile(r"""identifier_metadata__aliases\b"""),
    re.compile(r"""['"]aliases['"]\s+in\s+identifier_metadata\b"""),
    re.compile(r"""identifier_metadata\s*\?\s*['"]aliases['"]"""),
    re.compile(r"""identifier_metadata\s*->\s*['"]aliases['"]"""),
)


@dataclass(frozen=True)
class HygieneViolation:
    rel_path: str
    line: int
    rule: str
    detail: str


def _enclosing_function_map(tree: ast.AST) -> dict[int, str | None]:
    """Map 1-based line numbers to the innermost enclosing function name (or None)."""
    line_to_func: dict[int, str | None] = {}

    def _visit(node: ast.AST, current_func: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.lineno
            end = getattr(node, "end_lineno", start) or start
            for lineno in range(start, end + 1):
                line_to_func[lineno] = node.name
            for child in ast.iter_child_nodes(node):
                _visit(child, node.name)
        else:
            for child in ast.iter_child_nodes(node):
                _visit(child, current_func)

    _visit(tree, None)
    return line_to_func


def _is_product_objects_filter(call: ast.Call) -> bool:
    """True when AST call is ``Product.objects.filter(...)`` or ``models.Product.objects.filter(...)``."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr == "filter"):
        return False
    objects_attr = func.value
    if not (isinstance(objects_attr, ast.Attribute) and objects_attr.attr == "objects"):
        return False
    owner = objects_attr.value
    if isinstance(owner, ast.Name):
        return owner.id == "Product"
    if isinstance(owner, ast.Attribute):
        return owner.attr == "Product"
    return False


def _call_uses_display_name_iregex(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "display_name__iregex":
            return True
    for node in ast.walk(call):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "display_name__iregex":
                    return True
    return False


def scan_product_alias_hygiene(root: Path = REPO_ROOT) -> list[HygieneViolation]:
    """Scan non-migration runtime Python files under core/, monitor/, and x_monitor/."""
    violations: list[HygieneViolation] = []
    for top in SCAN_ROOTS:
        base = root / top
        if not base.exists():
            continue
        for py_file in sorted(base.rglob("*.py")):
            rel_parts = py_file.relative_to(root).parts
            if "migrations" in rel_parts:
                continue
            rel_path = py_file.relative_to(root).as_posix()
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=rel_path)
            enclosing = _enclosing_function_map(tree)

            for lineno, line_text in enumerate(text.splitlines(), start=1):
                func_name = enclosing.get(lineno)
                if (
                    "pulse-release-alias-v1" in line_text
                    and (rel_path, func_name) not in ALLOW_RETIRED_RELEASE_ALIAS_VERSION
                ):
                    violations.append(
                        HygieneViolation(
                            rel_path=rel_path,
                            line=lineno,
                            rule="retired_release_alias_version",
                            detail=f"Found 'pulse-release-alias-v1' in {func_name or '<module>'}",
                        )
                    )
                if re.search(r"\bsource_alias_products\b", line_text):
                    violations.append(
                        HygieneViolation(
                            rel_path=rel_path,
                            line=lineno,
                            rule="retired_source_alias_products",
                            detail="Found retired symbol 'source_alias_products'",
                        )
                    )
                if re.search(r"\b_save_source_alias\b", line_text):
                    violations.append(
                        HygieneViolation(
                            rel_path=rel_path,
                            line=lineno,
                            rule="retired_save_source_alias",
                            detail="Found retired symbol '_save_source_alias'",
                        )
                    )
                if (
                    any(pat.search(line_text) for pat in _RETIRED_METADATA_PATTERNS)
                    and (rel_path, func_name) not in ALLOW_MAPPING_ALIASES_METADATA
                ):
                    violations.append(
                        HygieneViolation(
                            rel_path=rel_path,
                            line=lineno,
                            rule="retired_mapping_aliases_metadata",
                            detail=f"Found legacy identifier_metadata aliases reference in {func_name or '<module>'}",
                        )
                    )

            if rel_path not in ALLOW_DIRECT_PRODUCT_IREGEX:
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.Call)
                        and _is_product_objects_filter(node)
                        and _call_uses_display_name_iregex(node)
                    ):
                        violations.append(
                            HygieneViolation(
                                rel_path=rel_path,
                                line=node.lineno,
                                rule="direct_product_display_name_iregex",
                                detail="Direct Product.objects.filter(display_name__iregex=...) outside core/product_aliases.py",
                            )
                        )
    return violations


def test_product_aliases_hygiene_clean_codebase():
    violations = scan_product_alias_hygiene(REPO_ROOT)
    assert violations == [], "Product alias hygiene violations found:\n" + "\n".join(
        f"  {v.rel_path}:{v.line} [{v.rule}] {v.detail}" for v in violations
    )


def test_product_aliases_hygiene_catches_synthetic_violations_and_honors_allowlist(tmp_path):
    # 1. Allowlisted sites pass cleanly
    (tmp_path / "core").mkdir()
    (tmp_path / "monitor").mkdir()
    (tmp_path / "core" / "migrations").mkdir()

    (tmp_path / "core" / "product_release_pipeline.py").write_text(
        'def merge_dossiers():\n    return "pulse-release-alias-v1"\n',
        encoding="utf-8",
    )
    (tmp_path / "core" / "collection_identity.py").write_text(
        'def review_catalog_mapping(identifier_metadata):\n'
        '    if identifier_metadata and "aliases" in identifier_metadata:\n'
        '        raise ValueError("retired")\n',
        encoding="utf-8",
    )
    (tmp_path / "monitor" / "single_brand_chart.py").write_text(
        "def ui_search(Product, pat):\n    return Product.objects.filter(display_name__iregex=pat)\n",
        encoding="utf-8",
    )
    # Historical migrations are ignored
    (tmp_path / "core" / "migrations" / "0253_hist.py").write_text(
        'X = "pulse-release-alias-v1"\nY = identifier_metadata["aliases"]\n',
        encoding="utf-8",
    )
    assert scan_product_alias_hygiene(tmp_path) == []

    # 2. Synthetic violations are caught deterministically across every rule
    (tmp_path / "core" / "bad_runtime.py").write_text(
        "def helper(Product, identifier_metadata, pat):\n"
        '    a = "pulse-release-alias-v1"\n'
        "    b = source_alias_products('foo')\n"
        "    c = _save_source_alias()\n"
        '    d = identifier_metadata["aliases"]\n'
        '    e = identifier_metadata.get("aliases")\n'
        "    f = qs.filter(identifier_metadata__aliases=['x'])\n"
        "    g = Product.objects.filter(display_name__iregex=pat)\n"
        "    return (a, b, c, d, e, f, g)\n",
        encoding="utf-8",
    )
    found = scan_product_alias_hygiene(tmp_path)
    rules = {v.rule for v in found}
    assert rules == {
        "retired_release_alias_version",
        "retired_source_alias_products",
        "retired_save_source_alias",
        "retired_mapping_aliases_metadata",
        "direct_product_display_name_iregex",
    }
    assert sum(1 for v in found if v.rule == "retired_mapping_aliases_metadata") == 3
