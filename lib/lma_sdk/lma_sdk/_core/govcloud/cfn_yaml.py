# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Read and write CloudFormation YAML for the GovCloud transform.

The transform reads both the source templates, written with the short-form
intrinsic tags (``!Ref``, ``!Sub``, ``!GetAtt``), and the packaged ones that
``sam package`` and ``aws cloudformation package`` write in the long form
(``Ref``, ``Fn::Sub``). :func:`load` turns either into plain long-form data, so
every rule is written once, against one shape.

Two of YAML's implicit types are switched off, because CloudFormation does not
use them and a round trip through them changes the template:

* timestamps: ``Version: 2012-10-17`` stays the string CloudFormation reads,
  rather than becoming a date that is written back as ``'2012-10-17'`` (harmless)
  or, under another dumper, as a datetime (not);
* sexagesimal and other YAML 1.1 integer spellings stay as written by the
  ordinary int resolver's decimal form only.

:func:`dump` writes block style, keeps the key order, and writes a string with a
line break (inline Lambda code, state machine definitions) as a literal block,
so the code reads as it does in the source.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

__all__ = ["load", "loads", "dump", "dumps"]


class _Loader(yaml.SafeLoader):
    """SafeLoader without timestamps, with CloudFormation's short-form tags."""


# Copy the resolvers so that removing the timestamp one affects this loader only.
_Loader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _construct_tag(loader: _Loader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    if suffix == "Ref":
        return {"Ref": value}
    if suffix == "Condition":
        return {"Condition": value}
    if suffix == "GetAtt" and isinstance(value, str):
        # "!GetAtt A.B.C" names resource A and attribute "B.C".
        resource, _, attribute = value.partition(".")
        value = [resource, attribute]
    return {f"Fn::{suffix}": value}


_Loader.add_multi_constructor("!", _construct_tag)


class _Dumper(yaml.SafeDumper):
    """SafeDumper that keeps key order and writes multi-line strings as blocks."""

    def ignore_aliases(self, data: Any) -> bool:  # noqa: D401 - PyYAML hook
        # The transform copies nodes between places; anchors and aliases in the
        # output would be correct YAML but CloudFormation rejects them.
        return True


def _represent_str(dumper: _Dumper, data: str) -> yaml.Node:
    # A literal block cannot hold trailing spaces on a line or a tab-led line
    # faithfully under every emitter; fall back to the quoted form for those.
    if "\n" in data and not re.search(r"[ \t]\n|\t", data):
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_Dumper.add_representer(str, _represent_str)


def loads(text: str) -> Any:
    """Parse CloudFormation YAML (or JSON) text into long-form data."""
    return yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass


def load(path: str) -> Any:
    with open(path, encoding="utf-8") as handle:
        return loads(handle.read())


def dumps(data: Any) -> str:
    return yaml.dump(
        data,
        Dumper=_Dumper,
        default_flow_style=False,
        sort_keys=False,
        width=1_000_000,
        allow_unicode=True,
    )


def dump(data: Any, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(dumps(data))
