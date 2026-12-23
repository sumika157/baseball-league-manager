"""監督の後任の候補とAI の交代の材料を読む（#210 M2）。

**候補の材料を読む唯一の読み口**（`ManagerMarketReader`）。シーズンを締める処理と、GM が自軍の監督を選ぶタブ（M2b）が
共有する（同じ材料・同じ domain の関数で、同じ候補になる）。読むのは:

- 世界の首脳陣のすべての就任（`StaffRepository.find_history`。前監督の候補と、いまの監督の在任年数）
- 世界で引退した選手の経歴（`ManagerCandidateQuery.careers`。締める年の前年までに引退した、候補の年齢の幅の人だけ）
- AI の交代に要る過去の最終順位（`LeagueFinishReader`。重いので、在任3年目以降の監督のいる AI 球団があるときだけ。
  `manager_market.history_years_needed`）

判定と候補の導出は domain（`domain/pennant/manager_market.py`）が行い、ここは読んで渡すだけ。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ..domain.pennant.finish_class import ClubFinish, club_finishes
from ..domain.pennant.manager_market import RetiredCareer, candidate_birth_window, history_years_needed
from ..domain.pennant.postseason import LeagueFinish
from ..domain.pennant.staff import StaffAssignment
from ..domain.pennant.world import World
from ..domain.repositories import StaffRepository
from .pennant_race import LeagueFinishReader
from .queries import ManagerCandidateQuery


@dataclass(frozen=True)
class ManagerMarket:
    """締める年の監督の人事の材料（DB から読んだ値だけで、判定はしていない）。

    - `history`: 世界の首脳陣のすべての就任（人つき）
    - `careers`: 候補になりうる引退した選手の経歴（生年月日で絞っただけ。条件の判定は domain）
    - `finishes`: 年 → 球団 → 公式戦の最終順位（AI の交代の判定に要る年だけ。要らなければ空）
    """

    history: tuple[StaffAssignment, ...]
    careers: tuple[RetiredCareer, ...]
    finishes: Mapping[int, Mapping[int, ClubFinish]]


def finishes_of(year: int, leagues: Iterable[LeagueFinish]) -> dict[int, ClubFinish]:
    """リーグごとの最終順位（全順序）を、球団ごとの順位にする。"""
    return club_finishes(year, [[row.team_id for row in league.standings] for league in leagues])


class ManagerMarketReader:
    """監督の人事の材料の読み口（世界ひとつ。リポジトリと参照クエリは世界の範囲で組み立てて渡す）。"""

    def __init__(
        self, *, staff: StaffRepository, candidates: ManagerCandidateQuery, finishes: LeagueFinishReader
    ) -> None:
        self._staff = staff
        self._candidates = candidates
        # 過去の年の公式戦の最終順位（締める年の分は、締める処理が既に読んだものを渡す）
        self._finishes = finishes

    def read(self, world: World, year: int, *, closing_finishes: Sequence[LeagueFinish]) -> ManagerMarket:
        """締める年 `year` の材料を読む。`closing_finishes` は締める処理が読んだ締める年の最終順位。"""
        history = tuple(self._staff.find_history())
        born_from, born_to = candidate_birth_window(year)
        careers = tuple(self._candidates.careers(year - 1, born_from=born_from, born_to=born_to))
        needed = history_years_needed(
            history, year=year, managed_team_id=world.managed_team_id, start_year=world.start_year
        )
        finishes: dict[int, dict[int, ClubFinish]] = {}
        if needed:
            finishes[year] = finishes_of(year, closing_finishes)
            for season in needed:
                finishes[season] = finishes_of(season, self._finishes.finishes(season))
        return ManagerMarket(history=history, careers=careers, finishes=finishes)
