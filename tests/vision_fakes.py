"""Synthetic screens shared by the vision, safety and power-feature tests."""

import io

from PIL import Image, ImageDraw, ImageFont

from mock_wda import node


def text_screen(label):
    return node("Application", None, None, 0, 0, 393, 852, children=(
        node("Button", label, "test-action", 20, 110, 145, 45),
    ))


def screenshot_png(*texts):
    image = Image.new("RGB", (786, 1704), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=68)
    for index, text in enumerate(texts):
        draw.text((90, 160 + 130 * index), text, font=font, fill="black")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()
