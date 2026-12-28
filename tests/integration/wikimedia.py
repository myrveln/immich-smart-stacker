import os
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import quote

import requests
from PIL import Image, ImageOps, UnidentifiedImageError


COMMONS_URL = "https://commons.wikimedia.org"
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024


class WikimediaUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class PictureOfTheDay:
    date: str
    source_url: str
    image: bytes


def download_picture_of_the_day() -> PictureOfTheDay:
    day = datetime.now(timezone.utc).date().isoformat()
    repository = os.getenv("GITHUB_REPOSITORY", "myrveln/immich-smart-stacker")
    headers = {
        "User-Agent": f"immich-smart-stacker/integration (https://github.com/{repository})"
    }
    try:
        with requests.get(
            f"{COMMONS_URL}/w/api.php",
            params={
                "action": "parse",
                "format": "json",
                "page": f"Template:Potd/{day}",
                "prop": "images",
                "formatversion": "2",
            },
            headers=headers,
            timeout=30,
        ) as response:
            response.raise_for_status()
            body = response.json()
        parsed = body.get("parse") if isinstance(body, dict) else None
        images = parsed.get("images") if isinstance(parsed, dict) else None
        if not isinstance(images, list) or not images or not isinstance(images[0], str) or not images[0]:
            raise WikimediaUnavailable("Picture of the Day response did not contain an image")

        filename = quote(images[0], safe="")
        with requests.get(
            f"{COMMONS_URL}/wiki/Special:Redirect/file/{filename}",
            params={"width": 800},
            headers=headers,
            timeout=30,
            stream=True,
        ) as response:
            response.raise_for_status()
            image_data = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                image_data.extend(chunk)
                if len(image_data) > MAX_DOWNLOAD_BYTES:
                    raise WikimediaUnavailable("Wikimedia image exceeded the 10 MiB download limit")
    except requests.RequestException as exc:
        raise WikimediaUnavailable(f"Wikimedia download failed ({type(exc).__name__})") from None
    except ValueError:
        raise WikimediaUnavailable("Wikimedia returned invalid JSON") from None

    try:
        with Image.open(BytesIO(image_data)) as image:
            if image.width * image.height > 16_000_000:
                raise WikimediaUnavailable("Wikimedia image exceeded the decoded pixel limit")
            normalized = ImageOps.exif_transpose(image).convert("RGB")
            normalized.thumbnail((800, 800))
            output = BytesIO()
            normalized.save(output, format="JPEG", quality=95)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise WikimediaUnavailable("Wikimedia did not return a supported raster image") from None

    return PictureOfTheDay(
        date=day,
        source_url=f"{COMMONS_URL}/wiki/File:{filename}",
        image=output.getvalue(),
    )
