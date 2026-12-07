"""Keep desktop script and stylesheet types independent of Windows registry entries."""
from __future__ import annotations

import mimetypes


def install() -> None:
    # add_type initializes platform mappings before applying these overrides.
    for extension, media_type in (
        ('.js', 'text/javascript'),
        ('.mjs', 'text/javascript'),
        ('.css', 'text/css'),
    ):
        mimetypes.add_type(media_type, extension)
