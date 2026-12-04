from io import BytesIO
from PIL import Image, ImageOps

AVATAR_MAX_BYTES = 2 * 1024 * 1024
AVATAR_SIZE = 256
AVATAR_MAX_PIXELS = 25_000_000
AVATAR_FORMATS = ('PNG', 'JPEG')

MSG_BAD_IMAGE = 'Please upload a PNG or JPEG image.'
MSG_TOO_LARGE = 'The picture must be 2 MB or smaller.'


class AvatarError(Exception):
    """An uploaded picture cannot be used as an avatar."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _decode(raw):
    # `formats` limits Pillow to the two decoders we accept, whatever the
    # filename or content type claimed. A JPEG with a multi-picture header
    # (common from phones) still opens here, reported as MPO.
    try:
        image = Image.open(BytesIO(raw), formats=AVATAR_FORMATS)
        if image.width * image.height > AVATAR_MAX_PIXELS:
            raise AvatarError(MSG_BAD_IMAGE)
        image.load()
        return ImageOps.exif_transpose(image)
    except AvatarError:
        raise
    except Exception as exc:
        raise AvatarError(MSG_BAD_IMAGE) from exc


def process_avatar(raw: bytes) -> bytes:
    """Turn an uploaded picture into the 256x256 PNG that gets stored."""
    if len(raw) > AVATAR_MAX_BYTES:
        raise AvatarError(MSG_TOO_LARGE)
    image = _decode(raw)
    has_alpha = image.mode in ('RGBA', 'LA', 'PA') or \
        'transparency' in image.info
    image = image.convert('RGBA' if has_alpha else 'RGB')
    image = ImageOps.fit(image, (AVATAR_SIZE, AVATAR_SIZE),
                         Image.Resampling.LANCZOS)
    image.info.clear()
    out = BytesIO()
    image.save(out, 'PNG', optimize=True)
    return out.getvalue()
