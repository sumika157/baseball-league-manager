"""実データのリーグから、複数のシーズンを続けて回し、オフの規則（成長・衰え・引退・ドラフト）を確かめる。

`simulate_sample --from-real-leagues ... --seasons N` の中身。**DB には一切書かない**（実データを読み、
推定・シミュレーション・オフはメモリの上だけで行う）。

    1年目: 実成績から能力を推定 → 1シーズン回す
    シーズン中: 判定日（6月1日・7月1日）に AI の期中の昇格（`decide_midseason_promotions`。#170 P3b）と、その後で
    外国人の獲得（`decide_midseason_signings`。#169 F3）を全球団で回す
    （人数はメモリの上の現役で数える近似。アプリは参照クエリでその年の在籍を数える）
    シーズンの間: 出場機会（シミュレーションした試合から数える）で `plan_offseason` を回し、結果（獲得した外国人と
    新人を含む）を適用
    2年目以降: 翌年の能力で1シーズン回す

シーズンごとに、水準の表（実データと並べる）・タイトル争い・年齢と能力の分布・入れ替わり・錨の補正・
外国人の打席と投球回の割合・獲得した外国人と戦力の穴との対応（#169）・球団の人気と入場率の見込み（#208 E1）を出す。
曲線や引退の倍率を直したら、ここで3シーズンの分布を読んで確かめる（Wiki「ペナントモードの仕組み」の「実測値」）。
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from functools import partial
from statistics import fmean, median, pstdev

from myapp.application.pennant_payroll_cap import cap_of
from myapp.application.pennant_world import ForkSource
from myapp.domain.pennant.attachment import Attachment, AttachmentGrade, RenewalRecord, derive_attachment
from myapp.domain.pennant.contract import Salary
from myapp.domain.pennant.development import (
    MidseasonClub,
    MidseasonProspect,
    decide_midseason_promotions,
    development_start_year,
    is_contract_expiring,
)
from myapp.domain.pennant.draft import Draftee, DraftRoute, DraftTeam
from myapp.domain.pennant.draft_meeting import DraftContext
from myapp.domain.pennant.draft_order import DraftOrderRule, DraftStandings
from myapp.domain.pennant.finance import OKU, ClubFinance, FinanceInputs, club_finance
from myapp.domain.pennant.finish_class import ClubFinish, club_finishes
from myapp.domain.pennant.foreign_market import (
    ForeignSigning,
    MidseasonForeignClub,
    decide_midseason_signings,
    position_hole,
    sign_midseason,
    squad_holes,
    world_strength,
)
from myapp.domain.pennant.fork import with_birth_date
from myapp.domain.pennant.initial_ratings import age_at_season_start
from myapp.domain.pennant.manager_market import CandidateOrigin, RetiredCareer, plan_manager_changes
from myapp.domain.pennant.offseason import (
    Departures,
    OffseasonClub,
    OffseasonPlan,
    OffseasonPlayer,
    plan_departures,
    plan_offseason,
    renewal_budget,
)
from myapp.domain.pennant.offseason_player import overall_value, player_age
from myapp.domain.pennant.payroll_cap import PayrollCap
from myapp.domain.pennant.popularity import (
    PENNANT_DEFAULT_CAPACITY,
    Popularity,
    PopularityFactors,
    initial_popularity,
    next_popularities,
)
from myapp.domain.pennant.ratings import PlayerRatings
from myapp.domain.pennant.reinforcement import MidseasonRegistration, RegistrationKind
from myapp.domain.pennant.retirement import PlayingTime
from myapp.domain.pennant.salary import (
    decide_renewals,
    initial_salary,
    payroll,
    rookie_salary,
    salary_basis,
)
from myapp.domain.pennant.schedule import ScheduleRules
from myapp.domain.pennant.staff import (
    Appointment,
    ManagerChanges,
    StaffAssignment,
    StaffDeparture,
    StaffMember,
    StaffRole,
    plan_opening_managers,
    tactics_of,
)
from myapp.domain.pennant.ticket_price import TicketPrice, ai_ticket_price
from myapp.domain.pennant.world import WorldScope, league_priority
from myapp.domain.simulation.game_day import simulated_attendance
from myapp.domain.simulation.levels import UsageTally
from myapp.domain.simulation.manager import ClubRoster, SimBatter, SimPitcher, choose_active_roster
from myapp.domain.simulation.randomness import game_seed, make_random
from myapp.domain.simulation.ratings import PitcherRatings, potential_multiplier
from myapp.domain.simulation.tactics import TacticAxis, TacticLevel
from myapp.domain.value_objects import BattingLine, ContractStatus, ForeignPlayerRules, PitchingLine, Position, Profile
from myapp.management.estimate_check import (
    LEVEL_LABELS,
    average_titles,
    estimate_from_source,
    format_comparison,
    format_distribution,
    format_usage,
    league_titles,
    play_season,
    summarize,
)
from myapp.presentation.views import build_pennant_world_service


@dataclass(frozen=True)
class Member:
    """メモリ上の現役の選手。"""

    player_id: int
    team_id: int
    league_id: int
    name: str
    position: Position
    profile: Profile
    number: str
    joined_year: int
    ratings: PlayerRatings
    # 今の契約区分（分岐元の `Stint.contract_now`。新人は `Draftee.contract`）。育成は1軍の候補に入れない
    contract: ContractStatus
    # 育成から支配下に上がった年（分岐元の `Stint.promoted_year`・オフの昇格は翌年。#170）
    promoted_year: int | None = None
    # その年の年俸（#40 K1a。分岐した選手は `initial_salary`、新人と獲得した外国人はその年俸、残る選手は更改の額）
    salary: Salary | None = None


@dataclass(frozen=True)
class TeamInfo:
    team_id: int
    league_id: int
    name: str
    foreign_rules: ForeignPlayerRules
    registered_limit: int | None


def _id(value: int | None) -> int:
    assert value is not None, "保存済みの集約には id がある"
    return value


def initial_members(
    source: ForkSource, ratings: dict[int, PlayerRatings], *, year: int
) -> tuple[list[Member], dict[int, TeamInfo], set[str]]:
    """分岐元の現在の選手を、メモリ上の状態にする。生年月日が空の選手は推定で補う。"""
    members: list[Member] = []
    teams: dict[int, TeamInfo] = {}
    names: set[str] = set()
    for league, league_teams in zip(source.leagues, source.rosters, strict=True):
        for team in league_teams:
            teams[_id(team.id)] = TeamInfo(
                _id(team.id),
                _id(league.id),
                team.name,
                league.foreign_rules,
                league.registered_player_limit,
            )
            for player in team.active_players:
                stint = team.current_stint(player)
                assert stint is not None
                draft = player.profile.draft
                members.append(
                    Member(
                        player_id=_id(player.id),
                        team_id=_id(team.id),
                        league_id=_id(league.id),
                        name=player.name,
                        position=player.position,
                        profile=with_birth_date(player.profile, year),
                        number=stint.number.value,
                        joined_year=year,
                        ratings=ratings[_id(player.id)],
                        contract=stint.contract_now,
                        promoted_year=stint.promoted_year,
                        salary=initial_salary(
                            salary_basis(
                                position=player.position,
                                ratings=ratings[_id(player.id)].ratings,
                                contract=stint.contract_now,
                                is_foreign=player.profile.is_foreign_player,
                                entered_year=year if draft is None else draft.entry_year,
                                year=year,
                            )
                        ),
                    )
                )
    for league_teams in source.rosters:
        for team in league_teams:
            names.update(player.name for player in team.players)
    return members, teams, names


def rosters_of(
    members: Sequence[Member], teams: dict[int, TeamInfo]
) -> tuple[dict[int, ClubRoster], dict[int, list[int]]]:
    """1軍の登録（`choose_active_roster`）と、リーグごとの球団 id。"""
    rosters = {}
    leagues: dict[int, list[int]] = {}
    for team_id, club in pools_of(members, teams).items():
        team = teams[team_id]
        rosters[team_id] = choose_active_roster(club, rules=team.foreign_rules)
        leagues.setdefault(team.league_id, []).append(team_id)
    return rosters, leagues


def pools_of(members: Sequence[Member], teams: dict[int, TeamInfo]) -> dict[int, ClubRoster]:
    """球団ごとの登録候補（支配下の全員。育成は入れない）。"""
    batters: dict[int, list[SimBatter]] = {team_id: [] for team_id in teams}
    pitchers: dict[int, list[SimPitcher]] = {team_id: [] for team_id in teams}
    for member in members:
        if member.contract is ContractStatus.DEVELOPMENTAL:
            continue
        rating = member.ratings.ratings
        foreign = member.profile.is_foreign_player
        if isinstance(rating, PitcherRatings):
            pitchers[member.team_id].append(SimPitcher(member.player_id, member.name, rating, foreign))
        else:
            batters[member.team_id].append(
                SimBatter(
                    member.player_id, member.name, member.position, rating, foreign, throws=member.profile.throws
                )
            )
    return {
        team_id: ClubRoster(team_id, team.name, tuple(batters[team_id]), tuple(pitchers[team_id]))
        for team_id, team in teams.items()
    }


@dataclass
class MidseasonTally:
    """1シーズンの AI の期中の補強（昇格は #170 P3b、外国人の獲得は #169 F3）。メモリの上で、判定日ごとに `review` が
    数える。"""

    registrations: dict[int, list[MidseasonRegistration]]
    # シーズン中の支配下の最大（球団ごとの、判定日の後の人数の最大）
    max_registered: int = 0
    # 期中に獲得した外国人（獲得の順）
    signings: list[ForeignSigning] = field(default_factory=list)
    # その年の球団ごとの年俸の上限（#40 K1b。前年の収入から）
    caps: dict[int, PayrollCap] = field(default_factory=dict)

    def _of(self, kind: RegistrationKind) -> list[MidseasonRegistration]:
        return [item for items in self.registrations.values() for item in items if item.kind is kind]

    @property
    def count(self) -> int:
        """期中の昇格の人数。"""
        return len(self._of(RegistrationKind.PROMOTION))

    @property
    def most(self) -> int:
        """1球団の期中の昇格の最多。"""
        return max(Counter(item.team_id for item in self._of(RegistrationKind.PROMOTION)).values(), default=0)


def midseason_review(
    members: list[Member],
    teams: dict[int, TeamInfo],
    tally: MidseasonTally,
    names: set[str],
    on: date,
    *,
    seed: int,
) -> dict[int, ClubRoster] | None:
    """判定日に AI の期中の昇格（`decide_midseason_promotions`）と、昇格の後の球団で外国人の獲得
    （`decide_midseason_signings`）を回し、上げた選手と獲得した外国人を `members` に書き込む（その場で置き換え・
    足す）。名簿が変わった球団があれば、新しい1軍の登録を返す。メモリの上には受け持つ球団が無いので、全球団が対象。
    獲得した外国人の名前は `names` に足す。"""
    pools = pools_of(members, teams)
    clubs = []
    for team_id, team in teams.items():
        own = [m for m in members if m.team_id == team_id]
        clubs.append(
            MidseasonClub(
                team_id=team_id,
                is_managed=False,
                pool=pools[team_id],
                foreign_rules=team.foreign_rules,
                development=tuple(
                    MidseasonProspect(m.player_id, m.position, m.ratings.ratings)
                    for m in own
                    if m.contract is ContractStatus.DEVELOPMENTAL
                ),
                registered_count=sum(1 for m in own if m.contract is ContractStatus.REGISTERED),
                registered_limit=team.registered_limit,
                used_numbers=frozenset(m.number for m in own),
                registrations=tuple(tally.registrations.get(team_id, ())),
            )
        )
    promotions = {p.player_id: p for p in decide_midseason_promotions(clubs, on=on, world_seed=seed)}
    for index, member in enumerate(members):
        if member.player_id in promotions:
            members[index] = replace(
                member,
                contract=ContractStatus.REGISTERED,
                number=promotions[member.player_id].number,
                promoted_year=on.year,
            )
            tally.registrations.setdefault(member.team_id, []).append(
                MidseasonRegistration(member.team_id, member.player_id, on, RegistrationKind.PROMOTION)
            )
    signings = _midseason_signings(members, teams, tally, names, on, seed=seed)
    registered = Counter(m.team_id for m in members if m.contract is ContractStatus.REGISTERED)
    tally.max_registered = max(tally.max_registered, *registered.values())
    return rosters_of(members, teams)[0] if promotions or signings else None


def _midseason_signings(
    members: list[Member], teams: dict[int, TeamInfo], tally: MidseasonTally, names: set[str], on: date, *, seed: int
) -> list[ForeignSigning]:
    """昇格の後の球団で、AI の期中の外国人の獲得を回して `members` に足す（アプリの `MidseasonReview` と同じ順）。"""
    pools = pools_of(members, teams)
    clubs = []
    for team_id, team in teams.items():
        own = [m for m in members if m.team_id == team_id]
        clubs.append(
            MidseasonForeignClub(
                team_id=team_id,
                is_managed=False,
                pool=pools[team_id],
                foreign_rules=team.foreign_rules,
                payroll=payroll(m.salary for m in own if m.salary is not None),
                payroll_cap=tally.caps[team_id],
                registered_count=sum(1 for m in own if m.contract is ContractStatus.REGISTERED),
                registered_limit=team.registered_limit,
                signed_on=tuple(
                    item.registered_on
                    for item in tally.registrations.get(team_id, ())
                    if item.kind is RegistrationKind.SIGNING
                ),
            )
        )
    signings: list[ForeignSigning] = []
    next_id = max(m.player_id for m in members) + 1
    for candidate in decide_midseason_signings(clubs, on=on, world_seed=seed, used_names=names):
        own = [m for m in members if m.team_id == candidate.team_id]
        signing = sign_midseason(
            candidate,
            world_seed=seed,
            used_names=names,
            used_numbers=frozenset(m.number for m in own),
            surname_counts=Counter(m.profile.back_name.split(".")[-1] for m in own if m.profile.back_name),
        )
        player_id = next_id + len(signings)
        members.append(
            Member(
                player_id=player_id,
                team_id=signing.team_id,
                league_id=teams[signing.team_id].league_id,
                name=signing.name,
                position=signing.position,
                profile=signing.profile,
                number=signing.number,
                joined_year=on.year,
                ratings=PlayerRatings(player_id, on.year, signing.ratings),
                contract=signing.contract,
                salary=signing.salary,
            )
        )
        tally.registrations.setdefault(signing.team_id, []).append(
            MidseasonRegistration(signing.team_id, player_id, on, RegistrationKind.SIGNING)
        )
        signings.append(signing)
    tally.signings.extend(signings)
    return signings


def format_midseason(tally: MidseasonTally, teams: int) -> str:
    """そのシーズンの AI の期中の昇格（#170 P3b）と外国人の獲得（#169 F3）の人数と、シーズン中の支配下の最大。"""
    signed = tally.signings
    positions = Counter(signing.position for signing in signed)
    values = [overall_value(signing.ratings) for signing in signed]
    return (
        f"期中の昇格 {tally.count}人（1球団 平均 {tally.count / max(1, teams):.2f}人・最多 {tally.most}人）  "
        f"期中の外国人の獲得 {len(signed)}人（1球団 平均 {len(signed) / max(1, teams):.2f}人・"
        f"投手 {positions[Position.PITCHER]}・内野手 {positions[Position.INFIELDER]}・"
        f"外野手 {positions[Position.OUTFIELDER]}・総合 平均 {_mean(values):.1f}）  "
        f"シーズン中の支配下の最大 {tally.max_registered}人"
    )


def _playing_time(batting: dict[int, BattingLine], pitching: dict[int, PitchingLine], player_id: int) -> PlayingTime:
    hit = batting.get(player_id)
    pitched = pitching.get(player_id)
    return PlayingTime(
        plate_appearances=0 if hit is None else hit.plate_appearances,
        outs=0 if pitched is None else pitched.innings.outs,
    )


def offseason_clubs(
    members: Sequence[Member],
    teams: dict[int, TeamInfo],
    batting: dict[int, BattingLine],
    pitching: dict[int, PitchingLine],
    *,
    caps: dict[int, PayrollCap],
    attachments: dict[int, Attachment] | None = None,
) -> list[OffseasonClub]:
    """締める処理の材料。`caps` は翌年の年俸の上限（#40 K1b。締める年の収入から）、`attachments` は選手ごとの愛着
    （#40 K1c。`attachments_of`。無い選手は中立）。"""
    by_team: dict[int, list[OffseasonPlayer]] = {team_id: [] for team_id in teams}
    for member in members:
        by_team[member.team_id].append(
            OffseasonPlayer(
                player_id=member.player_id,
                position=member.position,
                profile=member.profile,
                number=member.number,
                joined_year=member.joined_year,
                ratings=member.ratings,
                contract=member.contract,
                playing_time=_playing_time(batting, pitching, member.player_id),
                promoted_year=member.promoted_year,
                salary=member.salary,
                attachment=(attachments or {}).get(member.player_id, Attachment.NEUTRAL),
            )
        )
    return [
        OffseasonClub(
            team_id=team_id,
            foreign_rules=team.foreign_rules,
            registered_player_limit=team.registered_limit,
            players=tuple(by_team[team_id]),
            payroll_cap=caps[team_id],
        )
        for team_id, team in teams.items()
    ]


def apply_plan(members: Sequence[Member], plan: OffseasonPlan) -> list[Member]:
    """計画を適用した翌年の現役。新人の id は既存の最大 + 1 から振る。"""
    leaving = set(plan.retired) | set(plan.released) | set(plan.expired)
    after = {change.player_id: change.after for change in plan.retained}
    promoted = {promotion.player_id: promotion.number for promotion in plan.promotions}
    renewed = {renewal.player_id: renewal.salary for renewal in plan.renewals}
    kept = [
        replace(
            m,
            ratings=after[m.player_id],
            contract=ContractStatus.REGISTERED,
            number=promoted[m.player_id],
            promoted_year=plan.year + 1,
            salary=renewed.get(m.player_id, m.salary),
        )
        if m.player_id in promoted
        else replace(m, ratings=after[m.player_id], salary=renewed.get(m.player_id, m.salary))
        for m in members
        if m.player_id not in leaving and m.player_id in after
    ]
    league_of = {m.team_id: m.league_id for m in members}
    next_id = max(m.player_id for m in members) + 1
    for offset, newcomer in enumerate(plan.newcomers):
        player_id = next_id + offset
        kept.append(
            Member(
                player_id=player_id,
                team_id=newcomer.team_id,
                league_id=league_of[newcomer.team_id],
                name=newcomer.name,
                position=newcomer.position,
                profile=newcomer.profile,
                number=newcomer.number,
                joined_year=plan.year + 1,
                ratings=PlayerRatings(player_id, plan.year + 1, newcomer.ratings),
                contract=newcomer.contract,
                salary=(rookie_salary(newcomer) if isinstance(newcomer, Draftee) else newcomer.salary),
            )
        )
    return kept


# --- 表示 ------------------------------------------------------------------------------


def _mean(values: Sequence[float]) -> float:
    """平均。空（引退者が 0 人など）でも落ちずに 0。"""
    return fmean(values) if values else 0.0


def format_population(members: Sequence[Member], year: int) -> str:
    """現役の年齢の分布（開幕日=4月1日の満年齢）。"""
    ages = [age for m in members if (age := age_at_season_start(m.profile, year)) is not None]
    foreign = sum(1 for m in members if m.profile.is_foreign_player)
    team_ids = {m.team_id for m in members}
    sizes = [sum(1 for m in members if m.team_id == team_id) for team_id in team_ids]
    registered = [
        sum(1 for m in members if m.team_id == team_id and m.contract is ContractStatus.REGISTERED)
        for team_id in team_ids
    ]
    development = [
        sum(1 for m in members if m.team_id == team_id and m.contract is ContractStatus.DEVELOPMENTAL)
        for team_id in team_ids
    ]
    return (
        f"現役 {len(members)}人（1球団 {min(sizes)}〜{max(sizes)}人・支配下 {min(registered)}〜{max(registered)}人"
        f"＝平均 {_mean(registered):.1f}人・外国人 {foreign}人＝1球団 平均 {foreign / len(team_ids):.1f}人・"
        f"育成 {sum(development)}人＝1球団 {min(development)}〜{max(development)}人・"
        f"平均 {_mean(development):.1f}人）  "
        f"年齢 平均 {fmean(ages):.1f}・標準偏差 {pstdev(ages):.1f}・"
        f"35歳以上 {sum(1 for a in ages if a >= 35) / len(ages):.1%}・"
        f"22歳以下 {sum(1 for a in ages if a <= 22) / len(ages):.1%}"
    )


def format_foreign_share(
    members: Sequence[Member], batting: dict[int, BattingLine], pitching: dict[int, PitchingLine]
) -> str:
    """シーズンの、外国人の打席と投球回（アウト）の割合。"""
    foreign = {m.player_id for m in members if m.profile.is_foreign_player}
    plate = sum(line.plate_appearances for line in batting.values())
    outs = sum(line.innings.outs for line in pitching.values())
    foreign_plate = sum(line.plate_appearances for player_id, line in batting.items() if player_id in foreign)
    foreign_outs = sum(line.innings.outs for player_id, line in pitching.items() if player_id in foreign)
    return f"外国人の打席の割合 {foreign_plate / max(1, plate):.1%}・投球回の割合 {foreign_outs / max(1, outs):.1%}"


def format_foreign_offseason(plan: OffseasonPlan, members: Sequence[Member], year: int, *, start_year: int) -> str:
    """直前のオフの外国人（獲得・戦力外・1年目が外れる割合）。1年目は締める年に加入した外国人（世界の開幕年は除く）。"""
    by_id = {m.player_id: m for m in members}
    teams = len({m.team_id for m in members})
    signed = plan.signings
    before = [overall_value(signing.candidate.ratings) for signing in signed]
    after = [overall_value(signing.ratings) for signing in signed]
    backgrounds: dict[str, int] = {}
    for signing in signed:
        label = signing.candidate.background.label
        backgrounds[label] = backgrounds.get(label, 0) + 1
    ages = [signing.candidate.age for signing in signed]
    first_year = [
        m
        for m in members
        if m.profile.is_foreign_player and m.contract is ContractStatus.REGISTERED and m.joined_year == year
    ]
    released = set(plan.released)
    first_year_released = sum(1 for m in first_year if m.player_id in released)
    foreign_released = sum(1 for player_id in plan.released if by_id[player_id].profile.is_foreign_player)
    first_label = (
        f"{first_year_released}/{len(first_year)}人＝{first_year_released / len(first_year):.0%}"
        if first_year and year > start_year
        else "—"
    )
    return (
        f"  新外国人 {len(signed)}人（1球団 平均 {len(signed) / max(1, teams):.2f}人・"
        f"{'・'.join(f'{k} {v}' for k, v in backgrounds.items())}・平均 {_mean(ages):.1f}歳）  "
        f"総合 錨の前 平均 {_mean(before):.1f}・標準偏差 {pstdev(before) if before else 0.0:.1f}／"
        f"錨の後 平均 {_mean(after):.1f}  "
        f"外国人の戦力外 {foreign_released}人・1年目が外れる割合 {first_label}"
    )


def format_foreign_needs(plan: OffseasonPlan, teams: Sequence[DraftTeam]) -> str:
    """直前のオフの新外国人の位置と、戦力の穴との対応（#169 F1b）。`teams` は引退・戦力外の後の球団
    （`plan_departures` の `draft_teams`。獲得の前の戦力）。

    投手陣の穴（先発と救援の平均）が打線の穴（内野と外野の平均）より大きい球団と、そうでない球団に分け、
    それぞれの新外国人に占める投手の割合を出す（穴の大きい側を取っていれば、前者の方が高い）。
    """
    reference = world_strength([team.squad for team in teams])
    pitching_short: set[int] = set()
    for team in teams:
        holes = squad_holes(team.squad, reference)
        batting = (position_hole(holes, Position.INFIELDER) + position_hole(holes, Position.OUTFIELDER)) / 2
        if position_hole(holes, Position.PITCHER) > batting:
            pitching_short.add(team.team_id)
    positions = Counter(signing.position for signing in plan.signings)
    sides = []
    for label, inside in (("投手陣の穴が大きい球団", True), ("打線の穴が大きい球団", False)):
        signed = [signing for signing in plan.signings if (signing.team_id in pitching_short) is inside]
        clubs = sum(1 for team in teams if (team.team_id in pitching_short) is inside)
        pitchers = sum(1 for signing in signed if signing.position is Position.PITCHER)
        share = f"{pitchers / len(signed):.0%}" if signed else "—"
        sides.append(f"{label} {clubs}球団→新外国人 {len(signed)}人・うち投手 {pitchers}人＝{share}")
    return (
        f"  新外国人の位置 投手 {positions[Position.PITCHER]}・内野手 {positions[Position.INFIELDER]}・"
        f"外野手 {positions[Position.OUTFIELDER]}  穴との対応: {'／'.join(sides)}"
    )


def format_offseason(plan: OffseasonPlan, members: Sequence[Member], year: int) -> str:
    """直前のオフ（Y 年を締めた）の要約。"""
    by_id = {m.player_id: m for m in members}
    ages = [
        age for player_id in plan.retired if (age := age_at_season_start(by_id[player_id].profile, year)) is not None
    ]
    foreign_retired = sum(1 for player_id in plan.retired if by_id[player_id].profile.is_foreign_player)
    released_ages = [
        age for player_id in plan.released if (age := age_at_season_start(by_id[player_id].profile, year)) is not None
    ]
    foreign_released = sum(1 for player_id in plan.released if by_id[player_id].profile.is_foreign_player)
    deltas = [change.delta for change in plan.retained]
    routes: dict[str, int] = {}
    for draftee in plan.draftees:
        if not draftee.is_development:
            routes[draftee.route.label] = routes.get(draftee.route.label, 0) + 1
    development = [draftee for draftee in plan.draftees if draftee.is_development]
    development_routes: dict[str, int] = {}
    for draftee in development:
        development_routes[draftee.route.label] = development_routes.get(draftee.route.label, 0) + 1
    registered_values = [overall_value(d.ratings) for d in plan.draftees if not d.is_development]
    development_values = [overall_value(d.ratings) for d in development]
    # 育成の新人の伸びしろの倍率と入団の年の年齢（#362）
    development_multipliers = [potential_multiplier(d.ratings.potential) for d in development]
    development_ages = [age for d in development if (age := age_at_season_start(d.profile, year + 1)) is not None]
    return "\n".join(
        [
            f"  引退 {len(plan.retired)}人（うち外国人 {foreign_retired}人・平均 {_mean(ages):.1f}歳）  "
            f"戦力外 {len(plan.released)}人（うち外国人 {foreign_released}人・平均 {_mean(released_ages):.1f}歳）  "
            f"新人 {len(plan.draftees) - len(development)}人（{'・'.join(f'{k} {v}' for k, v in routes.items())}）  "
            f"入れ替わり {(len(plan.retired) + len(plan.released)) / max(1, len(members)):.1%}",
            f"  育成ドラフト {len(development)}人（{'・'.join(f'{k} {v}' for k, v in development_routes.items())}）  "
            f"総合（錨の後）の平均: 本指名の日本人 {_mean(registered_values):.1f}・"
            f"育成 {_mean(development_values):.1f}  育成の伸びしろの倍率の平均 {_mean(development_multipliers):.3f}・"
            f"年齢の平均 {_mean(development_ages):.1f}歳",
            f"  能力の変化（総合値）平均 {_mean(deltas):+.2f}・標準偏差 {pstdev(deltas) if deltas else 0.0:.2f}・"
            f"最大 {max(deltas, default=0.0):+.1f}・最小 {min(deltas, default=0.0):+.1f}",
            f"  ドラフト: 1位の競合 "
            f"{sum(1 for lot in plan.lotteries if lot.round_number == 1 and not lot.is_development)}件"
            f"（最多 {max((len(lot.bidders) for lot in plan.lotteries), default=0)}球団）",
            f"  錨の補正（前の分布の目標からのずれ）平均 最大 {plan.anchor.mean_shift:.2f} 点"
            f"（{plan.anchor.mean_item} {plan.anchor.mean_signed:+.2f}）・標準偏差 最大 {plan.anchor.sd_shift:.2f} 点",
        ]
    )


def format_development(plan: OffseasonPlan, clubs: Sequence[OffseasonClub], year: int, *, start_year: int) -> str:
    """直前のオフの育成（#170）: 昇格の人数・経路・年齢・育成の何年目と、育成契約の満了（自由契約と再契約）。"""
    players = {player.player_id: player for club in clubs for player in club.players}
    promoted = [players[promotion.player_id] for promotion in plan.promotions]
    per_club = Counter(promotion.team_id for promotion in plan.promotions)
    routes = Counter(
        "外国人" if player.profile.is_foreign_player else DraftRoute.of_profile(player.profile).label
        for player in promoted
    )
    ages = [player_age(player.profile, year, start_year=start_year) for player in promoted]
    terms = [year - development_start_year(player) + 1 for player in promoted]
    retired = set(plan.retired)
    promoted_ids = {promotion.player_id for promotion in plan.promotions}
    expiring = [
        player
        for player in players.values()
        if player.is_development
        and player.player_id not in retired
        and player.player_id not in promoted_ids
        and is_contract_expiring(development_start_year(player), year)
    ]
    released = len(plan.expired)
    share = f"{released / len(expiring):.0%}" if expiring else "—"
    return (
        f"  昇格 {len(promoted)}人（1球団 平均 {len(promoted) / max(1, len(clubs)):.2f}人・最多 "
        f"{max(per_club.values(), default=0)}人・{'・'.join(f'{k} {v}' for k, v in routes.items())}・"
        f"平均 {_mean(ages):.1f}歳・育成 平均 {_mean(terms):.1f}年目）  "
        f"育成契約の満了 {len(expiring)}人（自由契約 {released}人＝{share}・再契約 {len(expiring) - released}人）"
    )


def draft_standings(
    leagues: dict[int, list[int]],
    pitching: dict[int, PitchingLine],
    members: Sequence[Member],
    *,
    year: int,
    start_year: int,
) -> DraftStandings:
    """ドラフトの指名順に使う最終順位（メモリの上のシーズン）。勝ち数（投手の勝利の合計）の多い順、同数は球団 id の順。

    確認用の近似（引分・同率の規定は見ない）。リーグはその年の優先順（`league_priority`）に並べる。
    """
    team_of = {m.player_id: m.team_id for m in members}
    wins: dict[int, int] = {}
    for player_id, line in pitching.items():
        team_id = team_of.get(player_id)
        if team_id is not None:
            wins[team_id] = wins.get(team_id, 0) + line.wins
    priority = league_priority(leagues, year=year, start_year=start_year)
    return DraftStandings(
        leagues=tuple(
            tuple(sorted(leagues[league_id], key=lambda team_id: (-wins.get(team_id, 0), team_id)))
            for league_id in priority
        )
    )


@dataclass
class PopularityTally:
    """球団の人気（#208 E1）の年ごとの移り変わり（メモリの上。締める処理と同じ `next_popularities`）。

    確認用の近似: 勝率は投手の勝敗の合計から、日本一は勝率の最も高いリーグ優勝球団（ポストシーズンは回さない）、
    スター選手は数えない（メモリの上の選手は世界の実績を持たない）。入場率は、球団の人気と相手の人気（世界の平均）で
    4〜9月の毎日のホーム試合を作ったときの平均（収容人数は標準の値）。
    """

    popularity: dict[int, Popularity]
    # 球団ごとの、続けて最下位の年数と、その間の人気の変化
    last_streak: dict[int, tuple[int, int]] = field(default_factory=dict)
    # 球団ごとの前年の収入（年俸の上限の材料。#40 K1b）。1年目は空（標準の球団の見込みから）
    revenues: dict[int, int] = field(default_factory=dict)


def expected_fill(
    popularity: Popularity,
    *,
    opponents: int,
    seed: int,
    year: int,
    team_id: int,
    ticket_price: TicketPrice | None = None,
) -> float:
    """人気 `popularity` の球団のホーム試合の入場率の見込み（4〜9月の毎日）。

    相手の人気は `opponents`、ホームの球団の値段は `ticket_price`（#208 E2）。
    """
    rng = make_random(game_seed(seed, year, f"popularity-fill-{team_id}"))
    days = [date(year, 4, 1) + timedelta(days=offset) for offset in range(183)]
    values = [
        (
            simulated_attendance(
                PENNANT_DEFAULT_CAPACITY,
                day,
                rng,
                home_popularity=popularity.value,
                away_popularity=opponents,
                ticket_price=ticket_price,
            )
            or 0
        )
        / PENNANT_DEFAULT_CAPACITY
        for day in days
    ]
    return fmean(values)


def popularity_season(
    tally: PopularityTally,
    leagues: dict[int, list[int]],
    pitching: dict[int, PitchingLine],
    members: Sequence[Member],
    *,
    seed: int,
    year: int,
) -> str:
    """その年の人気・入場率の見込みと、締めたときの人気の変化（優勝・最下位）を1行に、チケットの値段（AI の規則）と
    収支の分布（#208 E2）をもう1行にまとめ、`tally` を翌年に進める。

    収支の近似: 観客動員は入場率の見込み × 標準の収容人数 × ホーム試合（年間の試合数の半分）、ポストシーズンは
    リーグ優勝がホーム 5試合・2位が 2試合（満員の9割）、人数はいまの名簿（契約区分は今の区分）。
    """
    team_of = {m.player_id: m.team_id for m in members}
    wins: Counter[int] = Counter()
    losses: Counter[int] = Counter()
    for player_id, line in pitching.items():
        if (team_id := team_of.get(player_id)) is not None:
            wins[team_id] += line.wins
            losses[team_id] += line.losses
    record = {
        team_id: wins[team_id] / (wins[team_id] + losses[team_id]) if wins[team_id] + losses[team_id] else 0.5
        for team_ids in leagues.values()
        for team_id in team_ids
    }
    ordered = {
        league_id: sorted(team_ids, key=lambda team_id: (-record[team_id], team_id))
        for league_id, team_ids in leagues.items()
    }
    champions = {order[0] for order in ordered.values()}
    lasts = {order[-1] for order in ordered.values()}
    japan = max(champions, key=lambda team_id: (record[team_id], -team_id))
    current = tally.popularity
    prices = {team_id: ai_ticket_price(value.value) for team_id, value in current.items()}
    factors = {
        team_id: PopularityFactors(
            winning_percentage=record[team_id],
            league_champion=team_id in champions,
            japan_champion=team_id == japan,
            ticket_price=prices[team_id],
        )
        for team_id in record
    }
    values = [value.value for value in current.values()]
    mean_value = round(fmean(values))
    fills = {
        team_id: expected_fill(
            value, opponents=mean_value, seed=seed, year=year, team_id=team_id, ticket_price=prices[team_id]
        )
        for team_id, value in current.items()
    }
    finance = club_finances(
        current,
        prices,
        fills,
        members,
        seconds={order[1] for order in ordered.values() if len(order) > 1},
        champions=champions,
        previous_revenues=tally.revenues,
    )
    tally.revenues = {team_id: item.revenue for team_id, item in finance.items()}
    top = max(current, key=lambda team_id: (current[team_id], -team_id))
    bottom = min(current, key=lambda team_id: (current[team_id], team_id))
    following = next_popularities(current, factors, world_seed=seed, year=year)
    change = {team_id: following[team_id].value - current[team_id].value for team_id in current}
    streaks = []
    for team_id in current:
        if team_id in lasts:
            years, total = tally.last_streak.get(team_id, (0, 0))
            tally.last_streak[team_id] = (years + 1, total + change[team_id])
            if years + 1 == 3:
                streaks.append(total + change[team_id])
        else:
            tally.last_streak.pop(team_id, None)
    tally.popularity = following
    return (
        f"人気: 平均 {fmean(values):.1f}・標準偏差 {pstdev(values):.1f}・最高 {max(values)}・最低 {min(values)}  "
        f"入場率の見込み: 全体 {fmean(fills.values()):.3f}・"
        f"最も人気の球団 {fills[top]:.3f}・最も低い球団 {fills[bottom]:.3f}  "
        f"締めたときの変化: リーグ優勝 平均 {_mean([change[t] for t in champions]):+.1f}"
        f"（日本一 {change[japan]:+d}）・最下位 平均 {_mean([change[t] for t in lasts]):+.1f}"
        + (f"・3年続けて最下位の3年間 平均 {_mean(streaks):+.1f}" if streaks else "")
        + "\n"
        + format_finance(current, prices, finance)
    )


def club_finances(
    popularity: dict[int, Popularity],
    prices: dict[int, TicketPrice],
    fills: dict[int, float],
    members: Sequence[Member],
    *,
    seconds: set[int],
    champions: set[int] | None = None,
    previous_revenues: dict[int, int],
) -> dict[int, ClubFinance]:
    """球団ごとの収支の見込み（`popularity_season` の近似）。年俸の上限は前年の収入（`previous_revenues`。無ければ
    標準の球団の見込み）から（#40 K1b）。"""
    home_games = ScheduleRules().games_per_team / 2
    payrolls = payrolls_of(members)
    result = {}
    for team_id, value in popularity.items():
        postseason_games = 5 if champions and team_id in champions else 2 if team_id in seconds else 0
        result[team_id] = club_finance(
            FinanceInputs(
                regular_attendance=round(fills[team_id] * PENNANT_DEFAULT_CAPACITY * home_games),
                postseason_attendance=round(0.9 * PENNANT_DEFAULT_CAPACITY * postseason_games),
                ticket_price=prices[team_id],
                popularity=value,
                payroll=payrolls.get(team_id, 0),
                capacity=None,
                payroll_cap=cap_of(previous_revenues.get(team_id), None),
            )
        )
    return result


def payrolls_of(members: Sequence[Member]) -> dict[int, int]:
    """球団ごとの人件費（いまの名簿の年俸の合計。`salary.payroll`）。"""
    by_team: dict[int, list[Salary]] = {}
    for member in members:
        if member.salary is not None:
            by_team.setdefault(member.team_id, []).append(member.salary)
    return {team_id: payroll(salaries) for team_id, salaries in by_team.items()}


def format_salaries(members: Sequence[Member]) -> str:
    """年俸の分布（#40 K1a）を1行にまとめる。支配下の日本人（選手会の年俸調査と同じ範囲）の平均・中央値・最高、
    支配下の外国人の平均・最高、育成の平均、球団ごとの年俸の合計（全員）の幅。単位は万円（合計は億円）。"""
    man = 10_000
    japanese = [
        m.salary.yen
        for m in members
        if m.salary and m.contract is ContractStatus.REGISTERED and not m.profile.is_foreign_player
    ]
    foreign = [
        m.salary.yen
        for m in members
        if m.salary and m.contract is ContractStatus.REGISTERED and m.profile.is_foreign_player
    ]
    development = [m.salary.yen for m in members if m.salary and m.contract is ContractStatus.DEVELOPMENTAL]
    totals = sorted(payrolls_of(members).values())
    japanese_totals = sorted(
        payroll(
            m.salary
            for m in members
            if m.team_id == team_id
            and m.salary
            and m.contract is ContractStatus.REGISTERED
            and not m.profile.is_foreign_player
        )
        for team_id in {m.team_id for m in members}
    )
    return (
        f"年俸（万円）: 支配下の日本人 {len(japanese)}人 平均 {_mean(japanese) / man:,.0f}・"
        f"中央 {median(japanese) / man:,.0f}・最高 {max(japanese) / man:,.0f}  "
        f"外国人 {len(foreign)}人 平均 {_mean(foreign) / man:,.0f}・最高 {max(foreign, default=0) / man:,.0f}  "
        f"育成 平均 {_mean(development) / man:,.0f}  "
        f"球団の合計（億円）: 全員 {totals[0] / OKU:.1f}〜{totals[-1] / OKU:.1f}（平均 {fmean(totals) / OKU:.1f}）・"
        f"支配下の日本人 {japanese_totals[0] / OKU:.1f}〜{japanese_totals[-1] / OKU:.1f}"
    )


def format_offseason_caps(
    plan: OffseasonPlan, clubs: Sequence[OffseasonClub], departures: Departures, year: int, *, world_seed: int
) -> str:
    """オフの年俸の上限（#40 K1b）を1行にまとめる。上限に当たった球団（更改の上げ幅を縮めた・外国人を上限で
    獲得しなかった）の数と割合、上限で獲得しなかった外国人の人数、翌年の合計と上限。"""
    caps = {club.team_id: club.payroll_cap for club in clubs}
    team_of = {player.player_id: club.team_id for club in clubs for player in club.players}
    survivors: dict[int, list[OffseasonPlayer]] = {}
    for player in departures.survivors:
        survivors.setdefault(team_of[player.player_id], []).append(player)
    squeezed = set()
    for team in departures.draft_teams:
        budget = renewal_budget(team, caps[team.team_id])
        offers = decide_renewals(survivors.get(team.team_id, []), year=year, budget=None, world_seed=world_seed)
        full = payroll(r.offer for r in offers)
        if full > budget:
            squeezed.add(team.team_id)
    renewed = {renewal.player_id: renewal.salary for renewal in plan.renewals}
    totals: dict[int, int] = {}
    for player_id, salary in renewed.items():
        team_id = team_of[player_id]
        totals[team_id] = totals.get(team_id, 0) + salary.yen
    for signing in plan.signings:
        totals[signing.team_id] = totals.get(signing.team_id, 0) + signing.salary.yen
    for draftee in plan.draftees:
        totals[draftee.team_id] = totals.get(draftee.team_id, 0) + rookie_salary(draftee).yen
    over = [team_id for team_id, total in totals.items() if total > caps[team_id].yen]
    count = len(caps)
    return (
        f"年俸の上限（オフ）: 更改の上げ幅を縮めた球団 {len(squeezed)}/{count}（{len(squeezed) / count:.0%}）・"
        f"上限で獲得しなかった外国人 {plan.cap_trimmed}人  "
        f"翌年の合計 平均 {fmean(totals.values()) / OKU:.1f}億円・"
        f"上限 平均 {fmean(c.yen for c in caps.values()) / OKU:.1f}・"
        f"翌年の開幕で上限を超える球団 {len(over)}"
    )


def attachments_of(
    members: Sequence[Member], history: dict[int, list[RenewalRecord]], year: int
) -> dict[int, Attachment]:
    """締める年 `year` の選手ごとの愛着（#40 K1c。domain の `derive_attachment`）。更改の記録はメモリの上に持つ
    （`history`。アプリは契約と相場から導き直す）。在籍年数は今の在籍の開始年から数え、生え抜きは数えない（分岐した
    選手の入団の経路をメモリに持たないため。生え抜きの上乗せは最大 0.03 で、区分はほとんど動かない）。"""
    return {
        m.player_id: derive_attachment(
            history.get(m.player_id, ()), homegrown=False, seasons=year - m.joined_year + 1, year=year
        )
        for m in members
    }


def format_holdouts(plan: OffseasonPlan, clubs: Sequence[OffseasonClub]) -> str:
    """契約更改の保留（#40 K1c）を1行にまとめる。保留の人数と支配下の更改に占める割合、1球団あたりの人数、
    妥結で増えた総額（妥結額 − 提示額）、愛着の分布（締める年の支配下）。"""
    team_of = {player.player_id: club.team_id for club in clubs for player in club.players}
    registered = {
        player.player_id for club in clubs for player in club.players if player.contract is ContractStatus.REGISTERED
    }
    held = [renewal for renewal in plan.renewals if renewal.holdout]
    counted = [renewal for renewal in plan.renewals if renewal.player_id in registered]
    per_team = Counter(team_of[renewal.player_id] for renewal in held)
    counts = [per_team.get(club.team_id, 0) for club in clubs]
    grades = Counter(
        player.attachment.grade for club in clubs for player in club.players if player.player_id in registered
    )
    total = sum(grades.values()) or 1
    return (
        f"保留: {len(held)}人（支配下の更改 {len(counted)}人の {len(held) / max(len(counted), 1):.1%}）・"
        f"1球団あたり 平均 {fmean(counts):.1f}人（{min(counts)}〜{max(counts)}）・"
        f"妥結で増えた総額 {sum(r.salary.yen - r.offer.yen for r in held) / OKU:.1f}億円  "
        "愛着（支配下）: "
        + "・".join(f"{grade.label} {grades.get(grade, 0) / total:.1%}" for grade in AttachmentGrade)
    )


def format_renewals(plan: OffseasonPlan) -> str:
    """契約更改（#40 K1a）の人数と増減を1行にまとめる。"""
    changes = [renewal.change for renewal in plan.renewals]
    raised = [c for c in changes if c > 0]
    cut = [c for c in changes if c < 0]
    return (
        f"契約更改: {len(changes)}人（増 {len(raised)}・減 {len(cut)}・"
        f"据え置き {len(changes) - len(raised) - len(cut)}）  総額の増減 {sum(changes) / OKU:+.1f}億円・"
        f"増の平均 {_mean(raised) / 10_000:,.0f}万円・減の平均 {_mean(cut) / 10_000:,.0f}万円"
    )


def format_finance(
    popularity: dict[int, Popularity],
    prices: dict[int, TicketPrice],
    finance: dict[int, ClubFinance],
) -> str:
    """値段の分布と、収支（補填前）の分布を1行にまとめる。"""
    counts = Counter(prices.values())
    balances = sorted(item.operating_balance for item in finance.values())
    middle = [finance[t].operating_balance for t, v in popularity.items() if 45 <= v.value <= 55]
    deficit = [item for item in finance.values() if item.operating_balance < 0]
    oku = OKU
    return (
        "値段（AI）: " + "・".join(f"{price.label} {counts[price]}" for price in TicketPrice) + "  "
        f"収支（補填前・億円）: 平均 {fmean(balances) / oku:+.1f}・中央 {balances[len(balances) // 2] / oku:+.1f}・"
        f"最高 {balances[-1] / oku:+.1f}・最低 {balances[0] / oku:+.1f}・人気45〜55 平均 {_mean(middle) / oku:+.1f}"
        f"（{len(middle)}球団）・赤字 {len(deficit)}球団・"
        f"補填 平均 {_mean([i.subsidy.total for i in deficit]) / oku:.1f}・"
        f"収入 平均 {fmean(i.revenue for i in finance.values()) / oku:.1f}・"
        f"人件費 平均 {fmean(i.payroll for i in finance.values()) / oku:.1f}\n" + format_payroll_cap(finance)
    )


def format_payroll_cap(finance: dict[int, ClubFinance]) -> str:
    """年俸の上限（#40 K1b）を1行にまとめる。上限・合計・残りの平均（億円）と、上限を超えた球団の数と超過の平均。"""
    items = list(finance.values())
    over = [item.overrun for item in items if item.overrun > 0]
    caps = [item.payroll_cap.yen for item in items]
    estimated = sum(1 for item in items if item.payroll_cap.estimated)
    return (
        f"年俸の上限（億円）: 平均 {fmean(caps) / OKU:.1f}（{min(caps) / OKU:.1f}〜{max(caps) / OKU:.1f}"
        + (f"・見込み {estimated}球団" if estimated else "")
        + f"）・合計 平均 {fmean(i.payroll for i in items) / OKU:.1f}・"
        f"残り 平均 {fmean(i.payroll_cap.room(i.payroll) for i in items) / OKU:+.1f}  "
        f"上限を超えた球団 {len(over)}/{len(items)}（{len(over) / len(items):.0%}）・超過 平均 {_mean(over) / OKU:.1f}"
    )


def format_managers(managers: dict[int, StaffMember], year: int, changes: ManagerChanges | None) -> str:
    """監督の年齢と傾向の分布（#210 M1）と、前のオフの交代の理由・後任の出どころ（#210 M2。1年目は None）。"""
    ages = [member.age_in(year) for member in managers.values()]
    styles = [tactics_of(member.style) for member in managers.values()]
    axes = "  ".join(
        f"{axis.title} "
        + "/".join(str(sum(1 for item in styles if item.level(axis) == level)) for level in TacticLevel)
        for axis in TacticAxis
    )
    changed = ""
    if changes is not None:
        reasons = Counter(tenure.left_via for tenure in changes.departures)
        origins = Counter(_origin_of(appointment.member) for appointment in changes.appointments)
        changed = (
            f"・前のオフに就任 {changes.count}人（退任 {reasons[StaffDeparture.RETIRED]}・"
            f"解任 {reasons[StaffDeparture.DISMISSED]}／元選手 {origins[CandidateOrigin.PLAYER]}・"
            f"前監督 {origins[CandidateOrigin.MANAGER]}・新任 {origins[CandidateOrigin.FICTIONAL]}）"
        )
    head = f"監督: {len(managers)}人・平均 {fmean(ages):.1f}歳（{min(ages)}〜{max(ages)}）{changed}"
    return f"{head}  傾向（−2/−1/0/+1/+2）: {axes}"


def _origin_of(member: StaffMember) -> CandidateOrigin:
    if member.id is not None:
        return CandidateOrigin.MANAGER
    return CandidateOrigin.PLAYER if member.player_id is not None else CandidateOrigin.FICTIONAL


@dataclass
class ManagerTally:
    """メモリの上の首脳陣（#210 M1・M2）。就任の履歴・引退した選手の経歴・最終順位を持ち、オフごとに交代を回す。

    確認用の近似: 引退した選手の経歴の代打の試合数は数えない（試合の明細が無い）。先発のアウトは先発の多い投手の
    全投球回で、救援の登板は先発の少ない投手の投球回 ÷ 3。最終順位はドラフトの指名順と同じ勝ち数の近似。
    タイトルは数えない。
    """

    history: list[StaffAssignment] = field(default_factory=list)
    careers: list[RetiredCareer] = field(default_factory=list)
    finishes: dict[int, dict[int, ClubFinish]] = field(default_factory=dict)
    batting: dict[int, BattingLine] = field(default_factory=dict)
    pitching: dict[int, PitchingLine] = field(default_factory=dict)
    last_changes: ManagerChanges | None = None
    next_member_id: int = 1

    def appoint(self, appointments: Sequence[Appointment]) -> None:
        for appointment in appointments:
            member = appointment.member
            if member.id is None:
                member = replace(member, id=self.next_member_id)
                self.next_member_id += 1
            assert member.id is not None
            self.history.append(StaffAssignment(member, appointment.tenure(member.id)))

    def managers(self, year: int) -> dict[int, StaffMember]:
        return {
            item.tenure.team_id: item.member
            for item in self.history
            if item.tenure.role is StaffRole.MANAGER and item.tenure.covers(year)
        }

    def add_season(self, batting: dict[int, BattingLine], pitching: dict[int, PitchingLine]) -> None:
        for player_id, line in batting.items():
            self.batting[player_id] = self.batting.get(player_id, BattingLine()) + line
        for player_id, pitched in pitching.items():
            self.pitching[player_id] = self.pitching.get(player_id, PitchingLine()) + pitched

    def retire(self, plan: OffseasonPlan, members: Sequence[Member]) -> None:
        retired = set(plan.retired)
        for m in members:
            if m.player_id not in retired:
                continue
            bat = self.batting.get(m.player_id, BattingLine())
            pitch = self.pitching.get(m.player_id, PitchingLine())
            outs = pitch.innings.outs
            self.careers.append(
                RetiredCareer(
                    player_id=m.player_id,
                    name=m.name,
                    name_kana=m.profile.name_kana or "センシュ",
                    birth_date=m.profile.birth_date,
                    is_foreign=m.profile.is_foreign_player,
                    team_id=m.team_id,
                    retired_year=plan.year,
                    plate_appearances=bat.plate_appearances,
                    hits=bat.hits,
                    home_runs=bat.home_runs,
                    stolen_bases=bat.stolen_bases,
                    sacrifice_bunts=bat.sacrifice_bunts,
                    starts=pitch.starts,
                    start_outs=outs if pitch.starts >= 10 else 0,
                    relief_appearances=outs // 3 if pitch.starts < 10 else 0,
                    wins=pitch.wins,
                    saves=pitch.saves,
                    holds=pitch.holds,
                )
            )

    def close(
        self,
        team_ids: Sequence[int],
        standings: DraftStandings,
        *,
        year: int,
        seed: int,
        names: set[str],
    ) -> ManagerChanges:
        self.finishes[year] = club_finishes(year, standings.leagues)
        changes = plan_manager_changes(
            self.history,
            team_ids,
            year=year,
            world_seed=seed,
            managed_team_id=None,
            finishes=self.finishes,
            careers=self.careers,
            used_names=set(names) | {item.member.name for item in self.history},
        )
        closed = {(t.member_id, t.team_id, t.first_year): t for t in changes.departures}
        self.history = [
            StaffAssignment(item.member, closed.get(key, item.tenure))
            for item in self.history
            for key in [(item.tenure.member_id, item.tenure.team_id, item.tenure.first_year)]
        ]
        self.appoint(changes.appointments)
        self.last_changes = changes
        return changes


def run_seasons(
    scope: WorldScope,
    league_ids: Sequence[int],
    *,
    seasons: int,
    seed: int,
    year: int,
    say: Callable[[str], None],
    draft_order: DraftOrderRule = DraftOrderRule.NPB,
) -> None:
    """`scope`（実データの範囲）のリーグから推定し、オフを挟んで N シーズン続ける。DB には書かない。"""
    service = build_pennant_world_service(scope)
    source = service.load_source(league_ids)
    players = source.active_players
    say(f"実データ {len(source.leagues)} リーグ・{len(players)} 人から初期能力を推定し、{seasons}シーズン続けます。")
    ratings = estimate_from_source(service, source, seed=seed, year=year)
    members, teams, names = initial_members(source, ratings, year=year)
    real = summarize((p.batting for p in players), (p.pitching for p in players))
    real_batting = {_id(p.id): p.batting for p in players}
    real_pitching = {_id(p.id): p.pitching for p in players}
    real_titles = []
    for league_teams in source.rosters:
        ids = {_id(p.id) for team in league_teams for p in team.active_players}
        real_titles.append(league_titles(real_batting, real_pitching, ids, ScheduleRules().games_per_team))

    popularity = PopularityTally(popularity={team_id: initial_popularity() for team_id in teams})
    # 監督（#210 M1・M2）。世界の作成と同じく全球団に架空の監督を置き、オフごとに高齢の退任・AI の解任と、
    # 引退した選手・前監督を優先した候補からの後任を回す（全球団 AI）
    staff = ManagerTally()
    staff.appoint(
        plan_opening_managers(
            {team_id: team_id for team_id in teams}, year=year, world_seed=seed, used_names=set(names)
        )
    )
    # 選手ごとの契約更改の記録（愛着の材料。#40 K1c。アプリは契約と相場から導き直す）
    renewal_history: dict[int, list[RenewalRecord]] = {}
    for season in range(seasons):
        current = year + season
        managers = staff.managers(current)
        say("")
        say(f"==== {current}年（{season + 1}シーズン目） ====")
        say(format_population(members, current))
        say(format_managers(managers, current, staff.last_changes))
        say(format_distribution(m.ratings for m in members))
        say("")
        rosters, leagues = rosters_of(members, teams)
        started = time.perf_counter()
        usage = UsageTally()
        opening = Counter(m.team_id for m in members if m.contract is ContractStatus.REGISTERED)
        tally = MidseasonTally(
            registrations={},
            max_registered=max(opening.values()),
            caps={team_id: cap_of(popularity.revenues.get(team_id), None) for team_id in teams},
        )
        batting, pitching, games, team_games = play_season(
            rosters,
            leagues,
            seed=seed,
            year=current,
            usage=usage,
            review=partial(midseason_review, members, teams, tally, names, seed=seed),
            tactics={team_id: tactics_of(member.style) for team_id, member in managers.items()},
        )
        say(f"{games}試合  {(time.perf_counter() - started) / games * 1000:.1f} ms/試合")
        say(format_usage(usage.rows()))
        say(format_comparison(real, summarize(batting.values(), pitching.values()), "リーグ全体の水準:", LEVEL_LABELS))
        say(format_foreign_share(members, batting, pitching))
        say(format_midseason(tally, len(teams)))
        say(popularity_season(popularity, leagues, pitching, members, seed=seed, year=current))
        say(format_salaries(members))
        say("")
        simulated_titles = []
        for team_ids in leagues.values():
            ids = {m.player_id for m in members if m.team_id in team_ids}
            simulated_titles.append(league_titles(batting, pitching, ids, team_games))
        labels = {label: label for label in real_titles[0]}
        say(
            format_comparison(
                average_titles(real_titles), average_titles(simulated_titles), "タイトル争い（リーグの平均）:", labels
            )
        )
        if season + 1 == seasons:
            break
        started = time.perf_counter()
        clubs = offseason_clubs(
            members,
            teams,
            batting,
            pitching,
            caps={team_id: cap_of(popularity.revenues.get(team_id), None) for team_id in teams},
            attachments=attachments_of(members, renewal_history, current),
        )
        standings = draft_standings(leagues, pitching, members, year=current, start_year=year)
        plan = plan_offseason(
            clubs,
            year=current,
            world_seed=seed,
            start_year=year,
            used_names=names,
            draft=DraftContext(draft_order, standings),
        )
        elapsed = time.perf_counter() - started
        names.update(newcomer.name for newcomer in plan.newcomers)
        say("")
        say(f"---- {current}年のオフ（計算 {elapsed * 1000:.0f} ms）----")
        say(format_offseason(plan, members, current))
        say(format_renewals(plan))
        say(format_holdouts(plan, clubs))
        for renewal in plan.renewals:
            renewal_history.setdefault(renewal.player_id, []).append(renewal.record(current))
        say(format_development(plan, clubs, current, start_year=year))
        say(format_foreign_offseason(plan, members, current, start_year=year))
        departures = plan_departures(clubs, year=current, world_seed=seed, start_year=year)
        say(format_foreign_needs(plan, departures.draft_teams))
        say(format_offseason_caps(plan, clubs, departures, current, world_seed=seed))
        members_before = members
        members = apply_plan(members, plan)
        staff.add_season(batting, pitching)
        staff.retire(plan, members_before)
        staff.close(list(teams), standings, year=current, seed=seed, names=names)
