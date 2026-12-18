"""Mark interactive accessibility elements and overlay their IDs on a WDA screenshot."""

import io
import math
from dataclasses import asdict

from PIL import Image, ImageDraw, ImageFont

from .ui import Element

CONTROLS = {
    "Button", "Cell", "Link", "Switch", "TextField", "SecureTextField", "SearchField",
    "Tab", "Slider", "SegmentedControl", "Toggle",
}


def badge_font(size):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow 10.0's built-in font has a fixed size.
        return ImageFont.load_default()


def tappable_area(node: Element) -> bool:
    rect = node.rect
    return (
        node.visible is not False and rect is not None and rect.width > 0 and rect.height > 0
        and all(math.isfinite(value) for value in (rect.x, rect.y, rect.width, rect.height))
    )


def extract_marks(trees: tuple[Element, ...]) -> list[dict]:
    chosen = {}
    fallback = {}
    for root in trees:
        for node in root.walk():
            if not tappable_area(node) or node.enabled is False:
                continue
            if node.type in CONTROLS:
                priority = 3 if node.type not in {"Cell", "SegmentedControl"} else 2
            elif node.type in {"Icon", "Image", "StaticText"} and (node.label or node.name):
                if node.type == "StaticText" and node.hittable is not True:
                    if node.hittable is None:
                        fallback.setdefault(node.rect, (0, node))
                    continue
                priority = 1
            else:
                continue
            previous = chosen.get(node.rect)
            if previous is None or priority > previous[0]:
                chosen[node.rect] = (priority, node)
    return [{
        "mark": mark, "id": node.id, "type": node.type, "label": node.label, "name": node.name,
        "value": node.value, "rect": asdict(node.rect), "center": list(node.rect.center),
    } for mark, (_, node) in enumerate((chosen or fallback).values(), 1)]


def annotate_png(png: bytes, marks: list[dict], screen_info: dict) -> bytes:
    with Image.open(io.BytesIO(png)) as source:
        image = source.convert("RGB")
    width, height = image.size
    points = screen_info["screenSize"]
    sx, sy = width / points["width"], height / points["height"]
    draw = ImageDraw.Draw(image)
    scale = min(sx, sy)
    stroke = max(1, round(scale))
    font = badge_font(max(10, round(9 * scale)))
    boxes = []
    for item in marks:
        box = item["rect"]
        left, top = max(0, round(box["x"] * sx)), max(0, round(box["y"] * sy))
        right = min(width - 1, round((box["x"] + box["width"]) * sx))
        bottom = min(height - 1, round((box["y"] + box["height"]) * sy))
        if left >= right or top >= bottom:
            continue
        draw.rectangle((left, top, right, bottom), outline="#29211c", width=stroke + 2)
        draw.rectangle((left, top, right, bottom), outline="#ffc363", width=stroke)
        boxes.append((str(item["mark"]), left, top, right, bottom))
    for label, left, top, _right, bottom in boxes:
        bbox = font.getbbox(label)
        badge_w = round(draw.textlength(label, font=font)) + 6 * stroke
        badge_h = bbox[3] - bbox[1] + 4 * stroke
        # Use the space just outside a small control where possible.
        x, y = max(0, min(left, width - badge_w)), top - badge_h
        if y < 0:
            y = min(bottom, max(0, height - badge_h))
        draw.rounded_rectangle((x, y, x + badge_w, y + badge_h), radius=2 * stroke,
                               fill="#4a2f1f", outline="#ffc363", width=stroke)
        draw.text((x + badge_w / 2, y + badge_h / 2), label, font=font, fill="#fff2d4", anchor="mm")
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()
