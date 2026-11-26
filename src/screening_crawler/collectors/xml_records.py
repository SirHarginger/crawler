"""XML files into native records, driven by a source's `extract` settings.

Lossless by construction: an element becomes its attributes, its children (grouped by name) and
its text. The `Shape` rules only make repeated structures consistent (always a list) so the same
publisher field never appears under two different paths; they never drop anything. Unexpected
structure under a declared container or list quarantines instead of being skipped.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import Any
from xml.etree import ElementTree

from ..errors import QuarantineRequired
from .settings import Extract, Shape

Native = Any
TEXT_KEY = "#text"


def local_name(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _children(element: ElementTree.Element) -> list[ElementTree.Element]:
    return [child for child in element if isinstance(child.tag, str)]


def _named(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [child for child in _children(element) if local_name(child.tag) == name]


def _attributes(element: ElementTree.Element) -> dict[str, str]:
    return {local_name(name): value for name, value in sorted(element.attrib.items())}


def _merge(target: dict[str, Any], name: str, value: Any) -> None:
    # An attribute and a child element can share a name; neither may hide the other.
    target[f"@{name}" if name in target else name] = value


def native_value(element: ElementTree.Element) -> Native:
    """Everything one element carries. A bare text element is its text; anything richer is a
    dict of attributes, children (one value, or a list when the name repeats) and `#text`."""
    children = _children(element)
    attributes = _attributes(element)
    text = (element.text or "").strip()
    if not children and not attributes:
        return text
    result: dict[str, Any] = dict(attributes)
    grouped: dict[str, list[Native]] = {}
    for child in children:
        grouped.setdefault(local_name(child.tag), []).append(native_value(child))
    for name, values in sorted(grouped.items()):
        _merge(result, name, values[0] if len(values) == 1 else values)
    if text:
        result[TEXT_KEY] = text
    return result


def _is_empty(value: Native) -> bool:
    return isinstance(value, str | dict) and not value


def _list_items(
    element: ElementTree.Element, wrapper: str, item: str, *, record_tag: str, keep_empty: bool
) -> list[Native]:
    items: list[Native] = []
    for container in _named(element, wrapper):
        for child in _children(container):
            if local_name(child.tag) != item:
                raise QuarantineRequired(
                    f"<{record_tag}>: unexpected <{local_name(child.tag)}> inside <{wrapper}>"
                    f" (only <{item}> is declared)"
                )
            value = native_value(child)
            if keep_empty or not _is_empty(value):
                items.append(value)
    return items


def _section_elements(
    element: ElementTree.Element, path: str, *, record_tag: str
) -> list[ElementTree.Element]:
    if "/" not in path:
        return _named(element, path)
    wrapper, item = path.split("/", 1)
    found: list[ElementTree.Element] = []
    for container in _named(element, wrapper):
        for child in _children(container):
            if local_name(child.tag) != item:
                raise QuarantineRequired(
                    f"<{record_tag}>: unexpected <{local_name(child.tag)}> inside <{wrapper}>"
                    f" (only <{item}> is declared)"
                )
            found.append(child)
    return found


def shape_element(element: ElementTree.Element, shape: Shape, *, record_tag: str) -> dict[str, Any]:
    """One element as a native record, following `shape`. Order of the rules matters only for
    which name wins when two produce the same key; the fallback never overwrites a rule."""
    out: dict[str, Any] = {}
    handled: set[str] = set()
    if shape.attributes:
        out.update(_attributes(element))

    for name in shape.text:
        handled.add(name)
        values = [text for child in _named(element, name) if (text := (child.text or "").strip())]
        if values:
            out[name] = values[0] if len(values) == 1 else values

    for wrapper, item in shape.lists.items():
        handled.add(wrapper)
        items = _list_items(
            element, wrapper, item, record_tag=record_tag, keep_empty=shape.keep_empty_items
        )
        if items:
            out[wrapper] = items

    for name in shape.repeated:
        handled.add(name)
        values = [native_value(child) for child in _named(element, name)]
        rows = [value for value in values if shape.keep_empty_items or not _is_empty(value)]
        if rows:
            out[name] = rows

    for name, section in shape.sections.items():
        handled.add(section.path.split("/", 1)[0])
        found = _section_elements(element, section.path, record_tag=record_tag)
        if found:
            out[name] = [shape_element(child, section.shape, record_tag=record_tag) for child in found]

    for name, (child_name, attribute) in shape.copy.items():
        matches = _named(element, child_name)
        if matches and attribute in matches[0].attrib:
            out[name] = matches[0].attrib[attribute]

    grouped: dict[str, list[Native]] = {}
    for child in _children(element):
        name = local_name(child.tag)
        if name not in handled:
            grouped.setdefault(name, []).append(native_value(child))
    for name, values in sorted(grouped.items()):
        _merge(out, name, values[0] if len(values) == 1 else values)
    return out


def iter_record_elements(body: bytes, extract: Extract) -> Iterator[tuple[str, dict[str, Any]]]:
    """Stream (record tag, native record) pairs. Only outermost record elements count, so a
    nested element that happens to share a record name is kept inside its record, not split off."""
    records = set(extract.records)
    depth = 0
    for event, element in ElementTree.iterparse(io.BytesIO(body), events=("start", "end")):
        tag = local_name(element.tag)
        if event == "start":
            if tag in records:
                depth += 1
            continue
        if tag in records:
            depth -= 1
            if depth == 0:
                yield tag, shape_element(element, extract.shape, record_tag=tag)
                element.clear()
            continue
        if depth == 0 and tag in extract.structure:
            allowed = extract.structure[tag]
            unexpected = sorted({local_name(child.tag) for child in _children(element)} - allowed)
            if unexpected:
                raise QuarantineRequired(f"unknown structures under <{tag}>: {unexpected}")
            element.clear()
