"""What an image-generation request is held for, beyond its prompt (M-55, ADR-0065).

`core.estimate` counts the prompt; this module gives it the output ceiling from the catalog's
tokens per image (`core.image_sizes`) and moves the reference images to the image input price
where the entry has one. Pure: no I/O.
"""

from collections.abc import Mapping

from spendgate.core.catalog import Limits, PriceEntry
from spendgate.core.errors import Refusal
from spendgate.core.held_meters import IMAGE_INPUT_METER
from spendgate.core.image_sizes import image_hold

# What the pipeline puts beside an image edit's form fields: its image and mask files.
IMAGE_FILES = "image_files"


def output_ceiling(body: Mapping[str, object], entry: PriceEntry) -> int | Refusal:
    """The image output tokens the hold assumes, or the refusal (`image_sizes.image_ceiling`)."""
    limits = entry.limits or Limits()
    return image_hold(body, limits.image_output_tokens, limits.max_output_tokens, entry.id)


def references(body: Mapping[str, object]) -> int:
    """How many reference images (and masks) an edit carries."""
    files = body.get(IMAGE_FILES, ())
    return len(files) if isinstance(files, tuple | list) else 0


def split(entry: PriceEntry, tokens: int, held_images: int) -> tuple[int, int]:
    """(input tokens, reference image tokens): `held_images` of the input tokens are reference
    images, moved to `image_input_per_mtok` where the entry prices it, off the text price."""
    if getattr(entry.meters, IMAGE_INPUT_METER) is None:
        return tokens, 0
    return tokens - held_images, held_images
