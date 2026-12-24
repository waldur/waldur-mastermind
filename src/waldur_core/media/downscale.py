"""Raster image downscaling helpers for brand logos and model avatars.

``magic`` and ``PIL`` are imported lazily inside functions rather than at module
top (see CLAUDE.md "Lazy imports for heavy optional dependencies"): this module
is imported at Django startup via ``waldur_core.media.mixins.ImageModelMixin``
on ``waldur_core.core.models.User``, and eagerly importing ``libmagic``/Pillow
would inflate startup memory for every API and Celery process.
"""

import io
import logging

from django.core.files.base import ContentFile

logger = logging.getLogger(__name__)

EXIF_ORIENTATION_TAG = 0x0112

DEFAULT_AVATAR_MAX_SIZE = (512, 512)
DEFAULT_HERO_MAX_SIZE = (2560, 1000)
DEFAULT_IMAGE_QUALITY = 85

BRAND_LOGO_MAX_SIZES: dict[str, tuple[int, int]] = {
    "SIDEBAR_LOGO": (600, 120),
    "SIDEBAR_LOGO_DARK": (600, 120),
    "SIDEBAR_LOGO_MOBILE": (200, 120),
    "LOGIN_LOGO": (800, 400),
    "LOGIN_LOGO_DARK": (800, 400),
    "LOGIN_LOGO_MULTILINGUAL": (800, 400),
    "POWERED_BY_LOGO": (800, 400),
    "OFFERING_LOGO_PLACEHOLDER": DEFAULT_AVATAR_MAX_SIZE,
    "DISCLAIMER_AREA_LOGO": (800, 400),
    "KEYCLOAK_ICON": (256, 256),
    "FAVICON": (128, 128),
    "HERO_IMAGE": DEFAULT_HERO_MAX_SIZE,
    "MARKETPLACE_HERO_IMAGE": DEFAULT_HERO_MAX_SIZE,
    "CALL_MANAGEMENT_HERO_IMAGE": DEFAULT_HERO_MAX_SIZE,
}


def guess_image_extension(content: bytes | str) -> str | None:
    import magic

    if isinstance(content, memoryview):
        content = bytes(content)
    mime_type = magic.from_buffer(content[:1024], mime=True)
    if not mime_type:
        return
    return {
        "image/svg": "svg",
        "image/svg+xml": "svg",
        "image/png": "png",
        "image/jpeg": "jpeg",
        "image/webp": "webp",
    }.get(mime_type)


# Images are decoded in full before resizing, at up to 4 bytes per pixel. Anything
# larger than this is left as uploaded rather than decoded inside a request. JPEG
# is checked after draft(), which decodes it at 1/2, 1/4 or 1/8 scale, so camera
# photos still fit.
MAX_DECODE_PIXELS = 24_000_000

# Sources stored with lossy compression are written as JPEG when they have no
# transparency; everything else is written as PNG. One output per kind of source
# instead of one per input format.
LOSSY_FORMATS = frozenset({"JPEG", "MPO", "WEBP"})
PNG_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA"})
JPEG_MODES = frozenset({"L", "RGB", "CMYK"})

# EXIF orientations 5-8 rotate by 90 degrees, so the displayed width is the
# stored height.
ROTATED_ORIENTATIONS = frozenset({5, 6, 7, 8})

# A colour profile only stays valid while the pixels keep its colour space.
_COLOR_SPACES = {
    "1": "gray",
    "L": "gray",
    "LA": "gray",
    "I": "gray",
    "I;16": "gray",
    "F": "gray",
    "P": "rgb",
    "PA": "rgb",
    "RGB": "rgb",
    "RGBA": "rgb",
    "CMYK": "cmyk",
}


def downscale_image(
    content: bytes | memoryview,
    max_size: tuple[int, int] = DEFAULT_AVATAR_MAX_SIZE,
    quality: int = DEFAULT_IMAGE_QUALITY,
) -> bytes:
    """Fit a raster image within max_size (width, height) and drop its EXIF metadata.

    The input is returned unchanged when there is nothing to do or it cannot be
    processed safely: SVG, animated images, unreadable or truncated data, images
    above MAX_DECODE_PIXELS, and images that already fit and carry no EXIF.

    Otherwise the image is rotated upright from its EXIF orientation, resized with
    LANCZOS if it is too large, and written as JPEG (a JPEG, MPO or WebP source
    without transparency) or PNG (everything else, keeping transparency). Palette
    sources are re-quantized so a resized logo stays compact, and the colour
    profile is kept while the colour space is unchanged.
    """
    if isinstance(content, (bytearray, memoryview)):
        content = bytes(content)
    elif not isinstance(content, bytes):
        return content
    if not content:
        return content

    ext = guess_image_extension(content)
    if ext == "svg" or (ext is None and b"<svg" in content[:2048].lower()):
        return content

    from PIL import Image, UnidentifiedImageError

    try:
        return _downscale(Image.open(io.BytesIO(content)), content, max_size, quality)
    except Image.DecompressionBombError as exc:
        logger.warning("Skipping downscale for oversized image: %s", exc)
        return content
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        return content


def _downscale(img, content: bytes, max_size, quality: int) -> bytes:
    from PIL import Image, ImageOps

    source_format = (img.format or "").upper()
    # MPO is a JPEG with extra frames (stereo or depth images from cameras); its
    # first frame is the photo, so it is not treated as animated.
    if source_format != "MPO" and getattr(img, "is_animated", False):
        return content

    # Keep at least twice the target size so LANCZOS still has detail to use. A
    # no-op for formats other than JPEG.
    box = 2 * max(max_size)
    img.draft(img.mode, (box, box))

    # Checked before anything that may decode: getexif() loads a whole PNG, since
    # its EXIF chunk may follow the pixel data.
    width, height = img.size
    if width * height > MAX_DECODE_PIXELS:
        logger.warning(
            "Skipping downscale for %sx%s image above %s pixels",
            width,
            height,
            MAX_DECODE_PIXELS,
        )
        return content

    exif = img.getexif()
    orientation = exif.get(EXIF_ORIENTATION_TAG, 1)
    if orientation in ROTATED_ORIENTATIONS:
        width, height = height, width

    too_big = width > max_size[0] or height > max_size[1]
    if not too_big and not exif:
        return content

    source_mode = img.mode
    icc_profile = img.info.get("icc_profile")
    has_alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info

    img = ImageOps.exif_transpose(img)

    if too_big:
        # Pillow resizes palette and bilevel images with NEAREST whatever filter is
        # asked for, so resampling happens on full colour.
        if has_alpha:
            working_mode = "LA" if img.mode == "LA" else "RGBA"
        else:
            working_mode = "L" if img.mode in ("1", "L") else "RGB"
        if img.mode != working_mode:
            img = img.convert(working_mode)
        img.thumbnail(max_size, Image.Resampling.LANCZOS)

    if source_format in LOSSY_FORMATS and not has_alpha:
        fmt, allowed_modes = "JPEG", JPEG_MODES
        save_kwargs = {"quality": quality, "optimize": True}
    else:
        fmt, allowed_modes = "PNG", PNG_MODES
        save_kwargs = {"optimize": True}

    if img.mode not in allowed_modes:
        img = img.convert("RGBA" if has_alpha else "RGB")

    if too_big and source_mode == "P" and img.mode in ("RGB", "RGBA"):
        # Back to a palette, or a resized 8-bit logo comes out several times larger
        # than the original.
        img = img.quantize(256, method=Image.Quantize.FASTOCTREE)

    if icc_profile and _COLOR_SPACES.get(source_mode) == _COLOR_SPACES.get(img.mode):
        save_kwargs["icc_profile"] = icc_profile

    # No exif= argument: the output carries no EXIF.
    output = io.BytesIO()
    img.save(output, format=fmt, **save_kwargs)
    return output.getvalue()


def process_brand_image(setting_name: str, upload):
    """Process and downscale an uploaded brand image according to setting dimensions."""
    max_size = BRAND_LOGO_MAX_SIZES.get(setting_name, (800, 400))
    if hasattr(upload, "read"):
        if hasattr(upload, "seek"):
            upload.seek(0)
        raw_bytes = upload.read()
        if hasattr(upload, "seek"):
            upload.seek(0)
        name = getattr(upload, "name", "brand_image")
    elif isinstance(upload, (bytes, bytearray)):
        raw_bytes = bytes(upload)
        name = "brand_image"
    else:
        return upload

    downscaled = downscale_image(raw_bytes, max_size=max_size)
    return ContentFile(downscaled, name=name)
