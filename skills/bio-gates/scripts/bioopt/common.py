import gzip

GZIP_SUFFIXES = (".gz", ".bgz", ".bgzf")


EDGE_CASES = ("variants", "population", "clustering", "spatial", "response")


class Difference(Exception):
    """Two readable inputs differ under the selected comparison."""


def open_text(path):
    opener = gzip.open if path.suffix.lower() in GZIP_SUFFIXES else open
    return opener(path, "rt", encoding="utf-8-sig", newline="")
