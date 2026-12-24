"""Generate assets/mwob.ico (no external assets needed)."""

from pathlib import Path

from PIL import Image, ImageDraw

S = 1024
NAVY = (26, 42, 64, 255)
EDGE = (79, 195, 247, 255)
WHITE = (245, 249, 252, 255)


def build() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((24, 24, S - 24, S - 24), radius=190, fill=NAVY)

    # the "edge" the cursor is crossing
    for y in range(210, 830, 110):
        d.rounded_rectangle((490, y, 534, y + 62), radius=18, fill=EDGE)

    # two screens
    d.rounded_rectangle((140, 300, 470, 640), radius=26, outline=WHITE, width=26)
    d.rounded_rectangle((554, 236, 900, 700), radius=26, outline=WHITE, width=26)

    # mouse cursor at the seam
    arrow = [
        (330, 400), (330, 780), (410, 700), (468, 826),
        (536, 796), (476, 672), (584, 664),
    ]
    d.polygon(arrow, fill=WHITE)
    d.line(arrow + [arrow[0]], fill=NAVY, width=10, joint="curve")
    return img


def main() -> None:
    out = Path(__file__).resolve().parent.parent / "assets"
    out.mkdir(exist_ok=True)
    img = build()
    sizes = [16, 24, 32, 48, 64, 128, 256]
    img.save(out / "mwob.ico", format="ICO", sizes=[(s, s) for s in sizes])
    img.resize((256, 256), Image.LANCZOS).save(out / "mwob.png")
    print("wrote", out / "mwob.ico")


if __name__ == "__main__":
    main()
