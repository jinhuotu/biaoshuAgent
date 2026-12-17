import re

_COMPACT = re.compile(r"[\s/（）()【】\[\]:：·,，。、\-—_“”\"']+")


def compact_text(text: str) -> str:
    return _COMPACT.sub("", text or "").lower()
