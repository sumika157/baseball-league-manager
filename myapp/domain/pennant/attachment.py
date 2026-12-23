"""ペナントの選手の球団への愛着（#40 K1c）。**純粋な値と規則**で、DB にも Django にも触れない。

愛着は**保存せず導く**（#395 Q2）。材料は直近の契約更改（`RenewalRecord`。契約と、その年の相場から導き直した
満額の更改）と、その球団での実績（生え抜き・在籍年数）だけ。**愛着の唯一の出典**は `derive_attachment`。

- 直近 `RECENT_RENEWALS` 回の更改の「妥結した年俸 ÷ 満額の更改」の対数の平均（満額どおりなら0。冷遇すると負）
- 生え抜きの上乗せと、在籍年数の上乗せ（上限つき）
- 直近 `RECENT_RENEWALS` 年の中の保留の回数だけ引く
- 満額どおり・保留なしなら、生え抜きで長く在籍していても「普通」（`HIGH_FROM` に届かない）。区分が「普通」なら
  人気のスター選手の効きも希望額も、愛着を入れる前と同じ値になる

区分（低い・普通・高い）が効くのは、希望額の倍率（`Attachment.ask_factor`。`salary.asking_salary`）と、人気の
生え抜きのスター選手の倍率（`Attachment.star_factor`。`popularity.star_power`。#395 Q6）の2つ。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import ClassVar

from .contract import Salary

# 数える更改の回数と、保留を数える年の幅（締める年 Y の愛着は Y−3〜Y−1 年の更改から）
RECENT_RENEWALS = 3
# 生え抜きの上乗せ
HOMEGROWN_BONUS = 0.03
# 在籍1年あたりの上乗せと、数える年数の上限（最大 0.05）
SEASON_BONUS = 0.005
MAX_COUNTED_SEASONS = 10
# 保留1回あたりの引き
HOLDOUT_PENALTY = 0.10
# 区分の境（点）: これより下は「低い」、これ以上は「高い」。満額どおりの上乗せの最大（0.08）は「高い」に届かない
LOW_BELOW = -0.08
HIGH_FROM = 0.10


class AttachmentGrade(Enum):
    """愛着の区分。**区分の唯一の出典**。"""

    LOW = "低い"
    NORMAL = "普通"
    HIGH = "高い"

    @property
    def label(self) -> str:
        return self.value


# 区分ごとの希望額の倍率（愛着の低い選手ほど多く求める）と、人気の生え抜きのスター選手の倍率（#395 Q6）
_ASK_FACTORS = {AttachmentGrade.LOW: 1.05, AttachmentGrade.NORMAL: 1.0, AttachmentGrade.HIGH: 0.95}
_STAR_FACTORS = {AttachmentGrade.LOW: 0.5, AttachmentGrade.NORMAL: 1.0, AttachmentGrade.HIGH: 1.25}


@dataclass(frozen=True)
class RenewalRecord:
    """過去の契約更改ひとつ。`year` は締めた年（年俸は翌年のもの）。

    - `salary`: 妥結した翌年の年俸（契約）
    - `fair`: そのときの満額の更改（`salary.fair_renewal`。相場はその年の材料から導き直す）
    - `holdout`: 保留して妥結した（契約の `holdout`）
    """

    year: int
    salary: Salary
    fair: Salary
    holdout: bool = False

    @property
    def pay_score(self) -> float:
        """満額との比の対数（満額どおりなら0、満額より安ければ負）。"""
        return math.log(self.salary.yen / self.fair.yen)


@dataclass(frozen=True, order=True)
class Attachment:
    """選手の球団への愛着（点。0が中立）。"""

    score: float

    NEUTRAL: ClassVar[Attachment]

    @property
    def grade(self) -> AttachmentGrade:
        if self.score < LOW_BELOW:
            return AttachmentGrade.LOW
        if self.score >= HIGH_FROM:
            return AttachmentGrade.HIGH
        return AttachmentGrade.NORMAL

    @property
    def ask_factor(self) -> float:
        """希望額の倍率（普通は1.0）。"""
        return _ASK_FACTORS[self.grade]

    @property
    def star_factor(self) -> float:
        """人気の生え抜きのスター選手の倍率（普通は1.0。#395 Q6）。"""
        return _STAR_FACTORS[self.grade]


Attachment.NEUTRAL = Attachment(0.0)


def derive_attachment(history: Iterable[RenewalRecord], *, homegrown: bool, seasons: int, year: int) -> Attachment:
    """締める年 `year` の愛着。**愛着の唯一の出典**。

    `history` はその球団での過去の更改（新人・外国人・補いの最初の契約は更改ではないので含まない。並びによらない）。
    数えるのは `year` より前の直近 `RECENT_RENEWALS` 年（Y−3〜Y−1 年に締めた更改）だけで、それより前は効かない。
    更改の無い選手の対数の項は0（中立）。`homegrown`・`seasons` はその球団での生え抜きと在籍年数
    （`offseason_player.TrackRecord` の同じ名前の値）。
    """
    recent = [item for item in history if year - RECENT_RENEWALS <= item.year < year]
    pay = sum(item.pay_score for item in recent) / len(recent) if recent else 0.0
    loyalty = (HOMEGROWN_BONUS if homegrown else 0.0) + SEASON_BONUS * min(max(seasons, 0), MAX_COUNTED_SEASONS)
    holdouts = sum(1 for item in recent if item.holdout)
    return Attachment(pay + loyalty - HOLDOUT_PENALTY * holdouts)
