"""HTTP wire form of source blocks (see docreader.parser.source_locator)."""


def source_blocks(document) -> list:
    """Convert a document's source blocks to their wire form.

    Malformed entries are skipped: positions are an optional extra and must
    never fail a parse.
    """
    out = []
    for block in getattr(document, "source_blocks", None) or []:
        try:
            start, end = int(block["start"]), int(block["end"])
            locator = block["locator"]
            if end <= start or start < 0 or end > len(document.content) or not locator.get("type"):
                continue
            out.append(dict(start=start, end=end, locator=locator))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out
