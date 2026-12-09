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
# 2. review_catalog_mapping() explicitly raises ValueError when callers pass 'aliases',
#    and SourceSubjectMapping.Meta declares ck_mapping_no_legacy_aliases.
ALLOW_MAPPING_ALIASES_METADATA = frozenset(
    {
        ("core/collection_identity.py", "review_catalog_mapping"),
        ("core/models.py", "SourceSubjectMapping.Meta"),
    }
)
# 3. Direct Product display_name__iregex allowlist (currently empty: zero runtime files use it).
ALLOW_DIRECT_PRODUCT_IREGEX: frozenset[str] = frozenset()

_SQL_ALIASES_PATTERNS = (
    re.compile(r"""identifier_metadata\s*\?\s*['"]aliases['"]""", re.DOTALL),
    re.compile(r"""identifier_metadata\s*->>?\s*['"]aliases['"]""", re.DOTALL),
    re.compile(r"""identifier_metadata\s*#>>?\s*['"]\{aliases\}['"]""", re.DOTALL),
)
_QUERY_METHODS = frozenset({"filter", "exclude", "get"})
_META_ACCESS_METHODS = frozenset({"get", "pop", "setdefault"})
_RETIRED_META_KWARG_PREFIXES = (
    "identifier_metadata__aliases",
    "identifier_metadata__has_key",
    "identifier_metadata__has_any_keys",
    "identifier_metadata__has_keys",
    "identifier_metadata__contains",
)


@dataclass(frozen=True)
class HygieneViolation:
    rel_path: str
    line: int
    rule: str
    detail: str


def _enclosing_scope_map(tree: ast.AST) -> dict[int, str | None]:
    """Map 1-based line numbers to the innermost enclosing function or ``Class.SubClass`` scope."""
    line_to_scope: dict[int, str | None] = {}

    def _visit(node: ast.AST, stack: list[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.lineno
            end = getattr(node, "end_lineno", start) or start
            for lineno in range(start, end + 1):
                line_to_scope[lineno] = node.name
            next_stack = [*stack, node.name]
            for child in ast.iter_child_nodes(node):
                _visit(child, next_stack)
        elif isinstance(node, ast.ClassDef):
            next_stack = [*stack, node.name]
            qual = ".".join(next_stack)
            start = node.lineno
            end = getattr(node, "end_lineno", start) or start
            for lineno in range(start, end + 1):
                line_to_scope[lineno] = qual
            for child in ast.iter_child_nodes(node):
                _visit(child, next_stack)
        else:
            for child in ast.iter_child_nodes(node):
                _visit(child, stack)

    _visit(tree, [])
    return line_to_scope


def _is_str_const(node: ast.AST, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def _is_identifier_metadata_expr(node: ast.AST) -> bool:
    """True when ``node`` refers to ``identifier_metadata`` directly, via attr, getattr, or dict.get."""
    if isinstance(node, ast.Name) and node.id == "identifier_metadata":
        return True
    if isinstance(node, ast.Attribute) and node.attr == "identifier_metadata":
        return True
    if isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and _is_str_const(node.args[1], "identifier_metadata")
        ):
            return True
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in _META_ACCESS_METHODS
            and node.args
            and _is_str_const(node.args[0], "identifier_metadata")
        ):
            return True
    return isinstance(node, ast.Subscript) and _is_str_const(node.slice, "identifier_metadata")


def _dict_has_str_key(node: ast.AST, key: str) -> bool:
    if not isinstance(node, ast.Dict):
        return False
    return any(k is not None and _is_str_const(k, key) for k in node.keys)


def _node_mentions_aliases_literal(node: ast.AST) -> bool:
    if _is_str_const(node, "aliases"):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return any(_is_str_const(elt, "aliases") for elt in node.elts)
    if isinstance(node, ast.Dict):
        return _dict_has_str_key(node, "aliases")
    return False


def _product_aliases_in_module(tree: ast.AST) -> set[str]:
    """Collect local symbol names bound to ``Product`` via imports."""
    names = {"Product"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "Product":
                    names.add(alias.asname or alias.name)
    return names


def _is_product_queryset_call(call: ast.Call, product_names: set[str]) -> bool:
    """True when ``call`` is a ``filter``/``exclude``/``get`` rooted at ``<Product>.objects``."""
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr in _QUERY_METHODS):
        return False
    cur: ast.AST = func.value
    while True:
        if isinstance(cur, ast.Attribute) and cur.attr == "objects":
            owner = cur.value
            if isinstance(owner, ast.Name) and owner.id in product_names:
                return True
            return isinstance(owner, ast.Attribute) and owner.attr == "Product"
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute):
            cur = cur.func.value
            continue
        return False


def _is_q_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id == "Q"
    if isinstance(node.func, ast.Attribute):
        return node.func.attr == "Q"
    return False


def _expr_uses_display_name_iregex(node: ast.AST) -> bool:
    """Inspect only direct kwargs, ``**dict`` literals, and boolean ``Q(...)`` expressions."""
    if isinstance(node, ast.Call):
        for kw in node.keywords:
            if kw.arg == "display_name__iregex":
                return True
            if kw.arg is None and _dict_has_str_key(kw.value, "display_name__iregex"):
                return True
        if _is_q_call(node):
            return any(_expr_uses_display_name_iregex(arg) for arg in node.args)
        return False
    if isinstance(node, ast.BinOp):
        return _expr_uses_display_name_iregex(node.left) or _expr_uses_display_name_iregex(node.right)
    if isinstance(node, ast.UnaryOp):
        return _expr_uses_display_name_iregex(node.operand)
    return False


def _filter_call_uses_display_name_iregex(call: ast.Call) -> bool:
    if _expr_uses_display_name_iregex(call):
        return True
    return any(_expr_uses_display_name_iregex(arg) for arg in call.args)


def _check_ast_violations(
    *,
    rel_path: str,
    tree: ast.AST,
    enclosing: dict[int, str | None],
) -> list[HygieneViolation]:
    violations: list[HygieneViolation] = []
    product_names = _product_aliases_in_module(tree)

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)
        scope = enclosing.get(lineno)

        # 1. Retired 'pulse-release-alias-v1' string literal (catches implicit multiline concat; ignores comments)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if (
                "pulse-release-alias-v1" in node.value
                and (rel_path, scope) not in ALLOW_RETIRED_RELEASE_ALIAS_VERSION
            ):
                violations.append(
                    HygieneViolation(
                        rel_path=rel_path,
                        line=lineno,
                        rule="retired_release_alias_version",
                        detail=f"Found 'pulse-release-alias-v1' literal in {scope or '<module>'}",
                    )
                )
            if (
                any(pat.search(node.value) for pat in _SQL_ALIASES_PATTERNS)
                and (rel_path, scope) not in ALLOW_MAPPING_ALIASES_METADATA
            ):
                violations.append(
                    HygieneViolation(
                        rel_path=rel_path,
                        line=lineno,
                        rule="retired_mapping_aliases_metadata",
                        detail=f"Found SQL identifier_metadata aliases operator in {scope or '<module>'}",
                    )
                )

        # 2. Retired helper symbols (name, attribute, or import alias)
        sym_name: str | None = None
        if isinstance(node, ast.Name):
            sym_name = node.id
        elif isinstance(node, ast.Attribute):
            sym_name = node.attr
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.alias)):
            sym_name = node.name
        if sym_name == "source_alias_products":
            violations.append(
                HygieneViolation(
                    rel_path=rel_path,
                    line=lineno,
                    rule="retired_source_alias_products",
                    detail="Found retired symbol 'source_alias_products'",
                )
            )
        elif sym_name == "_save_source_alias":
            violations.append(
                HygieneViolation(
                    rel_path=rel_path,
                    line=lineno,
                    rule="retired_save_source_alias",
                    detail="Found retired symbol '_save_source_alias'",
                )
            )

        # 3. Retired identifier_metadata['aliases'] Python/ORM patterns (AST handles arbitrary multiline)
        meta_violation_detail: str | None = None
        if (
            isinstance(node, ast.Subscript)
            and _is_identifier_metadata_expr(node.value)
            and _is_str_const(node.slice, "aliases")
        ):
            meta_violation_detail = "identifier_metadata['aliases'] subscript"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _META_ACCESS_METHODS
            and _is_identifier_metadata_expr(node.func.value)
            and node.args
            and _is_str_const(node.args[0], "aliases")
        ):
            meta_violation_detail = f"identifier_metadata.{node.func.attr}('aliases')"
        elif isinstance(node, ast.Compare) and _is_str_const(node.left, "aliases"):
            for op, comp in zip(node.ops, node.comparators, strict=True):
                if isinstance(op, (ast.In, ast.NotIn)) and _is_identifier_metadata_expr(comp):
                    meta_violation_detail = "'aliases' membership check on identifier_metadata"
                    break
        elif isinstance(node, ast.keyword) and node.arg is not None:
            if node.arg == "identifier_metadata" and _dict_has_str_key(node.value, "aliases"):
                meta_violation_detail = "identifier_metadata={'aliases': ...} write"
            elif node.arg == "identifier_metadata__aliases":
                meta_violation_detail = "identifier_metadata__aliases ORM lookup"
            elif (
                node.arg in _RETIRED_META_KWARG_PREFIXES
                and _node_mentions_aliases_literal(node.value)
            ):
                meta_violation_detail = f"{node.arg} referencing 'aliases'"

        if (
            meta_violation_detail is not None
            and (rel_path, scope) not in ALLOW_MAPPING_ALIASES_METADATA
        ):
            violations.append(
                HygieneViolation(
                    rel_path=rel_path,
                    line=lineno,
                    rule="retired_mapping_aliases_metadata",
                    detail=f"Found {meta_violation_detail} in {scope or '<module>'}",
                )
            )

        # 4. Direct Product.objects...filter/exclude/get(display_name__iregex=...)
        if (
            rel_path not in ALLOW_DIRECT_PRODUCT_IREGEX
            and isinstance(node, ast.Call)
            and _is_product_queryset_call(node, product_names)
            and _filter_call_uses_display_name_iregex(node)
        ):
            violations.append(
                HygieneViolation(
                    rel_path=rel_path,
                    line=lineno,
                    rule="direct_product_display_name_iregex",
                    detail="Direct Product queryset display_name__iregex outside core/product_aliases.py",
                )
            )

    return violations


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
            enclosing = _enclosing_scope_map(tree)

            violations.extend(
                _check_ast_violations(rel_path=rel_path, tree=tree, enclosing=enclosing)
            )
    return violations


def test_product_aliases_hygiene_clean_codebase():
    violations = scan_product_alias_hygiene(REPO_ROOT)
    assert violations == [], "Product alias hygiene violations found:\n" + "\n".join(
        f"  {v.rel_path}:{v.line} [{v.rule}] {v.detail}" for v in violations
    )


def test_product_aliases_hygiene_catches_synthetic_violations_and_honors_allowlist(tmp_path):
    # 1. Allowlisted sites, comments, migrations, and non-Product subqueries pass cleanly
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
    (tmp_path / "core" / "models.py").write_text(
        "class SourceSubjectMapping:\n"
        "    class Meta:\n"
        '        constraints = [CheckConstraint(condition=~Q(identifier_metadata__has_key="aliases"))]\n',
        encoding="utf-8",
    )
    (tmp_path / "core" / "safe_runtime.py").write_text(
        "# Historical comment mentioning pulse-release-alias-v1 is ignored.\n"
        "def safe_subquery(Product, Brand, pat):\n"
        "    return Product.objects.filter(brand_id__in=Brand.objects.filter(display_name__iregex=pat))\n",
        encoding="utf-8",
    )
    (tmp_path / "core" / "migrations" / "0253_hist.py").write_text(
        'X = "pulse-release-alias-v1"\nY = identifier_metadata["aliases"]\n',
        encoding="utf-8",
    )
    assert scan_product_alias_hygiene(tmp_path) == []

    # 2. Synthetic violations (including multiline, dotted, getattr, aliased import, chained, **dict, SQL)
    (tmp_path / "core" / "bad_runtime.py").write_text(
        "from core.models import Product as ProdModel\n"
        "def helper(mapping, row, qs, pat):\n"
        '    a = ("pulse-release-"\n'
        '         "alias-v1")\n'
        "    b = source_alias_products('foo')\n"
        "    c = _save_source_alias()\n"
        "    d = mapping.identifier_metadata[\n"
        '        "aliases"\n'
        "    ]\n"
        "    e = mapping.identifier_metadata.get(\n"
        '        "aliases"\n'
        "    )\n"
        '    f = "aliases" in mapping.identifier_metadata\n'
        '    g = getattr(mapping, "identifier_metadata", {}).get("aliases")\n'
        '    h = row.get("identifier_metadata", {}).setdefault("aliases", [])\n'
        '    i = qs.filter(identifier_metadata__has_key="aliases")\n'
        '    j = qs.create(identifier_metadata={"aliases": ["org/repo"]})\n'
        '    k = "SELECT 1 FROM t WHERE identifier_metadata\\n  ->> \'aliases\' IS NOT NULL"\n'
        "    l = ProdModel.objects.all().filter(\n"
        "        display_name__iregex=pat\n"
        "    )\n"
        '    m = ProdModel.objects.exclude(**{"display_name__iregex": pat})\n'
        "    return (a, b, c, d, e, f, g, h, i, j, k, l, m)\n",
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
    assert sum(1 for v in found if v.rule == "retired_mapping_aliases_metadata") == 8
    assert sum(1 for v in found if v.rule == "direct_product_display_name_iregex") == 2
