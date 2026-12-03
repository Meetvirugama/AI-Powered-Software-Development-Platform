"""Modernized Multi-Language Tree-Sitter Parser & Structural CST Fallback.

Replaces the unmaintained `tree_sitter_languages` package with:
1. `tree_sitter_language_pack` (maintained multi-language grammar bundle)
2. Tested per-language Tree-sitter bindings (`tree_sitter_python`, `tree_sitter_javascript`,
   `tree_sitter_typescript`, `tree_sitter_go`, `tree_sitter_rust`, `tree_sitter_java`,
   `tree_sitter_c`, `tree_sitter_cpp`) compatible with Python 3.12+ and `tree-sitter >= 0.23`
3. Deterministic Structural CST fallback (`StructuralSyntaxTree` / `StructuralCSTNode`)
   preserving the Tree-sitter `.root_node` interface, 0-indexed row points (converted to
   1-indexed inclusive ranges by `SymbolExtractor`), and syntax-error detection across all
   eight supported languages when native grammar wheels are absent.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import importlib
import logging
import re
from typing import Any

try:
    import tree_sitter

    HAS_TREE_SITTER = True
except ImportError:
    tree_sitter = None  # type: ignore[assignment]
    HAS_TREE_SITTER = False

try:
    import tree_sitter_language_pack

    HAS_LANGUAGE_PACK = True
except ImportError:
    tree_sitter_language_pack = None  # type: ignore[assignment]
    HAS_LANGUAGE_PACK = False

from .symbols import FileInfo, ParseResult

logger = logging.getLogger(__name__)


def _sanitize_source_text(content: str) -> str:
    """Replace lone UTF-16 surrogates so UTF-8 encoding and AST parsing never crash."""
    if not content:
        return ""
    return content.encode("utf-8", errors="replace").decode("utf-8", errors="replace")


@dataclass
class StructuralCSTNode:
    """Lightweight Tree-sitter-compatible CST node for structural multi-language parsing."""

    type: str
    start_point: tuple[int, int]
    end_point: tuple[int, int]
    text: bytes = b""
    children: list["StructuralCSTNode"] = field(default_factory=list)
    has_error: bool = False


@dataclass
class StructuralSyntaxTree:
    """Lightweight Tree-sitter-compatible syntax tree wrapper."""

    root_node: StructuralCSTNode


SUPPORTED_GRAMMARS: dict[str, str] = {
    "Python": "python",
    "TypeScript": "typescript",
    "JavaScript": "javascript",
    "Java": "java",
    "Go": "go",
    "Rust": "rust",
    "C": "c",
    "C++": "cpp",
}

_LANGUAGE_BINDING_MODULES: dict[str, tuple[str, tuple[str, ...]]] = {
    "python": ("tree_sitter_python", ("language",)),
    "javascript": ("tree_sitter_javascript", ("language",)),
    "typescript": ("tree_sitter_typescript", ("language_typescript", "language")),
    "tsx": ("tree_sitter_typescript", ("language_tsx", "language_typescript", "language")),
    "go": ("tree_sitter_go", ("language",)),
    "rust": ("tree_sitter_rust", ("language",)),
    "java": ("tree_sitter_java", ("language",)),
    "c": ("tree_sitter_c", ("language",)),
    "cpp": ("tree_sitter_cpp", ("language",)),
}


def _strip_comments_and_strings(raw_line: str) -> str:
    """Strip quoted strings/backticks before trailing line comments so URLs stay intact."""
    no_strings = re.sub(r'(["\'`])(?:\\.|(?!\1).)*\1', '""', raw_line)
    return re.sub(r"//.*$", "", no_strings)


def _find_matching_brace_line(lines: list[str], start_idx: int) -> tuple[int, bool]:
    """Find 0-indexed ending line of a brace-delimited block starting at `start_idx`."""
    depth = 0
    opened = False
    for idx in range(start_idx, len(lines)):
        cleaned = _strip_comments_and_strings(lines[idx])
        for ch in cleaned:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth == 0:
                    return idx, False
                if depth < 0:
                    return idx, True
    if opened and depth != 0:
        return len(lines) - 1, True
    return start_idx, False


def _find_js_statement_end(lines: list[str], start_idx: int) -> int:
    """Find 0-indexed ending line of a multiline JS/TS declaration, arrow function, or import."""
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0
    opened = False

    for idx in range(start_idx, len(lines)):
        cleaned = _strip_comments_and_strings(lines[idx])
        for ch in cleaned:
            if ch == "{":
                brace_depth += 1
                opened = True
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == "(":
                paren_depth += 1
                opened = True
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif ch == "[":
                bracket_depth += 1
                opened = True
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)

        if brace_depth == 0 and paren_depth == 0 and bracket_depth == 0:
            stripped = cleaned.strip()
            if opened or stripped.endswith((";", "}")):
                return idx
            # Multi-line RHS continuation ending with =
            if stripped.endswith("=") and idx + 1 < len(lines):
                continue
            return idx

    return start_idx


def _find_delimiter_error(
    content: str,
    line_comment_prefix: str = "//",
    *,
    allow_template_interp: bool = True,
    allow_regex: bool = True,
) -> tuple[int, int, str] | None:
    """Return `(line_1based, col_1based, reason)` for the first delimiter/comment imbalance, or None."""
    n = len(content)
    i = 0
    line = 1
    col = 1
    stack: list[tuple[str, int, int]] = []
    # Track template literal nesting: each entry is brace-depth at `${` entry.
    template_expr_depths: list[int] = []
    in_template = False
    regex_allowed = True

    def _advance(ch: str) -> None:
        nonlocal line, col
        if ch == "\n":
            line += 1
            col = 1
        else:
            col += 1

    while i < n:
        ch = content[i]

        if in_template:
            if ch == "\\" and i + 1 < n:
                _advance(ch)
                _advance(content[i + 1])
                i += 2
                continue
            if allow_template_interp and ch == "$" and i + 1 < n and content[i + 1] == "{":
                template_expr_depths.append(len(stack))
                stack.append(("{", line, col + 1))
                in_template = False
                regex_allowed = True
                _advance("$")
                _advance("{")
                i += 2
                continue
            if ch == "`":
                in_template = False
                regex_allowed = False
                _advance(ch)
                i += 1
                continue
            _advance(ch)
            i += 1
            continue

        # Line comment (// ...)
        if line_comment_prefix and content.startswith(line_comment_prefix, i):
            while i < n and content[i] != "\n":
                _advance(content[i])
                i += 1
            continue

        # Block comment (/* ... */)
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            start_l, start_c = line, col
            _advance("/")
            _advance("*")
            i += 2
            closed = False
            while i < n:
                if content[i] == "*" and i + 1 < n and content[i + 1] == "/":
                    _advance("*")
                    _advance("/")
                    i += 2
                    closed = True
                    break
                _advance(content[i])
                i += 1
            if not closed:
                return (start_l, start_c, f"Unterminated block comment starting at line {start_l}")
            continue

        # Regex literal (/pattern/flags) in JS/TS
        if allow_regex and ch == "/" and regex_allowed and (i + 1 < n and content[i + 1] not in ("/", "*")):
            j = i + 1
            in_char_class = False
            found_end = False
            while j < n:
                rc = content[j]
                if rc == "\n":
                    break
                if rc == "\\" and j + 1 < n and content[j + 1] != "\n":
                    j += 2
                    continue
                if rc == "[":
                    in_char_class = True
                elif rc == "]" and in_char_class:
                    in_char_class = False
                elif rc == "/" and not in_char_class:
                    found_end = True
                    j += 1
                    while j < n and content[j].isalpha():
                        j += 1
                    break
                j += 1
            if found_end:
                while i < j:
                    _advance(content[i])
                    i += 1
                regex_allowed = False
                continue

        # Quoted strings ('...' or "...")
        if ch in ("'", '"'):
            quote = ch
            _advance(ch)
            i += 1
            while i < n:
                sc = content[i]
                if sc == "\\" and i + 1 < n:
                    _advance(sc)
                    _advance(content[i + 1])
                    i += 2
                    continue
                if sc == quote:
                    _advance(sc)
                    i += 1
                    break
                if sc == "\n":
                    break
                _advance(sc)
                i += 1
            regex_allowed = False
            continue

        # Template literal start (`...`)
        if ch == "`":
            in_template = True
            _advance(ch)
            i += 1
            continue

        if ch in ("{", "("):
            stack.append((ch, line, col))
            regex_allowed = True
        elif ch == "}":
            if not stack or stack[-1][0] != "{":
                return (line, col, f"Unexpected closing '}}' at line {line}")
            stack.pop()
            if template_expr_depths and len(stack) == template_expr_depths[-1]:
                template_expr_depths.pop()
                in_template = True
            regex_allowed = False
        elif ch == ")":
            if not stack or stack[-1][0] != "(":
                return (line, col, f"Unexpected closing ')' at line {line}")
            stack.pop()
            regex_allowed = False
        elif content.startswith("%%%", i) or content.startswith("<<<", i):
            return (line, col, f"Invalid syntax marker at line {line}")
        elif ch in ("=", "[", ":", ";", ",", "!", "&", "|", "?", "+", "-", "*", "%", "^", "<", ">"):
            regex_allowed = True
        elif not ch.isspace():
            regex_allowed = False

        _advance(ch)
        i += 1

    if stack:
        opener, open_line, open_col = stack[-1]
        return (open_line, open_col, f"Unclosed '{opener}' opened at line {open_line}")
    return None


def _check_balanced_delimiters(content: str, line_comment_prefix: str = "//") -> bool:
    """Return True if source text has unbalanced braces/parentheses or incomplete syntax markers."""
    return _find_delimiter_error(content, line_comment_prefix=line_comment_prefix) is not None


def _build_structural_cst(ts_lang_name: str, content: str) -> tuple[StructuralSyntaxTree, bool]:
    """Construct a Tree-sitter-compatible CST for Go, Rust, Java, C, C++, JS, TS, or Python."""
    lines = content.splitlines()
    total_lines = len(lines)
    children: list[StructuralCSTNode] = []

    if ts_lang_name == "python":
        has_err = False
        try:
            ast.parse(content)
        except SyntaxError:
            has_err = True
        root = StructuralCSTNode(
            type="module",
            start_point=(0, 0),
            end_point=(max(0, total_lines - 1), 0),
            text=content.encode("utf-8", errors="replace"),
            children=children,
            has_error=has_err,
        )
        return StructuralSyntaxTree(root_node=root), has_err

    del_err = _find_delimiter_error(
        content,
        allow_template_interp=ts_lang_name in ("javascript", "typescript"),
        allow_regex=ts_lang_name in ("javascript", "typescript"),
    )
    has_syntax_err = del_err is not None

    def _make_ident(name: str, row: int, kind: str = "identifier") -> StructuralCSTNode:
        return StructuralCSTNode(
            type=kind,
            start_point=(row, 0),
            end_point=(row, len(name)),
            text=name.encode("utf-8", errors="replace"),
        )

    i = 0
    while i < total_lines:
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*")):
            i += 1
            continue

        # ── Go ──────────────────────────────────────────────────────────────
        if ts_lang_name == "go":
            if stripped.startswith("import "):
                end_row, err = (_find_matching_brace_line(lines, i) if "{" in stripped else (i, False))
                if "(" in stripped and ")" not in stripped:
                    end_row = i
                    for j in range(i + 1, total_lines):
                        if ")" in lines[j]:
                            end_row = j
                            break
                children.append(
                    StructuralCSTNode(
                        type="import_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                    )
                )
                i = end_row + 1
                continue

            m_type = re.match(r"^type\s+([A-Za-z_]\w*)\s+(struct|interface)\b", stripped)
            if m_type:
                t_name, t_kind = m_type.group(1), m_type.group(2)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                node_type = "interface_declaration" if t_kind == "interface" else "class_declaration"
                children.append(
                    StructuralCSTNode(
                        type=node_type,
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(t_name, i, "type_identifier")],
                    )
                )
                i = end_row + 1
                continue

            m_method = re.match(r"^func\s*\([^)]+\)\s*([A-Za-z_]\w*)\s*\(", stripped)
            if m_method:
                m_name = m_method.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="method_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(m_name, i, "field_identifier")],
                    )
                )
                i = end_row + 1
                continue

            m_func = re.match(r"^func\s+([A-Za-z_]\w*)\s*\(", stripped)
            if m_func:
                f_name = m_func.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="function_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(f_name, i)],
                    )
                )
                i = end_row + 1
                continue

            m_const = re.match(r"^(?:const|var)\s+([A-Za-z_]\w*)\b", stripped)
            if m_const:
                c_name = m_const.group(1)
                children.append(
                    StructuralCSTNode(
                        type="assignment",
                        start_point=(i, 0),
                        end_point=(i, len(raw_line)),
                        text=raw_line.encode("utf-8", errors="replace"),
                        children=[_make_ident(c_name, i)],
                    )
                )

        # ── Rust ────────────────────────────────────────────────────────────
        elif ts_lang_name == "rust":
            if stripped.startswith(("use ", "pub use ")):
                children.append(
                    StructuralCSTNode(
                        type="import_statement",
                        start_point=(i, 0),
                        end_point=(i, len(raw_line)),
                        text=raw_line.encode("utf-8", errors="replace"),
                    )
                )
                i += 1
                continue

            m_trait = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_]\w*)", stripped)
            if m_trait:
                t_name = m_trait.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="interface_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(t_name, i, "type_identifier")],
                    )
                )
                i = end_row + 1
                continue

            m_struct = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum)\s+([A-Za-z_]\w*)", stripped)
            if m_struct:
                s_name = m_struct.group(1)
                end_row, err = (_find_matching_brace_line(lines, i) if "{" in stripped else (i, False))
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="class_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(s_name, i, "type_identifier")],
                    )
                )
                i = end_row + 1
                continue

            m_impl = re.match(
                r"^impl(?:\s*<[^>]*>)?\s+(?:([A-Za-z_]\w*)\s+for\s+)?([A-Za-z_]\w*)",
                stripped,
            )
            if m_impl:
                impl_target = m_impl.group(2)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                impl_children: list[StructuralCSTNode] = [_make_ident(impl_target, i, "type_identifier")]
                k = i + 1
                while k < end_row:
                    k_strip = lines[k].strip()
                    m_fn_in = re.match(
                        r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]",
                        k_strip,
                    )
                    if m_fn_in:
                        fn_name = m_fn_in.group(1)
                        fn_end, fn_err = (
                            _find_matching_brace_line(lines, k)
                            if "{" in k_strip or (k + 1 <= end_row and "{" in lines[min(k + 1, end_row)])
                            else (k, False)
                        )
                        fn_end = min(fn_end, end_row)
                        has_syntax_err = has_syntax_err or fn_err
                        impl_children.append(
                            StructuralCSTNode(
                                type="method_declaration",
                                start_point=(k, 0),
                                end_point=(fn_end, len(lines[fn_end])),
                                text="\n".join(lines[k : fn_end + 1]).encode("utf-8", errors="replace"),
                                children=[_make_ident(fn_name, k)],
                            )
                        )
                        k = fn_end + 1
                        continue
                    k += 1
                children.append(
                    StructuralCSTNode(
                        type="impl_item",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=impl_children,
                    )
                )
                i = end_row + 1
                continue

            m_fn = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*[<(]", stripped)
            if m_fn:
                fn_name = m_fn.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="function_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(fn_name, i)],
                    )
                )
                i = end_row + 1
                continue

            m_const = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?(?:const|static)\s+([A-Za-z_]\w*)\s*:", stripped)
            if m_const:
                children.append(
                    StructuralCSTNode(
                        type="assignment",
                        start_point=(i, 0),
                        end_point=(i, len(raw_line)),
                        text=raw_line.encode("utf-8", errors="replace"),
                        children=[_make_ident(m_const.group(1), i)],
                    )
                )

        # ── Java ────────────────────────────────────────────────────────────
        elif ts_lang_name == "java":
            if stripped.startswith("import "):
                children.append(
                    StructuralCSTNode(
                        type="import_statement",
                        start_point=(i, 0),
                        end_point=(i, len(raw_line)),
                        text=raw_line.encode("utf-8", errors="replace"),
                    )
                )
                i += 1
                continue

            m_iface = re.match(
                r"^(?:public\s+|protected\s+|private\s+|abstract\s+)*interface\s+([A-Za-z_]\w*)",
                stripped,
            )
            if m_iface:
                iface_name = m_iface.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="interface_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(iface_name, i)],
                    )
                )
                i = end_row + 1
                continue

            m_cls = re.match(
                r"^(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+|static\s+)*(?:class|enum)\s+([A-Za-z_]\w*)",
                stripped,
            )
            if m_cls:
                cls_name = m_cls.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                cls_children: list[StructuralCSTNode] = [_make_ident(cls_name, i)]
                k = i + 1
                while k < end_row:
                    k_strip = lines[k].strip()
                    if not k_strip or k_strip.startswith(("//", "@", "/*", "*")):
                        k += 1
                        continue
                    m_const = re.match(
                        r"^(?:public|protected|private)\s+static\s+final\s+[\w<>[\]]+\s+([A-Za-z_]\w*)\s*=",
                        k_strip,
                    )
                    if m_const:
                        cls_children.append(
                            StructuralCSTNode(
                                type="assignment",
                                start_point=(k, 0),
                                end_point=(k, len(lines[k])),
                                text=lines[k].encode("utf-8", errors="replace"),
                                children=[_make_ident(m_const.group(1), k)],
                            )
                        )
                        k += 1
                        continue
                    m_meth = re.match(
                        r"^(?:public|protected|private|static|final|synchronized|abstract|\s)+[\w<>[\], ?]+\s+([A-Za-z_]\w*)\s*\([^)]*\)\s*(?:throws\s+[\w,\s]+)?\{",
                        k_strip,
                    ) or re.match(
                        rf"^(?:public|protected|private)\s+({re.escape(cls_name)})\s*\([^)]*\)\s*\{{",
                        k_strip,
                    )
                    if m_meth:
                        m_name = m_meth.group(1)
                        m_end, m_err = _find_matching_brace_line(lines, k)
                        m_end = min(m_end, end_row)
                        has_syntax_err = has_syntax_err or m_err
                        cls_children.append(
                            StructuralCSTNode(
                                type="method_declaration",
                                start_point=(k, 0),
                                end_point=(m_end, len(lines[m_end])),
                                text="\n".join(lines[k : m_end + 1]).encode("utf-8", errors="replace"),
                                children=[_make_ident(m_name, k)],
                            )
                        )
                        k = m_end + 1
                        continue
                    k += 1
                children.append(
                    StructuralCSTNode(
                        type="class_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=cls_children,
                    )
                )
                i = end_row + 1
                continue

        # ── C and C++ ───────────────────────────────────────────────────────
        elif ts_lang_name in ("c", "cpp"):
            if stripped.startswith("#include"):
                children.append(
                    StructuralCSTNode(
                        type="import_statement",
                        start_point=(i, 0),
                        end_point=(i, len(raw_line)),
                        text=raw_line.encode("utf-8", errors="replace"),
                    )
                )
                i += 1
                continue

            m_def = re.match(r"^#define\s+([A-Za-z_]\w*)\b", stripped)
            if m_def:
                children.append(
                    StructuralCSTNode(
                        type="assignment",
                        start_point=(i, 0),
                        end_point=(i, len(raw_line)),
                        text=raw_line.encode("utf-8", errors="replace"),
                        children=[_make_ident(m_def.group(1), i)],
                    )
                )
                i += 1
                continue

            if stripped.startswith("namespace ") and "{" in stripped:
                i += 1
                continue

            m_cls_cpp = re.match(r"^(?:typedef\s+)?(?:class|struct)\s+([A-Za-z_]\w*)", stripped)
            if m_cls_cpp and ("{" in stripped or (i + 1 < total_lines and "{" in lines[i + 1])):
                c_name = m_cls_cpp.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                cls_children: list[StructuralCSTNode] = [_make_ident(c_name, i, "type_identifier")]
                k = i + 1
                while k < end_row:
                    k_strip = lines[k].strip()
                    if not k_strip or k_strip.startswith(("//", "public:", "private:", "protected:")):
                        k += 1
                        continue
                    m_cpp_meth = re.match(
                        r"^(?:virtual\s+|static\s+|inline\s+|explicit\s+|const\s+)*(?:[\w:<>&*]+\s+)?([A-Za-z_~]\w*)\s*\([^;]*\)\s*(?:const\s*)?(?::\s*[^{]+)?\{",
                        k_strip,
                    )
                    if m_cpp_meth and m_cpp_meth.group(1) not in ("if", "for", "while", "switch"):
                        m_name = m_cpp_meth.group(1)
                        m_end, m_err = _find_matching_brace_line(lines, k)
                        m_end = min(m_end, end_row)
                        has_syntax_err = has_syntax_err or m_err
                        cls_children.append(
                            StructuralCSTNode(
                                type="method_definition",
                                start_point=(k, 0),
                                end_point=(m_end, len(lines[m_end])),
                                text="\n".join(lines[k : m_end + 1]).encode("utf-8", errors="replace"),
                                children=[_make_ident(m_name, k)],
                            )
                        )
                        k = m_end + 1
                        continue
                    k += 1
                children.append(
                    StructuralCSTNode(
                        type="class_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=cls_children,
                    )
                )
                i = end_row + 1
                continue

            m_c_fn = re.match(
                r"^(?:static\s+|inline\s+|extern\s+|const\s+|struct\s+)*[\w:*&<>]+\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)\s*\([^;]*\)\s*(?:const\s*)?\{",
                stripped,
            )
            if m_c_fn and m_c_fn.group(1) not in ("if", "for", "while", "switch"):
                raw_fn_name = m_c_fn.group(1)
                fn_name = raw_fn_name.split("::")[-1]
                node_t = "method_definition" if "::" in raw_fn_name else "function_definition"
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type=node_t,
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(fn_name, i)],
                    )
                )
                i = end_row + 1
                continue

        # ── JavaScript and TypeScript ───────────────────────────────────────
        elif ts_lang_name in ("javascript", "typescript"):
            if stripped.startswith("import ") or re.match(
                r"^(?:const|let|var)\s+.+=\s*require\s*\(", stripped
            ):
                end_row = _find_js_statement_end(lines, i)
                children.append(
                    StructuralCSTNode(
                        type="import_statement",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                    )
                )
                i = end_row + 1
                continue

            m_ts_iface = re.match(
                r"^(?:export\s+)?(?:default\s+)?interface\s+([A-Za-z_$][\w$]*)",
                stripped,
            )
            if m_ts_iface:
                iface_name = m_ts_iface.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="interface_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(iface_name, i, "type_identifier")],
                    )
                )
                i = end_row + 1
                continue

            m_ts_cls = re.match(
                r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)",
                stripped,
            )
            if m_ts_cls:
                cls_name = m_ts_cls.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                cls_children: list[StructuralCSTNode] = [_make_ident(cls_name, i, "type_identifier")]
                k = i + 1
                while k < end_row:
                    k_strip = lines[k].strip()
                    if not k_strip or k_strip.startswith(("//", "/*", "*", "@")):
                        k += 1
                        continue
                    m_ts_meth = re.match(
                        r"^(?:public\s+|protected\s+|private\s+|readonly\s+|static\s+|async\s+|override\s+|abstract\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::\s*[^{=;]+)?\{",
                        k_strip,
                    )
                    if m_ts_meth and m_ts_meth.group(1) not in (
                        "if",
                        "for",
                        "while",
                        "switch",
                        "catch",
                        "function",
                    ):
                        m_name = m_ts_meth.group(1)
                        m_end, m_err = _find_matching_brace_line(lines, k)
                        m_end = min(m_end, end_row)
                        has_syntax_err = has_syntax_err or m_err
                        cls_children.append(
                            StructuralCSTNode(
                                type="method_definition",
                                start_point=(k, 0),
                                end_point=(m_end, len(lines[m_end])),
                                text="\n".join(lines[k : m_end + 1]).encode("utf-8", errors="replace"),
                                children=[_make_ident(m_name, k, "property_identifier")],
                            )
                        )
                        k = m_end + 1
                        continue
                    k += 1
                children.append(
                    StructuralCSTNode(
                        type="class_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=cls_children,
                    )
                )
                i = end_row + 1
                continue

            m_ts_fn = re.match(
                r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\(",
                stripped,
            )
            if m_ts_fn:
                fn_name = m_ts_fn.group(1)
                end_row, err = _find_matching_brace_line(lines, i)
                has_syntax_err = has_syntax_err or err
                children.append(
                    StructuralCSTNode(
                        type="function_declaration",
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text="\n".join(lines[i : end_row + 1]).encode("utf-8", errors="replace"),
                        children=[_make_ident(fn_name, i)],
                    )
                )
                i = end_row + 1
                continue

            m_ts_const = re.match(
                r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?!require\s*\()",
                stripped,
            )
            if m_ts_const and not stripped.startswith("module.exports"):
                c_name = m_ts_const.group(1)
                end_row = _find_js_statement_end(lines, i)
                stmt_text = "\n".join(lines[i : end_row + 1])
                is_fn_expr = bool(re.search(r"=>|\bfunction\b\s*\(", stripped)) or bool(
                    re.search(r"\)\s*(?::[^=]+)?=>", stmt_text)
                )
                node_t = "function_declaration" if is_fn_expr else "assignment"
                children.append(
                    StructuralCSTNode(
                        type=node_t,
                        start_point=(i, 0),
                        end_point=(end_row, len(lines[end_row])),
                        text=stmt_text.encode("utf-8", errors="replace"),
                        children=[_make_ident(c_name, i)],
                    )
                )
                i = end_row + 1
                continue

        i += 1

    root = StructuralCSTNode(
        type="program",
        start_point=(0, 0),
        end_point=(max(0, total_lines - 1), 0),
        text=content.encode("utf-8", errors="replace"),
        children=children,
        has_error=has_syntax_err,
    )
    return StructuralSyntaxTree(root_node=root), has_syntax_err


class Parser:
    """Multi-language AST/CST parser using tree-sitter-language-pack, native bindings, and structural CST fallback."""

    def __init__(self) -> None:
        self.language_map: dict[str, str] = {
            "Python": "python",
            "TypeScript": "typescript",
            "JavaScript": "javascript",
            "Java": "java",
            "Go": "go",
            "Rust": "rust",
            "C": "c",
            "C++": "cpp",
        }
        self._parser_cache: dict[str, tuple[Any, str]] = {}

    def is_language_supported(self, language: str) -> bool:
        """Return True if language is in the recognized grammar mapping."""
        return language in self.language_map

    def _load_tree_sitter_parser(self, ts_lang_name: str, is_tsx_file: bool = False) -> tuple[Any | None, str | None]:
        """Load a compiled tree-sitter Parser from `tree_sitter_language_pack` or individual language bindings."""
        if not HAS_TREE_SITTER or tree_sitter is None:
            return None, None

        cache_key = "tsx" if (ts_lang_name == "typescript" and is_tsx_file) else ts_lang_name
        if cache_key in self._parser_cache:
            return self._parser_cache[cache_key]

        # 1. Primary: tree_sitter_language_pack
        if HAS_LANGUAGE_PACK and tree_sitter_language_pack is not None:
            try:
                if hasattr(tree_sitter_language_pack, "get_parser"):
                    parser = tree_sitter_language_pack.get_parser(cache_key)
                    if parser is not None:
                        self._parser_cache[cache_key] = (parser, "tree_sitter_language_pack")
                        return parser, "tree_sitter_language_pack"
            except Exception as exc:
                logger.debug("tree_sitter_language_pack.get_parser failed for %s: %s", cache_key, exc)
            try:
                if hasattr(tree_sitter_language_pack, "get_language"):
                    lang_obj = tree_sitter_language_pack.get_language(cache_key)
                    if lang_obj is not None:
                        try:
                            parser = tree_sitter.Parser(lang_obj)
                        except TypeError:
                            parser = tree_sitter.Parser()
                            parser.set_language(lang_obj)
                        self._parser_cache[cache_key] = (parser, "tree_sitter_language_pack")
                        return parser, "tree_sitter_language_pack"
            except Exception as exc:
                logger.debug("tree_sitter_language_pack.get_language failed for %s: %s", cache_key, exc)

        # 2. Secondary: Individual maintained tree_sitter_<lang> binding packages
        mod_spec = _LANGUAGE_BINDING_MODULES.get(cache_key)
        if mod_spec is not None:
            mod_name, factory_names = mod_spec
            try:
                mod = importlib.import_module(mod_name)
                capsule = None
                for fn_name in factory_names:
                    fn = getattr(mod, fn_name, None)
                    if callable(fn):
                        capsule = fn()
                        break
                if capsule is not None:
                    try:
                        language = tree_sitter.Language(capsule)
                    except TypeError:
                        language = capsule
                    try:
                        parser = tree_sitter.Parser(language)
                    except TypeError:
                        parser = tree_sitter.Parser()
                        parser.set_language(language)
                    self._parser_cache[cache_key] = (parser, mod_name)
                    return parser, mod_name
            except Exception as exc:
                logger.debug("Individual tree-sitter binding failed for %s (%s): %s", mod_name, cache_key, exc)

        return None, None

    def get_grammar_status(self) -> dict[str, dict[str, Any]]:
        """Report grammar loading backend and availability for all 8 supported languages."""
        report: dict[str, dict[str, Any]] = {}
        for display_name, ts_name in self.language_map.items():
            ts_parser, backend_name = self._load_tree_sitter_parser(ts_name)
            report[display_name] = {
                "ts_language": ts_name,
                "native_tree_sitter_loaded": ts_parser is not None,
                "active_backend": backend_name or "structural_cst_fallback",
                "is_supported": True,
            }
        return report

    def parse_with_status(self, file_info: FileInfo, content: str) -> ParseResult:
        """Parse source content and return a structured ParseResult with explicit status."""
        safe_content = _sanitize_source_text(content or "")
        ts_lang_name = self.language_map.get(file_info.language)
        if not ts_lang_name:
            logger.warning(f"Unsupported language: {file_info.language}")
            return ParseResult(
                success=False,
                language=file_info.language,
                is_supported=False,
                error_message=f"Unsupported language: {file_info.language}",
                grammar_backend=None,
            )

        is_tsx_file = file_info.path.lower().endswith((".tsx", ".jsx"))
        ts_parser, backend_name = self._load_tree_sitter_parser(ts_lang_name, is_tsx_file=is_tsx_file)
        if ts_parser is not None:
            try:
                tree = ts_parser.parse(safe_content.encode("utf-8", errors="replace"))
                has_syntax_errors = bool(tree.root_node.has_error)
                err_line: int | None = None
                err_end_line: int | None = None
                err_col: int | None = None
                err_snippet: str | None = None
                err_msg: str | None = None
                if has_syntax_errors:
                    err_node = self._find_first_syntax_error_node(tree.root_node)
                    if err_node is not None:
                        err_line = err_node.start_point[0] + 1
                        err_end_line = max(err_line, err_node.end_point[0] + 1)
                        err_col = err_node.start_point[1] + 1
                        src_lines = safe_content.splitlines()
                        if 1 <= err_line <= len(src_lines):
                            err_snippet = src_lines[err_line - 1].strip()
                        err_msg = f"Syntax error near line {err_line}: unexpected or incomplete syntax"
                    else:
                        err_msg = "Syntax errors detected in source code"
                return ParseResult(
                    success=True,
                    tree=tree,
                    language=file_info.language,
                    is_supported=True,
                    has_syntax_errors=has_syntax_errors,
                    error_message=err_msg,
                    grammar_backend=backend_name,
                    syntax_error_line=err_line,
                    syntax_error_end_line=err_end_line,
                    syntax_error_column=err_col,
                    syntax_error_snippet=err_snippet,
                )
            except Exception as e:
                logger.debug(f"Tree-sitter parse fallback for {file_info.path}: {e}")

        # Fallback AST / Structural CST parser when native grammar wheel is unavailable
        if ts_lang_name == "python":
            try:
                ast_tree = ast.parse(safe_content)
                return ParseResult(
                    success=True,
                    tree=ast_tree,
                    language=file_info.language,
                    is_supported=True,
                    has_syntax_errors=False,
                    error_message=None,
                    grammar_backend="python_ast",
                )
            except SyntaxError as syn_err:
                return ParseResult(
                    success=True,
                    tree=None,
                    language=file_info.language,
                    is_supported=True,
                    has_syntax_errors=True,
                    error_message=f"Syntax errors detected in source code: {syn_err.msg}",
                    grammar_backend="python_ast",
                )

        if ts_lang_name in ("javascript", "typescript", "go", "rust", "java", "c", "cpp"):
            cst_tree, has_err = _build_structural_cst(ts_lang_name, safe_content)
            del_err = (
                _find_delimiter_error(
                    safe_content,
                    allow_template_interp=ts_lang_name in ("javascript", "typescript"),
                    allow_regex=ts_lang_name in ("javascript", "typescript"),
                )
                if has_err
                else None
            )
            err_line = del_err[0] if del_err else None
            err_col = del_err[1] if del_err else None
            err_reason = del_err[2] if del_err else ("Syntax errors detected in source code" if has_err else None)
            src_lines = safe_content.splitlines()
            err_snippet = (
                src_lines[err_line - 1].strip()
                if err_line and 1 <= err_line <= len(src_lines)
                else None
            )
            return ParseResult(
                success=True,
                tree=cst_tree,
                language=file_info.language,
                is_supported=True,
                has_syntax_errors=has_err,
                error_message=err_reason,
                grammar_backend="structural_cst_fallback",
                syntax_error_line=err_line,
                syntax_error_end_line=err_line,
                syntax_error_column=err_col,
                syntax_error_snippet=err_snippet,
            )

        return ParseResult(
            success=False,
            language=file_info.language,
            is_supported=True,
            error_message=f"Could not load parser grammar for {ts_lang_name}",
            grammar_backend=None,
        )

    @staticmethod
    def _find_first_syntax_error_node(root_node: Any) -> Any | None:
        """Locate the first ERROR or MISSING Tree-sitter node with concrete coordinates."""
        stack = [root_node]
        visited = 0
        while stack and visited < 50_000:
            node = stack.pop()
            visited += 1
            if getattr(node, "type", None) == "ERROR" or getattr(node, "is_missing", False):
                return node
            children = getattr(node, "children", None) or []
            has_err_child = any(getattr(c, "has_error", False) for c in children)
            if getattr(node, "has_error", False) and not has_err_child:
                return node
            for child in reversed(children):
                if getattr(child, "has_error", False):
                    stack.append(child)
        return None

    def parse(self, file_info: FileInfo, content: str) -> Any | None:
        """Parse source content into a concrete syntax tree, returning None on failure."""
        result = self.parse_with_status(file_info, content)
        if not result.success:
            return None
        if hasattr(result.tree, "root_node"):
            return result.tree
        return None


def get_grammar_status() -> dict[str, dict[str, Any]]:
    """Return module-level grammar availability and backend status for all 8 supported languages."""
    return Parser().get_grammar_status()

