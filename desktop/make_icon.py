"""Generate multi-size Windows .ico (desktop/omnicore.ico) from static/oc_logo.png."""
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SRC_PNG = ROOT / "static" / "oc_logo.png"
OUT_ICO = Path(__file__).resolve().parent / "omnicore.ico"


def generate_icon() -> Path:
    img = Image.open(SRC_PNG).convert("RGBA")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    frames = [img.resize(sz, Image.Resampling.LANCZOS) for sz in sizes]
    frames[-1].save(OUT_ICO, format="ICO", append_images=frames[:-1], sizes=sizes)
    print(f"Generated desktop icon: {OUT_ICO} ({OUT_ICO.stat().st_size} bytes)")
    return OUT_ICO


if __name__ == "__main__":
    generate_icon()
