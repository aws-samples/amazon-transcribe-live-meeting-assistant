# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The inline ZipFile code of ImageBootstrapFunction, built from the two sources."""

from pathlib import Path

import pytest
from lma_sdk._core.image_bootstrap import inline

CHECKOUT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def code():
    return inline.build_inline_code(CHECKOUT)


def test_the_code_compiles_and_defines_the_handler(code):
    namespace = {}
    exec(compile(code, "<inline>", "exec"), namespace)  # noqa: S102 - our own generated code
    assert callable(namespace["handler"])
    assert callable(namespace["Copier"])


def test_the_code_is_under_budget_and_ascii(code):
    assert len(code.encode("ascii")) <= inline.INLINE_BUDGET_BYTES


def test_the_code_is_the_sources_without_docstrings(code):
    copier_path, components_path, handler_path = inline.source_paths(CHECKOUT)
    copier_text = copier_path.read_text(encoding="utf-8")
    components_body = inline.without_source_only_imports(components_path.read_text(encoding="utf-8"))
    handler_body = inline.without_source_only_imports(handler_path.read_text(encoding="utf-8"))
    parts = [inline.strip(copier_text), inline.strip(components_body), inline.strip(handler_body)]

    assert code == inline.HEADER + "\n\n".join(parts)
    for part, text in zip(parts, (copier_text, components_body, handler_body)):
        assert inline.reference_tree(part) == inline.reference_tree(text)


def test_the_code_defines_the_component_builder(code):
    namespace = {}
    exec(compile(code, "<inline>", "exec"), namespace)  # noqa: S102 - our own generated code
    assert callable(namespace["complete"]) and callable(namespace["build_layer"])


def test_stripping_that_would_change_the_code_is_refused(monkeypatch):
    monkeypatch.setattr(inline, "reindent", lambda text, width=2: text.replace("1", "2"))
    with pytest.raises(inline.InlineBuildError):
        inline.strip("X = 1\n")  # noqa: B005 - inline.strip, not str.strip


def test_no_lma_sdk_import_survives(code):
    assert "lma_sdk" not in "".join(
        line for line in code.splitlines(keepends=True) if line.lstrip().startswith(("import", "from"))
    )
    assert "#" not in "".join(line for line in code.splitlines()[3:] if line.lstrip().startswith("#"))


def test_the_checkout_sources_are_read_when_given(tmp_path):
    base = tmp_path / inline.SOURCE_DIR_IN_CHECKOUT
    base.mkdir(parents=True)
    (base / "oci_ecr.py").write_text("X = 1\n")
    (base / "components.py").write_text(
        f"{inline.BEGIN_MARKER}\nfrom lma_sdk._core.image_bootstrap.oci_ecr import X\n"
        f"{inline.END_MARKER}\n\nY = X + 1\n"
    )
    (base / "handler.py").write_text(
        f"{inline.BEGIN_MARKER}\nfrom lma_sdk._core.image_bootstrap.components import Y\n"
        f"{inline.END_MARKER}\n\ndef handler(event, context):\n    return Y\n"
    )

    code = inline.build_inline_code(tmp_path)
    namespace = {}
    exec(code, namespace)  # noqa: S102

    assert namespace["handler"](None, None) == 2


def test_a_marker_block_with_other_imports_is_refused():
    text = f"{inline.BEGIN_MARKER}\nimport os\n{inline.END_MARKER}\n"
    with pytest.raises(inline.InlineBuildError):
        inline.without_source_only_imports(text)


def test_yaml_scalar_round_trips_through_yaml(code):
    import yaml

    assert yaml.safe_load("Code: " + inline.yaml_scalar(code))["Code"] == code
