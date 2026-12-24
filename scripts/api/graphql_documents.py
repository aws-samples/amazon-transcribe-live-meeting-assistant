#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Find every GraphQL operation document embedded in the repository's source.

The REST dispatcher (``lma_api.dispatcher``) serves one root field per request
(``POST /op/<field>``). The clients that are to keep their ``graphql(query,
variables)`` call shape when they move to it -- the web UI and the backends,
which still call AppSync -- will read the root field and its arguments from the
document, and will refuse a document that selects more than one root field,
aliases it or spreads a fragment at the root.
``lma-ai-stack/test/test_graphql_documents.py`` uses this module to hold every
document in the repository to that.

A document is any string literal whose text starts with ``query``, ``mutation``
or ``subscription`` followed by an optional name and ``(`` or ``{``:

* Python: every string constant and f-string (read with ``ast``, so implicit
  concatenation is joined as Python joins it); an f-string's interpolations are
  read as the placeholder name ``__interp__``;
* JavaScript and TypeScript: template literals and quoted strings, a template
  literal's ``${...}`` read as ``__interp__``;
* Swift and C#: quoted and triple-quoted strings.

Usage::

    python3 scripts/api/graphql_documents.py           # list the documents
    python3 scripts/api/graphql_documents.py --report  # documents breaking the rule
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLACEHOLDER = "__interp__"

SUFFIXES = {
    ".py": "python",
    ".js": "js",
    ".jsx": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".ts": "js",
    ".tsx": "js",
    ".swift": "c",
    ".cs": "c",
}
#: Paths never scanned: vendored or built code.
EXCLUDED_PARTS = frozenset({"node_modules", "dist", "build", ".aws-sam", "__pycache__"})
#: Unit test sources quote fragments of documents to assert on, and send none;
#: the integration tests (integ-tests/) send theirs and are scanned.
UNIT_TEST_DIRS = ("lma-ai-stack/test/",)
UNIT_TEST_NAME = re.compile(
    r"(^test_.*\.py$|^conftest\.py$|\.test\.[cm]?[jt]sx?$|\.spec\.[jt]sx?$)"
)

_START = re.compile(r"^\s*(query|mutation|subscription)\b\s*[A-Za-z_]?\w*\s*[({]", re.S)
_C_TRIPLE = re.compile(r'"""(.*?)"""', re.S)
_C_QUOTED = re.compile(r'@?"((?:[^"\\\n]|\\.)*)"')


@dataclass(frozen=True)
class Document:
    path: str
    line: int
    text: str

    @property
    def label(self) -> str:
        return f"{self.path}:{self.line}"

    @property
    def name(self) -> str:
        """The operation name, or ``anonymous``: with the path, a key that does
        not move when lines are added above the document."""
        match = re.match(r"\s*(?:query|mutation|subscription)\s+([A-Za-z_]\w*)", self.text)
        return match.group(1) if match else "anonymous"


def _is_document(text: str) -> bool:
    return bool(_START.match(text))


def _py_string(node) -> str | None:
    """The text a string expression builds, a non-string part read as the
    placeholder; None when ``node`` is not a string expression."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(value.value) if isinstance(value, ast.Constant) else PLACEHOLDER
            for value in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _py_string(node.left), _py_string(node.right)
        if left is None and right is None:
            return None
        return (PLACEHOLDER if left is None else left) + (PLACEHOLDER if right is None else right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        left = _py_string(node.left)
        if left is None:
            return None
        return re.sub(r"%(\([^)]*\))?[sdr]", PLACEHOLDER, left).replace("%%", "%")
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        template = _py_string(node.func.value)
        if template is None:
            return None
        template = re.sub(r"(?<!\{)\{[^{}]*\}(?!\})", PLACEHOLDER, template)
        return template.replace("{{", "{").replace("}}", "}")
    return None


def _python_strings(source: str):
    """Each outermost string expression of a Python source, with its line."""
    pending = [ast.parse(source)]
    while pending:
        node = pending.pop()
        text = _py_string(node) if isinstance(node, ast.expr) else None
        if text is not None:
            yield node.lineno, text
            continue
        pending.extend(ast.iter_child_nodes(node))


def _line_of(source: str, offset: int) -> int:
    return source.count("\n", 0, offset) + 1


def _strip_js_comments(source: str) -> str:
    # Keep offsets: blank comments rather than removing them.
    def blank(match: re.Match) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    source = re.sub(r"/\*.*?\*/", blank, source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", blank, source)


_JS_TOKEN = re.compile(
    r"`(?P<t>(?:[^`\\]|\\.)*)`|'(?P<s>(?:[^'\\\n]|\\.)*)'|\"(?P<d>(?:[^\"\\\n]|\\.)*)\"",
    re.S,
)
#: What may stand between two concatenated string literals: `+`, or `+ name +`.
_JS_JOIN = re.compile(r"^\s*\+\s*$")
_JS_JOIN_VALUE = re.compile(r"^\s*\+\s*[\w.$\[\]()]+\s*\+\s*$")


def _js_literal(match: re.Match) -> str:
    if match.group("t") is not None:
        return re.sub(r"\$\{[^}]*\}", PLACEHOLDER, match.group("t"))
    text = match.group("s") if match.group("s") is not None else match.group("d")
    return text.replace("\\n", "\n").replace("\\'", "'").replace('\\"', '"')


def _joined(source: str, tokens: list[re.Match], literal):
    """Runs of string literals joined by ``+`` (a value between two read as the
    placeholder), each as (line, text)."""
    index = 0
    while index < len(tokens):
        start = tokens[index]
        text = literal(start)
        end = start.end()
        index += 1
        while index < len(tokens):
            gap = source[end : tokens[index].start()]
            if _JS_JOIN.match(gap):
                text += literal(tokens[index])
            elif _JS_JOIN_VALUE.match(gap):
                text += PLACEHOLDER + literal(tokens[index])
            else:
                break
            end = tokens[index].end()
            index += 1
        yield _line_of(source, start.start()), text


def _js_strings(source: str):
    source = _strip_js_comments(source)
    yield from _joined(source, list(_JS_TOKEN.finditer(source)), _js_literal)


def _c_literal(match: re.Match) -> str:
    text = re.sub(r"\\\((?:[^()]|\([^)]*\))*\)", PLACEHOLDER, match.group(1))
    return text.replace('\\"', '"').replace("\\n", "\n")


def _c_strings(source: str):
    for match in _C_TRIPLE.finditer(source):
        yield _line_of(source, match.start()), match.group(1)
    yield from _joined(source, list(_C_QUOTED.finditer(source)), _c_literal)


def tracked_files() -> list[Path]:
    output = subprocess.run(
        ["git", "ls-files"], cwd=REPO, check=True, capture_output=True, text=True
    ).stdout
    files = []
    for line in output.splitlines():
        path = Path(line)
        if path.suffix not in SUFFIXES or EXCLUDED_PARTS & set(path.parts):
            continue
        if line.startswith(UNIT_TEST_DIRS) or (
            UNIT_TEST_NAME.search(path.name) and not line.startswith("integ-tests/")
        ):
            continue
        files.append(path)
    return files


def documents(files: list[Path] | None = None) -> list[Document]:
    """Every GraphQL operation document in the tracked source files."""
    found: list[Document] = []
    for rel in files if files is not None else tracked_files():
        path = REPO / rel
        if not path.is_file():
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"\b(query|mutation|subscription)\b", source):
            continue
        language = SUFFIXES[rel.suffix]
        if language == "python":
            try:
                strings = list(_python_strings(source))
            except SyntaxError:
                continue
        elif language == "js":
            strings = list(_js_strings(source))
        else:
            strings = list(_c_strings(source))
        seen = set()
        for line, text in strings:
            if _is_document(text) and (line, text) not in seen:
                seen.add((line, text))
                found.append(Document(rel.as_posix(), line, text))
    return found


def root_problems(text: str) -> list[str]:
    """Why a document cannot be sent as one REST operation (empty when it can)."""
    from graphql import GraphQLSyntaxError, parse  # noqa: PLC0415
    from graphql.language import (  # noqa: PLC0415
        FieldNode,
        FragmentSpreadNode,
        InlineFragmentNode,
        OperationDefinitionNode,
    )

    # A printf-style slot (``%s``) is filled before the document is sent.
    text = re.sub(r"%(\([^)]*\))?[sdr]", PLACEHOLDER, text)
    try:
        document = parse(text)
    except GraphQLSyntaxError as error:
        return [f"does not parse: {error.message}"]
    operations = [d for d in document.definitions if isinstance(d, OperationDefinitionNode)]
    problems = []
    if len(operations) != 1:
        problems.append(f"holds {len(operations)} operations")
    for operation in operations:
        selections = operation.selection_set.selections
        fields: list = []
        for selection in selections:
            if not isinstance(selection, FieldNode):
                continue
            # An interpolation right after a field without a selection set is
            # that field's selection set (`${field}(input: $input) ${SELECTION}`).
            if (
                selection.name.value == PLACEHOLDER
                and fields
                and fields[-1].selection_set is None
                and not selection.arguments
            ):
                continue
            fields.append(selection)
        if any(isinstance(s, (FragmentSpreadNode, InlineFragmentNode)) for s in selections):
            problems.append("spreads a fragment at the root")
        # A root field named at run time (``${field}(input: $input)``) is still
        # one root field.
        if len(fields) != 1:
            problems.append(f"selects {len(fields)} root fields")
        problems.extend(
            f"aliases root field {s.name.value} as {s.alias.value}" for s in fields if s.alias
        )
        problems.extend(
            f"puts directive @{d.name.value} on the root field"
            for s in fields
            for d in s.directives or []
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--report", action="store_true", help="only documents breaking the rule")
    args = parser.parse_args(argv)
    for document in documents():
        problems = root_problems(document.text)
        if args.report and not problems:
            continue
        print(f"{document.label}: {'; '.join(problems) or 'ok'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
