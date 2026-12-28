from io import BytesIO

import imagehash
from PIL import Image

from tests.integration.assets import make_asset_image


def _perceptual_hash(image_kind: str, variation: int = 0) -> imagehash.ImageHash:
    image = Image.open(BytesIO(make_asset_image(image_kind, variation)))
    return imagehash.phash(image)


def test_generated_matching_fixtures_are_visually_similar():
    first = _perceptual_hash("matching", 0)
    second = _perceptual_hash("matching", 3)

    assert first - second <= 8


def test_generated_nonmatch_fixture_is_visually_distinct():
    matching = _perceptual_hash("matching")
    nonmatch = _perceptual_hash("different")

    assert matching - nonmatch > 8
