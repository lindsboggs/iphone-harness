"""Normalize WDA's JSON and XML accessibility snapshots."""

from dataclasses import asdict, dataclass
from typing import Iterator
from xml.etree import ElementTree


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.width / 2, self.y + self.height / 2


@dataclass(frozen=True)
class Element:
    id: str
    index: int
    type: str
    label: str | None
    name: str | None
    value: str | None
    enabled: bool | None
    visible: bool | None
    rect: Rect | None
    children: tuple["Element", ...]
    identifier: str | None = None
    hittable: bool | None = None

    @property
    def center(self) -> tuple[float, float] | None:
        return self.rect.center if self.rect else None

    def to_dict(self, *, nested: bool = True) -> dict:
        result = {
            "id": self.id, "index": self.index, "type": self.type,
            "label": self.label, "name": self.name, "value": self.value,
            "identifier": self.identifier, "enabled": self.enabled, "visible": self.visible,
            "rect": asdict(self.rect) if self.rect else None, "center": self.center,
        }
        if nested:
            result["children"] = [child.to_dict() for child in self.children]
        return result

    def walk(self) -> Iterator["Element"]:
        yield self
        for child in self.children:
            yield from child.walk()


def _flag(value: object) -> bool | None:
    if value is None:
        return None
    return str(value).lower() in {"true", "1", "yes"}


def _string(value: object) -> str | None:
    return None if value is None or value == "" else str(value)


def _xml_node(node: ElementTree.Element) -> dict:
    return {**node.attrib, "type": node.get("type", node.tag),
            "children": [_xml_node(child) for child in node]}


def parse_source(raw: str | dict | list) -> tuple[Element, ...]:
    if isinstance(raw, str):
        xml = ElementTree.fromstring(raw)
        raw = [_xml_node(child) for child in xml] if xml.tag == "AppiumAUT" else _xml_node(xml)
    if not isinstance(raw, (dict, list)):
        raise ValueError("WDA source must be an XML document or a JSON node/tree")

    def visit(node: dict, path: str, index: int) -> Element:
        if not isinstance(node, dict):
            raise ValueError("Invalid WDA source node")
        bounds = node.get("rect", node)
        keys = ("x", "y", "width", "height")
        rect = Rect(*(float(bounds[k]) for k in keys)) if isinstance(bounds, dict) and all(
            bounds.get(k) is not None for k in keys
        ) else None
        children = tuple(visit(child, f"{path}.{i}", i)
                         for i, child in enumerate(node.get("children") or ()))
        kind = str(node.get("type", "Unknown")).removeprefix("XCUIElementType")
        return Element(
            path, index, kind, _string(node.get("label")), _string(node.get("name")),
            _string(node.get("value")) if kind != "SecureTextField" else None,
            _flag(node.get("enabled", node.get("isEnabled"))),
            _flag(node.get("visible", node.get("isVisible"))), rect, children,
            _string(node.get("rawIdentifier", node.get("identifier"))),
            _flag(node.get("hittable", node.get("isHittable"))),
        )

    roots = [raw] if isinstance(raw, dict) else raw
    return tuple(visit(node, str(i), i) for i, node in enumerate(roots))


def matches(element: Element, text: str, *, exact: bool, field: str) -> bool:
    if field not in {"text", "label", "name", "value", "identifier", "type"}:
        raise ValueError(f"Unknown UI field: {field}")
    values = (element.label, element.name, element.value) if field == "text" else (getattr(element, field),)
    query = text.casefold()
    return any(value is not None and (value.casefold() == query if exact else query in value.casefold())
               for value in values)


def render_tree(elements: tuple[Element, ...], *, limit: int = 200, visible_only: bool = False) -> str:
    if limit < 1:
        raise ValueError("UI limit must be positive")
    lines: list[str] = []
    for root in elements:
        for node in root.walk():
            if visible_only and node.visible is False:
                continue
            if len(lines) == limit:
                return "\n".join([*lines, "… more elements"])
            text = " ".join(repr(value) for value in dict.fromkeys((node.label, node.name, node.value)) if value)
            location = f" @ {node.center[0]:g},{node.center[1]:g}" if node.center else ""
            flags = (" [hidden]" if node.visible is False else "") + (" [disabled]" if node.enabled is False else "")
            indent = "  " * node.id.count(".")
            lines.append(f"{indent}{node.id} {node.type} {text}{location}{flags}".rstrip())
    return "\n".join(lines)
