"""公式戦の最終順位の区分（Aクラス・Bクラスと最下位。#210 M2）。**純粋な値と規則**で、DB にも Django にも触れない。

**Aクラス・Bクラスの判定の唯一の出典。** AI 球団の監督の交代（`manager_market.ai_manager_change`）が読み、
オーナーの目標（#208 E4）も同じものを読む。

- 上位 `team_count // 2` 球団が Aクラス（6球団なら3位まで、5球団なら2位まで、2球団なら1位）、残りが Bクラス
- 1球団だけのリーグは順位を競わないので、Aクラスで最下位でもない（交代の材料にしない）
- 順位は最終順位の全順序（同率は規定で決めた並び。`postseason.LeagueFinish`）の1始まりの位置
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum


class FinishClass(Enum):
    """最終順位の区分。値は画面の表記。"""

    A = "Aクラス"
    B = "Bクラス"

    @property
    def label(self) -> str:
        return self.value


def a_class_size(team_count: int) -> int:
    """Aクラスの球団の数（上位 `team_count // 2`。1球団のリーグは1）。"""
    return max(1, team_count // 2)


def finish_class(rank: int, team_count: int) -> FinishClass:
    """`team_count` 球団のリーグで `rank` 位の区分。"""
    return FinishClass.A if rank <= a_class_size(team_count) else FinishClass.B


def is_last_place(rank: int, team_count: int) -> bool:
    """最下位か（1球団のリーグは最下位にしない）。"""
    return team_count >= 2 and rank == team_count


@dataclass(frozen=True)
class ClubFinish:
    """球団の、ある年の公式戦の最終順位（`rank` 位 / `team_count` 球団）。"""

    team_id: int
    year: int
    rank: int
    team_count: int

    @property
    def finish_class(self) -> FinishClass:
        return finish_class(self.rank, self.team_count)

    @property
    def is_last_place(self) -> bool:
        return is_last_place(self.rank, self.team_count)


def club_finishes(year: int, leagues: Iterable[Sequence[int]]) -> dict[int, ClubFinish]:
    """リーグごとの最終順位（球団の id を1位から並べたもの）を、球団ごとの順位にする。試合の無いリーグは空で渡す。"""
    return {
        team_id: ClubFinish(team_id=team_id, year=year, rank=rank, team_count=len(order))
        for order in leagues
        for rank, team_id in enumerate(order, start=1)
    }
