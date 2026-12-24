"""Generate a synthetic, non-confidential sample manufacturing flowchart PNG for Milestone 1 demos."""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def draw_arrow(
    draw: ImageDraw.ImageDraw,
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    width: int = 3,
    head_len: int = 14,
    head_half_w: int = 7,
) -> None:
    x1, y1 = start
    x2, y2 = end
    draw.line((x1, y1, x2, y2), fill="black", width=width)
    dx = x2 - x1
    dy = y2 - y1
    length = max(1e-6, math.hypot(dx, dy))
    ux, uy = dx / length, dy / length
    px, py = -uy, ux
    bx = x2 - ux * head_len
    by = y2 - uy * head_len
    draw.polygon(
        [
            (x2, y2),
            (bx + px * head_half_w, by + py * head_half_w),
            (bx - px * head_half_w, by - py * head_half_w),
        ],
        fill="black",
    )


def generate_sample_flowchart(output_path: Path) -> Path:
    """Create a synthetic manufacturing flowchart with one intentionally ambiguous branch for demo repair."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1180, 460), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=19)

    # Start terminator
    draw.rounded_rectangle((30, 185, 165, 265), radius=38, outline="black", width=3)
    draw.text((64, 212), "Start", fill="black", font=font)

    # CNC Milling box
    draw.rectangle((225, 180, 415, 270), outline="black", width=3)
    draw.text((246, 212), "CNC Milling", fill="black", font=font)

    # QC OK? decision diamond
    draw.polygon([(560, 135), (665, 225), (560, 315), (455, 225)], outline="black", width=3)
    draw.text((525, 212), "QC OK?", fill="black", font=font)

    # Upper branch: Packaging
    draw.rectangle((745, 65, 935, 145), outline="black", width=3)
    draw.text((782, 92), "Packaging", fill="black", font=font)

    # Lower branch: intentionally unlabeled rectangle + plain line without arrowhead for human review demo
    draw.rectangle((745, 305, 935, 385), outline="black", width=3)

    # End terminator
    draw.rounded_rectangle((1005, 185, 1140, 265), radius=38, outline="black", width=3)
    draw.text((1045, 212), "End", fill="black", font=font)

    draw_arrow(draw, (167, 225), (223, 225))
    draw_arrow(draw, (417, 225), (453, 225))
    draw_arrow(draw, (618, 175), (743, 105))
    draw_arrow(draw, (618, 275), (743, 345))
    draw_arrow(draw, (937, 105), (1025, 183))
    # Intentionally omit lower-branch return arrow and label inside lower box for demo repair & confirmation

    img.save(output_path, format="PNG")
    return output_path


if __name__ == "__main__":
    dest = Path(__file__).resolve().parent.parent / "data" / "samples" / "sample_manufacturing_flowchart.png"
    print(f"Generated {generate_sample_flowchart(dest)}")
