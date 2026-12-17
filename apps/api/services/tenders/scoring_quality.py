"""比较评分项正文的字符二元组和公共前缀，不参与起草和组卷。"""

import re

SCORING_DUP_JACCARD = 0.6  # 超过该值视为重复度偏高，便于暴露模板复制。
SCORING_SEVERE_JACCARD = 0.8  # 超过该值视为严重重复，仍只告警不中断生成。


def scoring_uniqueness(texts: list[str]) -> dict:
    """Return pairwise character 2-gram overlap and common-prefix diagnostics."""

    def normalize(value: str) -> str:
        return re.sub(
            r"[\s，。！？；：、,.!?;:'\"“”‘’（）()【】\[\]{}<>《》]+", "", str(value or "")
        )

    normalized = [normalize(text) for text in texts]

    def grams(value: str) -> set[str]:
        return {value[index : index + 2] for index in range(max(0, len(value) - 1))}

    # 每个评分项只分词一次，保持原有的配对顺序和严格大于阈值的判定。
    pairs = [grams(value) for value in normalized]
    pairwise = []
    dup_count = 0
    severe_count = 0
    max_jaccard = 0.0
    max_pair = None
    for left in range(len(normalized)):
        for right in range(left + 1, len(normalized)):
            a, b = pairs[left], pairs[right]
            score = len(a & b) / max(1, len(a | b))
            row = {"i": left, "j": right, "jaccard": score}
            pairwise.append(row)
            if score > SCORING_DUP_JACCARD:
                dup_count += 1
            if score > SCORING_SEVERE_JACCARD:
                severe_count += 1
            if score > max_jaccard:
                max_jaccard = score
                max_pair = [left, right]
    common_prefix_len = 0
    if normalized:
        common_prefix_len = len(normalized[0])
        for value in normalized[1:]:
            limit = min(common_prefix_len, len(value))
            index = 0
            while index < limit and normalized[0][index] == value[index]:
                index += 1
            common_prefix_len = index
    return {
        "pairwise": pairwise,
        "max_jaccard": max_jaccard,
        "max_pair": max_pair,
        "common_prefix_len": common_prefix_len,
        "dup_count": dup_count,
        "severe_count": severe_count,
    }
