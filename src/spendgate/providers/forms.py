"""Multipart form bodies the adapters send: a transcription's audio, an image edit's pictures.

The boundary is random per body, and every part is written from values the adapter checked; no
header the client sent is copied.
"""

import secrets
from collections.abc import Mapping

from spendgate.providers.port import Json

type Upload = tuple[str, str, str, bytes]  # form name, file name, media type, bytes


def _values(value: Json) -> list[Json]:
    return value if isinstance(value, list) else [value]


def form(fields: Mapping[str, Json], files: list[Upload]) -> tuple[str, bytes]:
    """Content type and body of a multipart form: the text fields, then the files in order."""
    boundary = secrets.token_hex(16)
    chunks: list[bytes] = []
    for name, value in fields.items():
        for v in _values(value):
            text = str(v).lower() if isinstance(v, bool) else str(v)
            chunks.append(_part(boundary, name, "", text.encode()))
    for name, filename, media, data in files:
        head = f'; filename="{filename}"\r\nContent-Type: {media}'
        chunks.append(_part(boundary, name, head, data))
    chunks.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _part(boundary: str, name: str, extra: str, data: bytes) -> bytes:
    head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'
    return head.encode() + data + b"\r\n"
