import re
from hashlib import sha256


def key(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()


ARTICLE_LABEL = re.compile(
    r"\bArt(?:ikel)?\.?\s*[-–]?\s*(?:Nr\.?|Nummer)\s*:?\s*"
    r"([A-Z0-9]+(?:[./_-][A-Z0-9]+)*)(?=\s|[,;:]|$)",
    re.I,
)


def labeled_sku(name, description):
    matches = {
        value
        for text in (name, description)
        for value in ARTICLE_LABEL.findall(text)
        if any(c.isdigit() for c in value)
    }
    return matches.pop() if len(matches) == 1 else ""
