"""Render the original Shiye paper-and-spark artwork with Pillow, without extra tools."""
from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def _path(start: tuple[float, float], *segments: tuple) -> list[tuple[float, float]]:
    """Sample the quadratic/cubic curves used in assets/shiye.svg."""
    points = [start]
    for segment in segments:
        previous = points[-1]
        if len(segment) == 2:
            points.append(segment)
        elif len(segment) == 4:
            cx, cy, x, y = segment
            for step in range(1, 17):
                t = step / 16
                u = 1 - t
                points.append((u * u * previous[0] + 2 * u * t * cx + t * t * x,
                               u * u * previous[1] + 2 * u * t * cy + t * t * y))
        elif len(segment) == 6:
            ax, ay, bx, by, x, y = segment
            for step in range(1, 25):
                t = step / 24
                u = 1 - t
                points.append((u**3 * previous[0] + 3 * u * u * t * ax + 3 * u * t * t * bx + t**3 * x,
                               u**3 * previous[1] + 3 * u * u * t * ay + 3 * u * t * t * by + t**3 * y))
        else:
            raise ValueError("Unsupported artwork path segment")
    return points


def render_icon(size: int = 1024) -> Image.Image:
    """Draw at high resolution; Pillow writes all standard Windows ICO sizes."""
    scale = size / 512
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    def box(values: tuple[float, ...]) -> tuple[int, ...]:
        return tuple(round(value * scale) for value in values)

    def polygon(points: list[tuple[float, float]], fill: str, target: Image.Image = image) -> None:
        ImageDraw.Draw(target).polygon([(round(x * scale), round(y * scale)) for x, y in points], fill=fill)

    def gradient(top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
        result = Image.new("RGBA", (size, size))
        painter = ImageDraw.Draw(result)
        for diagonal in range(size * 2 - 1):
            fraction = diagonal / (size * 2 - 2)
            color = tuple(round(a + (b - a) * fraction) for a, b in zip(top, bottom)) + (255,)
            painter.line((diagonal, 0, 0, diagonal), fill=color)
        return result

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box((16, 16, 496, 496)), radius=round(112 * scale), fill=255)
    image.paste(gradient((24, 62, 87), (13, 114, 109)), (0, 0), mask)
    light = Image.new("RGBA", image.size)
    painter = ImageDraw.Draw(light)
    painter.rounded_rectangle(box((18, 18, 494, 494)), radius=round(110 * scale),
                              outline=(255, 255, 255, 36), width=max(1, round(3 * scale)))
    painter.ellipse(box((295, -25, 537, 217)), fill=(255, 255, 255, 9))
    light.putalpha(Image.composite(light.getchannel("A"), Image.new("L", image.size), mask))
    image = Image.alpha_composite(image, light)

    back = Image.new("RGBA", image.size)
    ImageDraw.Draw(back).rounded_rectangle(box((115, 146, 337, 396)), radius=round(22 * scale),
                                          fill=(7, 28, 42, 56))
    image = Image.alpha_composite(image, back.rotate(9, resample=Image.Resampling.BICUBIC,
                                                   center=(226 * scale, 271 * scale)))
    paper = _path((158, 110), (298, 110), (368, 180), (368, 362), (368, 390, 340, 390),
                  (158, 390), (130, 390, 130, 362), (130, 138), (130, 110, 158, 110))
    shadow = Image.new("RGBA", image.size)
    polygon([(x, y + 10) for x, y in paper], "#071C2A2E", shadow)
    image = Image.alpha_composite(image, shadow)
    paper_mask = Image.new("L", image.size)
    polygon(paper, "white", paper_mask)
    image.paste(gradient((255, 255, 255), (229, 243, 240)), (0, 0), paper_mask)
    polygon(_path((298, 110), (298, 160), (298, 180, 318, 180), (368, 180)), "#B6DCD7", image)

    painter = ImageDraw.Draw(image)
    for x1, y, x2, width, color in (
        (177, 211, 275, 18, "#326E77"),
        (177, 254, 313, 14, "#9BBFBD"),
        (177, 293, 271, 14, "#9BBFBD"),
        (177, 337, 225, 15, "#22A58D"),
    ):
        half = width / 2
        painter.rounded_rectangle(box((x1 - half, y - half, x2 + half, y + half)),
                                  radius=max(1, round(half * scale)), fill=color)
    spark = _path((362, 285), (372, 330, 384, 343, 429, 353),
                  (384, 363, 372, 376, 362, 421), (352, 376, 340, 363, 295, 353),
                  (340, 343, 352, 330, 362, 285))
    scaled_spark = [(round(x * scale), round(y * scale)) for x, y in spark]
    painter.line(scaled_spark + [scaled_spark[0]], fill="#0D6665", width=round(17 * scale), joint="curve")
    painter.polygon(scaled_spark, fill="#F5C66C")
    polygon([(420, 244), (427, 266), (449, 273), (427, 280), (420, 302),
             (413, 280), (391, 273), (413, 266)], "#D5F2E7", image)
    return image


def generate_icon(output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    render_icon().save(output, format="ICO", sizes=[(size, size) for size in ICON_SIZES])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Destination .ico file")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".ico":
        parser.error("--output must be an .ico file")
    generate_icon(args.output.resolve())
    print(f"Icon generated: {args.output.resolve()}")


if __name__ == "__main__":
    main()
