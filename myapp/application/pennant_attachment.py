"""ペナントの選手の愛着（#40 K1c）の材料の読み口。**愛着の材料を読む唯一の口**（`AttachmentReader`）。

愛着は保存せず、締める年 Y の直近の契約更改から導く（#395 Q2。規則は domain の `attachment.derive_attachment`）。
材料は次の4つで、どれも世界の範囲と年で読む（選手の id を並べた大きな IN を作らない）:

- 契約（`SalaryContractRepository.find_by_year`。Y−3〜Y 年。保留の印 `holdout` を含む）
- 能力（`RatingsRepository.find_by_year`）と出場機会（`SeasonPlayingTimeQuery.for_years`）。Y−3〜Y−1 年
- 表彰の数（`AwardRepository.count_by_player_through`。その年までに締めた年）

過去の年の相場は保存していないので、締めたときと同じ材料（`salary.MarketFacts`）から導き直し、満額の更改を作る
（`salary.past_renewal`）。更改として数えるのは、前の年にも契約があり、前の年と翌年に同じ球団に在籍していた年だけ
（新人・獲得した外国人・補った値の最初の契約は更改ではない。#395 の事実3）。
世界の開幕年より前の年は読まない（開幕年の契約は世界の作成が補いで書いた最初の契約）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..domain.entities import Stint
from ..domain.pennant.attachment import RECENT_RENEWALS, Attachment, RenewalRecord, derive_attachment
from ..domain.pennant.contract import SalaryContract
from ..domain.pennant.offseason_player import OffseasonPlayer, is_at_club
from ..domain.pennant.retirement import PlayingTime
from ..domain.pennant.salary import MarketFacts, market_facts_of, past_renewal
from ..domain.repositories import AwardRepository, RatingsRepository, SalaryContractRepository
from ..domain.simulation.ratings import BatterRatings, PitcherRatings
from ..domain.value_objects import ContractStatus
from .queries import SeasonPlayingTimeQuery


@dataclass(frozen=True)
class AttachmentSubject:
    """愛着を導く選手ひとり。締める年 Y に球団 `team_id` に在籍する選手（締める処理の材料 `OffseasonPlayer`）と、
    その選手の全在籍（`Stint`。過去の年の区分と、同じ球団に在籍したかを見る）。"""

    player: OffseasonPlayer
    team_id: int
    career: tuple[Stint, ...]


class AttachmentReader:
    """愛着の材料の読み口（世界ひとつ。リポジトリと参照クエリは世界の範囲で組み立てて渡す）。"""

    def __init__(
        self,
        *,
        contracts: SalaryContractRepository,
        ratings: RatingsRepository,
        playing_time: SeasonPlayingTimeQuery,
        awards: AwardRepository,
    ) -> None:
        self._contracts = contracts
        self._ratings = ratings
        self._playing_time = playing_time
        self._awards = awards

    def attachments(
        self, year: int, subjects: Sequence[AttachmentSubject], *, start_year: int
    ) -> dict[int, Attachment]:
        """締める年 `year` の選手ごとの愛着（選手 id → 愛着）。更改の無い選手も実績（生え抜き・在籍年数）から導く。"""
        histories = self.histories(year, subjects, start_year=start_year)
        return {
            subject.player.player_id: derive_attachment(
                histories.get(subject.player.player_id, ()),
                homegrown=subject.player.track_record.homegrown,
                seasons=subject.player.track_record.seasons,
                year=year,
            )
            for subject in subjects
        }

    def histories(
        self, year: int, subjects: Sequence[AttachmentSubject], *, start_year: int
    ) -> dict[int, tuple[RenewalRecord, ...]]:
        """締める年 `year` より前の直近 `RECENT_RENEWALS` 年の、選手ごとの更改の記録（古い順）。

        更改の無い選手は含まない。
        """
        years = [past for past in range(year - RECENT_RENEWALS, year) if past >= start_year]
        if not years or not subjects:
            return {}
        contracts = {
            covered: {item.player_id: item for item in self._contracts.find_by_year(covered)}
            for covered in [*years, years[-1] + 1]
        }
        renewed_by_year = {
            past: renewed
            for past in years
            if (
                renewed := [
                    subject
                    for subject in subjects
                    if _is_renewal(subject, contracts[past], contracts[past + 1], year=past)
                ]
            )
        }
        # 出場機会は更改のあった年をまとめて1回で読む（年ごとに読むと締める処理が約0.3秒遅くなる）
        playing_by_year = self._playing_time.for_years(list(renewed_by_year))
        result: dict[int, list[RenewalRecord]] = {}
        for past, renewed in renewed_by_year.items():
            ratings = {item.player_id: item.ratings for item in self._ratings.find_by_year(past)}
            playing = playing_by_year.get(past, {})
            titles = self._awards.count_by_player_through(past)
            for subject in renewed:
                player_id = subject.player.player_id
                after = contracts[past + 1][player_id]
                result.setdefault(player_id, []).append(
                    past_renewal(
                        year=past,
                        previous=contracts[past][player_id].salary,
                        salary=after.salary,
                        facts=_market_facts(subject, past, ratings, playing, titles),
                        holdout=after.holdout,
                    )
                )
        return {player_id: tuple(records) for player_id, records in result.items()}


def _is_renewal(
    subject: AttachmentSubject,
    before: Mapping[int, SalaryContract],
    after: Mapping[int, SalaryContract],
    *,
    year: int,
) -> bool:
    """`year` 年を締めたときの更改か（前の年にも契約があり、翌年の契約が翌年から始まり、両年とも同じ球団に在籍）。"""
    player_id = subject.player.player_id
    following = after.get(player_id)
    return (
        player_id in before
        and following is not None
        and following.first_year == year + 1
        and is_at_club(subject.career, team_id=subject.team_id, year=year)
        and is_at_club(subject.career, team_id=subject.team_id, year=year + 1)
    )


def _market_facts(
    subject: AttachmentSubject,
    year: int,
    ratings: Mapping[int, BatterRatings | PitcherRatings],
    playing: Mapping[int, PlayingTime],
    titles: Mapping[int, int],
) -> MarketFacts:
    """`year` 年を締めたときの相場の材料（締める処理と同じ `salary.market_facts_of` を通す）。

    区分は締めた後（翌年）の区分。
    """
    player_id = subject.player.player_id
    return market_facts_of(
        subject.player,
        year=year,
        ratings=ratings.get(player_id),
        contract=_contract_in(subject, year + 1),
        playing=playing.get(player_id, PlayingTime()),
        titles=titles.get(player_id, 0),
    )


def _contract_in(subject: AttachmentSubject, year: int) -> ContractStatus | None:
    """その球団での `year` 年の区分（`Team.contract_in` と同じ判定。1つでも支配下なら支配下）。

    在籍が無ければ None（`salary_basis` が支配下として扱う。更改として数える年は両年の在籍を
    確かめてあるので届かない）。
    """
    statuses = [
        stint.contract_in(year) for stint in subject.career if stint.team_id == subject.team_id and stint.covers(year)
    ]
    if not statuses:
        return None
    return ContractStatus.REGISTERED if ContractStatus.REGISTERED in statuses else ContractStatus.DEVELOPMENTAL
