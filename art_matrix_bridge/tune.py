"""Cover tuning: how a cover is turned into 128x128 pixels for the LED panel,
and the test that shows one cover several ways so the best can be kept.

The add-on's Configuration tab sets sharpen and saturation; a variant picked
with "Use this" on the Art Matrix page is saved to /data/tuning.json and wins
over them (every setting below), until "Back to the add-on's settings".
"""

import io
import json
import os

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

TUNING_PATH = "/data/tuning.json"

RESAMPLE = {"lanczos": Image.LANCZOS, "box": Image.BOX, "bicubic": Image.BICUBIC}
KEYS = ("resample", "sharpen", "gamma", "contrast", "saturation", "format", "fit", "quality")

# (short label for the frame's toast, what it changes, settings it changes)
VARIANTS = (
    ("Current", "what the frame shows now", {}),
    ("Area average", "shrinks by averaging: smoother on busy covers", {"resample": "box"}),
    ("Bicubic", "a softer shrink than Lanczos", {"resample": "bicubic"}),
    ("No sharpen", "no sharpening at all", {"sharpen": 0}),
    ("Sharper", "strong sharpening: crisp type and line art", {"sharpen": 140}),
    ("Darker mids", "midtones darkened (gamma 1.3)", {"gamma": 1.3}),
    ("Much darker", "midtones darkened more (gamma 1.6)", {"gamma": 1.6}),
    ("More contrast", "contrast up 15%", {"contrast": 1.15}),
    ("Natural colour", "no saturation boost", {"saturation": 1.0}),
    ("Rich colour", "a stronger saturation boost (1.3)", {"saturation": 1.3}),
    ("Lossless", "PNG instead of JPEG: no blockiness", {"format": "png"}),
    ("Whole cover", "the whole cover with a border, not cropped", {"fit": "fit"}),
    ("Soft and true", "area average, light sharpening, gamma 1.2, natural colour, lossless",
     {"resample": "box", "sharpen": 30, "gamma": 1.2, "saturation": 1.0, "format": "png"}),
)


def load_saved():
    try:
        with open(TUNING_PATH) as f:
            saved = json.load(f)
        return {k: saved[k] for k in KEYS if k in saved}, saved.get("label", "")
    except (OSError, ValueError, AttributeError):
        return {}, ""


def save(params, label):
    os.makedirs(os.path.dirname(TUNING_PATH), exist_ok=True)
    with open(TUNING_PATH, "w") as f:
        json.dump({**{k: params[k] for k in KEYS if k in params}, "label": label}, f)


def forget():
    try:
        os.remove(TUNING_PATH)
    except OSError:
        pass


def base_params(opt):
    """The settings covers are made with now: the add-on's options, then
    whatever "Use this" saved."""
    params = {"resample": "lanczos", "sharpen": opt.get("sharpen", 60), "gamma": 1.0,
              "contrast": 1.0, "saturation": opt.get("saturation", 1.08), "format": "jpeg",
              "fit": "crop", "quality": opt.get("jpeg_quality", 92)}
    params.update(load_saved()[0])
    return params


def render(raw, size, params):
    """A cover (any image file's bytes) as the frame will get it."""
    p = params
    img = Image.open(io.BytesIO(raw))
    # Let the JPEG decoder downscale by a power of two first: much faster on
    # 640px Spotify covers, and still well above the target size.
    img.draft("RGB", (size * 2, size * 2))
    img = ImageOps.exif_transpose(img)  # phone photos: honour the rotation flag
    img = img.convert("RGB")
    method = RESAMPLE.get(p.get("resample"), Image.LANCZOS)
    w, h = img.size
    if p.get("fit") == "fit":
        # whole picture, black bars on the short sides
        img.thumbnail((size, size), method)
        canvas = Image.new("RGB", (size, size))
        canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2))
        img = canvas
    else:
        side = min(w, h)
        img = img.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
        img = img.resize((size, size), method)
    if p.get("sharpen"):
        img = img.filter(ImageFilter.UnsharpMask(radius=0.6, percent=int(p["sharpen"]), threshold=2))
    gamma = float(p.get("gamma") or 1.0)
    if abs(gamma - 1.0) > 0.01:
        table = [round(255 * (i / 255) ** gamma) for i in range(256)]
        img = img.point(table * 3)
    contrast = float(p.get("contrast") or 1.0)
    if abs(contrast - 1.0) > 0.01:
        img = ImageEnhance.Contrast(img).enhance(contrast)
    saturation = float(p.get("saturation") or 1.0)
    if abs(saturation - 1.0) > 0.01:
        img = ImageEnhance.Color(img).enhance(saturation)
    out = io.BytesIO()
    if p.get("format") == "png":
        img.save(out, "PNG", optimize=False, compress_level=6)
    else:
        # 4:4:4 chroma keeps thin coloured type from smearing; baseline is what
        # the frame's decoder handles fastest
        img.save(out, "JPEG", quality=int(p.get("quality") or 92), subsampling=0,
                 optimize=False, progressive=False)
    return out.getvalue()


def content_type(data):
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


class CoverTest:
    """One cover made every way in VARIANTS, and which of them the frame shows."""

    def __init__(self, raw, name, size, base, generation):
        self.name = name
        self.generation = generation
        self.raw = raw
        self.variants = []
        for label, desc, change in VARIANTS:
            params = {**base, **change}
            self.variants.append({"label": label, "desc": desc, "params": params,
                                  "image": render(raw, size, params)})
        self.index = None        # shown on the frame, or None while only on the page
        self.last_seq = None     # the frame's last remote step, so a repeat isn't applied twice
        self.started = 0.0
        self.page_seen = 0.0     # the Art Matrix page last asked about this test
        self.source_key = ""     # the playing cover when the test began
        self.shown_rev = 0       # the bridge's rev when the frame was last sent a version

    def key(self, i):
        return f"tune{self.generation}x{i}"

    def summary(self):
        return {"name": self.name, "showing": self.index, "gen": self.generation,
                "variants": [{"label": v["label"], "desc": v["desc"], "bytes": len(v["image"]),
                              "format": v["params"]["format"]} for v in self.variants]}
