"""提示单摘句复核：只按当前签发卡片的正文事实裁决。

规则（见任务说明与 docs/SPEC.md）：

* 摘录入口只认当前激活代际里的签发修订；请求里标注的旧修订只作为摘句
  出处，绝不能把旧版正文当作当前版文字返回。
* 修订对不上时，以提示单摘句的文字事实在当前正文中重新定位：
  仍能逐字找到（或仅差排版空白）则“沿用”，返回当前修订号与当前正文
  中的 passage；找不到则拒签。
* 字符偏移（start/end）只是旧排版坐标，不能用来切当前版正文。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class QuoteMatch:
    """摘句在当前签发正文中的落点。"""

    quote: str
    start: int
    end: int
    basis: str  # SPAN：同修订坐标直取；EXACT：逐字命中；LAYOUT：忽略排版空白后命中


def _compact_whitespace(value):
    return [index for index, char in enumerate(value) if not char.isspace()]


def locate_passage(body, fact):
    """在 ``body`` 中按正文事实定位摘句 ``fact``。

    先要求逐字包含；失败后忽略空白差异（换行/缩进等排版因素）再定位，
    并把紧凑匹配映射回原始坐标，返回当前版正文里的真实片段。
    找不到时返回 ``None``，由调用方裁决拒签。
    """
    if not isinstance(body, str) or not isinstance(fact, str) or not fact.strip():
        return None
    position = body.find(fact)
    if position >= 0:
        return QuoteMatch(fact, position, position + len(fact), 'EXACT')

    kept = _compact_whitespace(body)
    compact_body = ''.join(body[index] for index in kept)
    compact_fact = ''.join(char for char in fact if not char.isspace())
    if not compact_fact:
        return None
    hit = compact_body.find(compact_fact)
    if hit < 0:
        return None
    start = kept[hit]
    end = kept[hit + len(compact_fact) - 1] + 1
    return QuoteMatch(body[start:end], start, end, 'LAYOUT')


def span_slice(body, start, end):
    """按半开区间校验并切取出处正文；坐标越界返回 ``None``。"""
    if not isinstance(body, str) or not isinstance(start, int) or not isinstance(end, int):
        return None
    if start < 0 or end <= start or end > len(body):
        return None
    return body[start:end]
