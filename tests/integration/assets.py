from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO

from PIL import Image, ImageDraw, ImageEnhance


@dataclass(frozen=True)
class AssetFixture:
    name: str
    owner: str
    offset_seconds: float
    image_kind: str
    variation: int = 0


ASSET_FIXTURES = (
    AssetFixture("match-a-1", "user_a", 0.0, "matching", 0),
    AssetFixture("match-a-2", "user_a", 0.25, "matching", 1),
    AssetFixture("match-b-1", "user_b", 0.5, "matching", 2),
    AssetFixture("match-b-2", "user_b", 0.75, "matching", 3),
    AssetFixture("unrelated-match", "user_unrelated", 0.875, "matching", 5),
    AssetFixture("non-match", "user_a", 1.0, "different"),
    AssetFixture("outside-window", "user_b", 120.0, "matching", 4),
)


def make_asset_image(image_kind: str, variation: int = 0) -> bytes:
    image = Image.new("RGB", (512, 512), (238, 232, 218))
    draw = ImageDraw.Draw(image)

    if image_kind == "matching":
        draw.rectangle((55, 75, 455, 445), fill=(37, 71, 91))
        draw.ellipse((105, 105, 325, 325), fill=(220, 112, 54))
        draw.polygon(((270, 420), (390, 175), (450, 420)), fill=(110, 160, 103))
        draw.line((65, 370, 250, 370), fill=(245, 216, 150), width=18)
        x = 470 + variation
        draw.rectangle((x, 470, x + 3, 473), fill=(0, 0, 0))
    elif image_kind == "different":
        draw.rectangle((0, 0, 511, 511), fill=(15, 15, 15))
        for x in range(0, 512, 32):
            draw.rectangle((x, 0, x + 15, 511), fill=(245, 245, 245))
        draw.ellipse((110, 110, 400, 400), fill=(210, 20, 180))
    else:
        raise ValueError(f"Unknown test fixture image kind: {image_kind}")

    output = BytesIO()
    image.save(output, format="JPEG", quality=95, optimize=False, progressive=False)
    return output.getvalue()


def fixture_timestamp(start: datetime, offset_seconds: float) -> str:
    value = start + timedelta(seconds=offset_seconds)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def make_picture_variant(image_bytes: bytes, start: datetime, variation: int) -> bytes:
    with Image.open(BytesIO(image_bytes)) as source:
        image = ImageEnhance.Brightness(source.convert("RGB")).enhance(1 + variation * 0.01)
    captured_at = start + timedelta(seconds=variation * 0.25)
    exif = Image.Exif()
    exif[36867] = captured_at.strftime("%Y:%m:%d %H:%M:%S")
    exif[37521] = f"{captured_at.microsecond:06d}"
    output = BytesIO()
    image.save(output, format="JPEG", quality=93, exif=exif)
    return output.getvalue()
