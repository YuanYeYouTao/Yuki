"""Read the public #event>JSON text rows used by scripted model responses."""

import json
from collections.abc import Iterator


def plain_events(content: str) -> Iterator[tuple[int, str]]:
    for line in content.splitlines():
        if not line.startswith("#"):
            continue
        number, _, value = line[1:].partition(">")
        if number.isdecimal() and value.startswith('"'):
            yield int(number), json.loads(value)
