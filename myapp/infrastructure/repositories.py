"""リポジトリの Django ORM 実装。

ORM モデルとドメインオブジェクトの相互変換（マッピング）もここで行う。
ドメイン層はこのモジュールを知らない。

選手の通算成績はテーブルに持たず、試合の明細を合計して求める。
合計は SQL の集計で行い、そこから作った BattingLine / PitchingLine に
打率や防御率の計算をさせる。式をドメインの一箇所に保つため。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Protocol

from django.apps import apps
from django.db import IntegrityError, models, transaction
from django.db.models import (
    Count,
    Exists,
    F,
    Func,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Sum,
)

from ..domain.entities import (
    Captaincy,
    FieldingError,
    FreeAgentDeclaration,
    Game,
    GameBatting,
    GameFielding,
    GamePitching,
    League,
    PlateAppearance,
    Player,
    RunnerAdvance,
    RunnerSubstitution,
    Stadium,
    Stint,
    Team,
)
from ..domain.exceptions import (
    AlreadyClosed,
    DomainError,
    DraftConflict,
    DraftStarted,
    DuplicateName,
    GameNotFound,
    InvalidAward,
    InvalidChampionship,
    InvalidDraftAction,
    InvalidGame,
    InvalidInvitation,
    InvalidPopularity,
    InvalidPosition,
    InvalidRatings,
    InvalidSchedule,
    InvalidStaffTenure,
    InvalidTicketPrice,
    InvalidWorkspace,
    InvalidWorld,
    LeagueNotFound,
    NotDeletable,
    PlayerNotFound,
    StadiumNotFound,
    TeamNotFound,
    TicketPriceLocked,
    WorkspaceNotFound,
    WorldNotFound,
)
from ..domain.pennant.awards import Award
from ..domain.pennant.championship import Championship
from ..domain.pennant.club_plan import ClubPlan, LineupChoice
from ..domain.pennant.contract import Salary, SalaryContract, ensure_no_overlap
from ..domain.pennant.development import DevelopmentDecision, DevelopmentPlan
from ..domain.pennant.draft_lottery import DraftLotteryRecord
from ..domain.pennant.draft_meeting import DraftAction, DraftActionKind, DraftSlot
from ..domain.pennant.draft_order import DraftOrderRule
from ..domain.pennant.draft_record import DraftRecord
from ..domain.pennant.foreign_market import ForeignSigningPlan, offseason_key
from ..domain.pennant.popularity import ClubPopularity, Popularity
from ..domain.pennant.postseason import PostseasonFormat
from ..domain.pennant.ratings import PlayerRatings
from ..domain.pennant.reinforcement import (
    MidseasonRegistration,
    RegistrationKind,
    ensure_registration_matches_stint,
)
from ..domain.pennant.release import ReleasePlan
from ..domain.pennant.schedule import Fixture
from ..domain.pennant.season import is_season_closed
from ..domain.pennant.staff import (
    Appointment,
    ManagerStyle,
    StaffAssignment,
    StaffDeparture,
    StaffMember,
    StaffRole,
    StaffTenure,
    ensure_valid_tenures,
)
from ..domain.pennant.ticket_price import ClubTicketPrice, TicketPrice, ticket_price_change_blocker
from ..domain.pennant.world import World, WorldScope, WorldUsage
from ..domain.services import ensure_lines_match_plate_appearances
from ..domain.setup import (
    ensure_league_change_allowed,
    league_deletion_blocker,
    stadium_deletion_blocker,
    team_deletion_blocker,
)
from ..domain.simulation.ratings import BatterRatings, GrowthType, PitcherRatings, Potential
from ..domain.simulation.tactics import TacticLevel
from ..domain.value_objects import (
    AcquisitionRoute,
    AdvanceReason,
    Base,
    BattingLine,
    ContractStatus,
    DepartureRoute,
    DraftPick,
    ErrorKind,
    FieldingLine,
    FieldingPosition,
    ForeignBackground,
    ForeignPlayerRules,
    FreeAgencyKind,
    GameStage,
    GameTimes,
    Handedness,
    InningsPitched,
    JerseyNumber,
    LineScore,
    PitchingLine,
    PlateAppearanceResult,
    Position,
    Profile,
    Season,
    StadiumProfile,
)
from ..domain.workspace import (
    INVITATION_UNAVAILABLE,
    Invitation,
    InvitedRole,
    Visibility,
    Workspace,
    members_from_rows,
    workspace_deletion_blocker,
)
from . import orm_models
from .scoping import (
    StageFilter,
    awards_in,
    championships_in,
    club_plans_in,
    declarations_in,
    development_plans_in,
    drafts_in,
    fixtures_in,
    foreign_signing_plans_in,
    game_rows_in_world,
    games_in,
    home_stadium_in,
    leagues_in,
    midseason_registrations_in,
    players_in,
    popularities_in,
    ratings_in,
    release_plans_in,
    salary_contracts_in,
    stadiums_in,
    staff_tenures_in,
    stage_condition,
    stints_in,
    teams_in,
    teams_of_worlds_in,
    ticket_prices_in,
    world_condition,
    world_direct_condition,
    worlds_in,
)

_BATTING_FIELDS = (
    "at_bats",
    "singles",
    "doubles",
    "triples",
    "home_runs",
    "runs_batted_in",
    "walks",
    "hit_by_pitch",
    "sacrifice_flies",
    "runs",
    "strikeouts",
    "sacrifice_bunts",
    "intentional_walks",
    "stolen_bases",
    "caught_stealing",
    "double_plays",
)

_FIELDING_FIELDS = (
    "putouts",
    "assists",
    "errors",
    "double_plays_turned",
)

_PITCHING_COUNTS = (
    "wins",
    "losses",
    "saves",
    "runs_allowed",
    "earned_runs",
    "strikeouts",
    "hits_allowed",
    "walks_allowed",
    "home_runs_allowed",
    "hit_by_pitch_allowed",
    "holds",
)

# 先発登板数と救援勝利は行に持たず、登板順から導く。同じ事実を2つ持たないため
# （登板順1なら先発、2以上での勝利は救援勝利）。
_DERIVED_PITCHING_COUNTS = ("starts", "relief_wins")


@dataclass(frozen=True)
class _RosterData:
    """ロスターを組み立てるのに要る、選手単位の材料をまとめたもの。

    在籍・履歴・通算成績をチームごとに引くと、**チーム数ぶんのクエリ**になる
    （48チームで約290クエリ・応答4.5秒だった）。選手idをまとめて渡して
    一度に読み、各チームはそこから自分の選手を取り出す。
    """

    players: dict[int, orm_models.Player]
    batting: dict[int, BattingLine]
    pitching: dict[int, PitchingLine]
    careers: dict[int, list[Stint]]
    captaincies: dict[int, list[Captaincy]]
    declarations: dict[int, list[FreeAgentDeclaration]]

    @classmethod
    def for_players(cls, rows: Iterable[orm_models.Player], scope: WorldScope) -> _RosterData:
        players = {row.id: row for row in rows}
        player_ids = list(players)
        return cls(
            players=players,
            # 通算は公式戦だけ（ポストシーズンは数えない。NPB と同じ）。選手の行は世界ごとに別なので、
            # 選手の id で絞れば範囲の外の明細は混ざらない
            batting=batting_totals(player_ids, stages=StageFilter.REGULAR_ONLY),
            pitching=pitching_totals(player_ids, stages=StageFilter.REGULAR_ONLY),
            careers=_careers_of(player_ids),
            captaincies=_captaincies_of(player_ids),
            declarations=_declarations_of(player_ids, scope),
        )


class DjangoTeamRepository:
    """TeamRepository の Django ORM 実装。

    **範囲（`WorldScope`）を必須で受け取り**、読み出しはすべて SQL でその世界のチームに
    絞る。範囲の外の id は「見つからない」になる。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def _team_rows(self) -> QuerySet[orm_models.Team]:
        """範囲のチームの行。本拠地は範囲の球場だけを読む（`scoped_home_stadium_id`）。

        範囲の外の球場を指す行（ORM の直書きでしか生まれない）は、参照クエリ（`home_stadium_in`）と同じく
        本拠地なしとして読む。読み取りと集約で本拠地が食い違うと、画面では本拠地なしなのに、分岐が
        その球場を写そうとして `StadiumNotFound` で世界を作れない。この集約を保存すると、外の球場の id は消える。
        """
        return teams_in(self._scope).annotate(
            stadium=home_stadium_in(self._scope), scoped_home_stadium_id=F("stadium__id")
        )

    def find_by_id(self, team_id: int) -> Team:
        try:
            row = self._team_rows().select_related("league").prefetch_related(self._stints_prefetch()).get(id=team_id)
        except orm_models.Team.DoesNotExist:
            raise TeamNotFound(f"チームが見つかりません（id={team_id}）。") from None

        return self._to_domain(row, roster=_RosterData.for_players((s.player for s in row.stints.all()), self._scope))

    def roster_signature(self) -> tuple[int, int, int, int]:
        """範囲の在籍の目印（在籍の行数・現在在籍の人数・最大の id・昇格した在籍の数）。クエリ1本。

        選手の加入・退団・新しい選手の登録・育成からの昇格があれば変わる。外で読んだ名簿が、書く前に変わっていないかの
        確認に使う。
        """
        values = stints_in(self._scope).aggregate(
            total=Count("id"),
            active=Count("id", filter=Q(to_year__isnull=True)),
            newest=Max("id"),
            promoted=Count("id", filter=Q(promoted_year__isnull=False)),
        )
        return (values["total"], values["active"], values["newest"] or 0, values["promoted"])

    def find_all(self) -> list[Team]:
        rows = self._team_rows().select_related("league").order_by("display_order", "name")
        return [self._to_domain(row) for row in rows]

    def find_all_with_roster(self) -> list[Team]:
        return self._with_rosters(self._roster_rows())

    def find_by_ids_with_roster(self, team_ids: Collection[int]) -> list[Team]:
        """渡した球団だけを、ロスター込みで読む（絞り込みは SQL 側。id の順）。"""
        wanted = set(team_ids)
        teams = self._with_rosters(self._roster_rows().filter(id__in=wanted).order_by("id"))
        if missing := sorted(wanted - {team.id for team in teams if team.id is not None}):
            raise TeamNotFound(f"チームが見つかりません（id={missing[0]}）。")
        return teams

    def find_by_league_with_roster(self, league_id: int) -> list[Team]:
        """そのリーグのチームだけを、ロスター込みで読む。**絞り込みは SQL 側で行う**。

        全チームを読んでから Python で絞ると、使わないリーグの選手の通算成績まで
        組み立てることになる（6チームのリーグ平均のために48チーム読んでいた）。
        """
        return self._with_rosters(self._roster_rows().filter(league_id=league_id))

    def _roster_rows(self) -> QuerySet[orm_models.Team]:
        return (
            self._team_rows()
            .select_related("league")
            .prefetch_related(self._stints_prefetch())
            .order_by("display_order", "name")
        )

    def _with_rosters(self, rows: QuerySet[orm_models.Team]) -> list[Team]:
        """渡したチーム全部のロスターを、選手をまとめて1度に読んで組み立てる。"""
        team_rows = list(rows)
        # チームごとに引くとチーム数ぶんのクエリになる（_RosterData の説明を参照）
        roster = _RosterData.for_players((s.player for row in team_rows for s in row.stints.all()), self._scope)
        return [self._to_domain(row, roster=roster) for row in team_rows]

    @staticmethod
    def _stints_prefetch() -> Prefetch:
        """在籍と選手を1クエリのJOINで取得する。

        単純に prefetch_related('stints__player') とすると、選手側の取得が
        「id = 1 OR id = 2 OR ...」という選手数ぶんのOR連結クエリになり、
        全チーム分をまとめて読む find_all_with_roster() では選手数が
        1000人を超えたあたりでSQLiteの式木の深さ上限に達してエラーになる。
        select_related で同じクエリのJOINにまとめることで回避する。
        """
        return Prefetch("stints", queryset=orm_models.PlayerStint.objects.select_related("player"))

    @transaction.atomic
    def save(self, team: Team) -> Team:
        """チームとロスターを永続化する。

        成績は試合側に持つため、ここでは書かない。
        範囲の外のリーグ・チームには書けない（別の世界の球団を書き換えない）。
        本拠地は範囲の球場（`stadiums_in`。範囲のワークスペースの球場）だけ。外なら `StadiumNotFound` で何も書かない。
        検査するのは新しいチームと、本拠地を変えたときだけ（チームの存在を確かめるクエリで今の本拠地も読むので、
        本拠地を変えない保存ではクエリが増えない。範囲の外の球場を指したままの行は、このワークスペースへの書き込みの
        結果ではないので、変えない限り咎めない）。

        **選手・在籍・FA 宣言・主将は、保存する時点の DB の行と比べて変わった行だけを書く**（`_write_changed`。#176）。
        全員を書き直すと、シーズンを締める処理が引退した選手まで含めて約1.3万行（8リーグの9シーズン目）を書き、その間ずっと書き込みロックを持っていた。
        保存した後の DB の状態は全員を書き直す形と同じで、持っていない行は消さない（upsert だけ）。
        比べる相手は読み込んだ時点の写しではなく今の行なので、同じ選手を2つの集約で続けて保存する移籍も書き漏らさない。

        **名前と所属リーグ（W3。#79）**: 新しいチームと改名のときだけ、範囲の中に同じ名前のチームが無いかを確かめる
        （`DuplicateName`。チームの帰属はリーグ経由なので DB の一意制約では書けない）。所属リーグを変えるときは、
        そのチームの試合を数えて domain の規則（`ensure_league_change_allowed`）を通す
        （試合があれば `LeagueChangeLocked`）。
        どちらも今の行を読むクエリで今の名前・リーグも読むので、名前もリーグも変えない保存ではクエリが増えない。
        どの検査も書く前に済ませ、通らなければ何も書かない。
        """
        if team.league_id is None or not leagues_in(self._scope).filter(id=team.league_id).exists():
            raise LeagueNotFound(f"リーグが見つかりません（id={team.league_id}）。")
        stadium_changed = renamed = True
        if team.id is not None:
            saved = teams_in(self._scope).filter(id=team.id).values("home_stadium_id", "league_id", "name").first()
            if saved is None:
                raise TeamNotFound(f"チームが見つかりません（id={team.id}）。")
            stadium_changed = saved["home_stadium_id"] != team.home_stadium_id
            # 集約は名前の前後の空白を除いて読むので、除いた形で比べる（空白つきの古い行の保存を改名扱いにしない）
            renamed = saved["name"].strip() != team.name
            if saved["league_id"] != team.league_id:
                # 数え方は一覧（`TeamSetupRow.league_change_blocker`）と同じ注釈（`team_game_count`）
                counts = usage_counts(teams_in(self._scope).filter(id=team.id), {"game_count": team_game_count()})
                ensure_league_change_allowed(counts["game_count"] if counts else 0)
        if renamed:
            ensure_team_name_free(teams_in(self._scope), team.name, team.id)
        if (
            stadium_changed
            and team.home_stadium_id is not None
            and not stadiums_in(self._scope).filter(id=team.home_stadium_id).exists()
        ):
            raise StadiumNotFound(f"球場が見つかりません（id={team.home_stadium_id}）。")

        # id=None（未保存）なら update_or_create が新規作成に落ちる。この使い方は
        # 型スタブで表現できないため、このファイルの id 検索は ignore で明示する
        team_row, _ = orm_models.Team.objects.update_or_create(  # type: ignore[misc]
            id=team.id,
            defaults={
                "league_id": team.league_id,
                "name": team.name,
                "home_stadium_id": team.home_stadium_id,
                "display_order": team.display_order,
            },
        )
        team.id = team_row.id

        # 選手 → 在籍・FA 宣言・主将の順。子の行は、新しい選手の id が決まってから作る
        players = team.players
        _write_changed(orm_models.Player, [(player, _player_values(player)) for player in players])

        # FA 宣言。在籍・主将と同じく upsert だけで、持っていない宣言は消さない。
        # 消すのは、選手が取り消したと記録した宣言（removed_declaration_ids）だけ。
        # 同じ年に取り消して宣言し直しても重複しないよう、消してから書く
        for player in players:
            if player.removed_declaration_ids:
                orm_models.PlayerFreeAgentDeclaration.objects.filter(
                    player_id=_saved(player.id), id__in=player.removed_declaration_ids
                ).delete()
                player.removed_declaration_ids.clear()

        # 在籍が所属と背番号の出典。選手側には持たせない
        _write_changed(
            orm_models.PlayerStint,
            [(stint, _stint_values(stint, _saved(player.id))) for player in players for stint in player.career],
        )
        _write_changed(
            orm_models.PlayerFreeAgentDeclaration,
            [
                (declaration, _declaration_values(declaration, _saved(player.id)))
                for player in players
                for declaration in player.fa_declarations
            ],
        )
        _write_changed(
            orm_models.Captaincy,
            [
                (captaincy, _captaincy_values(captaincy, _saved(player.id)))
                for player in players
                for captaincy in player.captaincies
            ],
        )
        return team

    @transaction.atomic
    def save_display_orders(self, teams: Sequence[Team]) -> None:
        """渡したチームの表示順だけを書く（W3 T8）。範囲の外のチームがあれば `TeamNotFound` で何も書かない。

        `save` を通さないので、名前・所属リーグ・本拠地の検査と在籍の比較は走らない（表示順のほかは書かない）。
        """
        _write_display_orders(
            orm_models.Team,
            teams_in(self._scope),
            teams,
            lambda team_id: TeamNotFound(f"チームが見つかりません（id={team_id}）。"),
        )

    @transaction.atomic
    def delete(self, team_id: int) -> None:
        """チームを消す。範囲の外は `TeamNotFound`、在籍・主将の在任・試合があれば `NotDeletable`（何も消さない）。

        数を読む → domain の規則（`team_deletion_blocker`）→ 範囲で絞った1行を消す、を1つのトランザクションで行う。
        消えるのはチームの行と、担当者の割り当て（中間表）だけ（在籍・試合が無いので連鎖で消える行は無い）。
        """
        rows = teams_in(self._scope).filter(id=team_id)
        counts = usage_counts(rows, team_usage())
        if counts is None:
            raise TeamNotFound(f"チームが見つかりません（id={team_id}）。")
        reason = team_deletion_blocker(counts["stint_count"], counts["captaincy_count"], counts["game_count"])
        if reason is not None:
            raise NotDeletable(reason)
        rows.delete()

    # --- 内部処理 ---

    def _to_domain(self, row: orm_models.Team, *, roster: _RosterData | None = None) -> Team:
        """ORM のチーム行をドメインのチームにする。roster を渡すとロスターも組み立てる。"""
        players = []
        if roster is not None:
            # このチームに在籍したことのある選手を、在籍の情報つきで組み立てる。
            # 同じチームへの再加入で在籍が複数ある選手は1人にまとめる
            team_player_ids = dict.fromkeys(stint.player_id for stint in row.stints.all())

            for player_id in team_player_ids:
                p = roster.players[player_id]
                career = roster.careers.get(player_id, [])
                here = next((s for s in career if s.team_id == row.id and s.is_current), None)
                # 現在このチームに居ないなら、最後にこのチームに居たときの背番号
                last_here = next((s for s in career if s.team_id == row.id), None)
                stint = here or last_here
                if stint is None:
                    continue
                players.append(
                    Player(
                        id=player_id,
                        name=p.name,
                        number=stint.number,
                        position=Position.from_label(p.position),
                        is_active=here is not None,
                        profile=profile_of(p),
                        batting=roster.batting.get(player_id, BattingLine()),
                        pitching=roster.pitching.get(player_id, PitchingLine()),
                        career=career,
                        captaincies=roster.captaincies.get(player_id, []),
                        fa_declarations=roster.declarations.get(player_id, []),
                    )
                )
            players.sort(key=lambda p: p.number.sort_key)

        return Team(
            id=row.id,
            league_id=row.league_id,
            name=row.name,
            # 範囲の外の球場は本拠地なし（`_team_rows` の注釈。注釈の列は型スタブがモデルの属性として知らない）
            home_stadium_id=row.scoped_home_stadium_id,  # type: ignore[attr-defined]
            display_order=row.display_order,
            players=players,
        )


def _careers_of(player_ids: list[int]) -> dict[int, list[Stint]]:
    """選手ごとの在籍履歴。新しい順に並べる。"""
    if not player_ids:
        return {}

    careers: dict[int, list[Stint]] = {}
    rows = (
        orm_models.PlayerStint.objects.filter(player_id__in=player_ids)
        .select_related("team")
        .order_by("-from_year", "-id")
    )
    for row in rows:
        careers.setdefault(row.player_id, []).append(
            Stint(
                id=row.id,
                team_id=row.team_id,
                team_name=row.team.name,
                number=JerseyNumber(row.number),
                from_year=row.from_year,
                to_year=row.to_year,
                signed_as=ContractStatus.from_label(row.signed_as),
                promoted_year=row.promoted_year,
                number_before_promotion=(
                    JerseyNumber(row.number_before_promotion) if row.number_before_promotion is not None else None
                ),
                # 空（None・空文字）は不明
                acquired_via=AcquisitionRoute.from_label(row.acquired_via) if row.acquired_via else None,
                left_via=DepartureRoute.from_label(row.left_via) if row.left_via else None,
            )
        )
    return careers


def _declarations_of(player_ids: list[int], scope: WorldScope) -> dict[int, list[FreeAgentDeclaration]]:
    """選手ごとの FA 宣言。新しい順に並べる。_careers_of と同じく選手 id の集合で1本のクエリにする。

    範囲の選手の宣言だけを読む（`declarations_in`。範囲の外の選手の id を渡されても読まない）。
    """
    if not player_ids:
        return {}

    declarations: dict[int, list[FreeAgentDeclaration]] = {}
    rows = declarations_in(scope).filter(player_id__in=player_ids).order_by("-year", "-id")
    for row in rows:
        declarations.setdefault(row.player_id, []).append(
            FreeAgentDeclaration(id=row.id, year=row.year, kind=FreeAgencyKind.from_label(row.kind))
        )
    return declarations


def _captaincies_of(player_ids: list[int]) -> dict[int, list[Captaincy]]:
    """選手ごとの主将在任歴。新しい順に並べる。_careers_of と同じ形。"""
    if not player_ids:
        return {}

    captaincies: dict[int, list[Captaincy]] = {}
    rows = (
        orm_models.Captaincy.objects.filter(player_id__in=player_ids)
        .select_related("team")
        .order_by("-from_year", "-id")
    )
    for row in rows:
        captaincies.setdefault(row.player_id, []).append(
            Captaincy(
                id=row.id,
                team_id=row.team_id,
                team_name=row.team.name,
                from_year=row.from_year,
                to_year=row.to_year,
            )
        )
    return captaincies


class _HasId(Protocol):
    """保存すると id が入るドメインのオブジェクト（選手・在籍・FA 宣言・主将）。"""

    id: int | None


# 変わり方ごとの UPDATE をこの数まで出す。超えたら `bulk_update` の1文にまとめる
_GROUPED_UPDATE_LIMIT = 20
# 一括更新の1文に入れる行の数。`CASE WHEN id=… THEN …` の式が長くなりすぎないように
# （SQLite の式木の上限。CLAUDE.md の「既知の罠」）
_BULK_UPDATE_BATCH = 200


def _write_changed(model: type[models.Model], items: Sequence[tuple[_HasId, dict[str, Any]]]) -> None:
    """ドメインのオブジェクトと書く値の組を、**今の行と比べて変わったものだけ**書く。新しい行の id は入れ戻す。

    - id のある行は、今の値を1本のクエリで読んで比べ、違う行の違う列だけを書く
    - id の無い行は `bulk_create` する（SQLite 3.35 以降は主キーが返る）
    - id があるのに行が無いときは、その id のまま作る（`update_or_create` と同じ意味）

    変わった行は「変わり方」（変わった列と新しい値の組）でまとめ、同じ変わり方の行を
    `UPDATE … WHERE id IN (…)` の1文で書く。シーズンを締める処理では、1球団の変わった行は
    「引退で閉じる」「戦力外で閉じる」の2通りしかない。`bulk_update` の `CASE WHEN` は行 × 列ぶんの
    式を組み立てるので、それより速い。変わり方が多いとき（`_GROUPED_UPDATE_LIMIT` 超）だけ `bulk_update` にする。

    **比べる列は書く値の dict のキーそのもの**。書く列と比べる列を別に並べると、比べ忘れた列だけが
    保存されない静かな不具合になるため。値の正規化の違い（例: 空文字と None）は「違う」と見なして
    書くだけなので、正しさは崩れない（書く行が増えるだけ）。

    **前提: `items` の対象（ドメインのオブジェクト）は重複しない。** id が None の同じオブジェクトが2回あると、
    2行 INSERT される（変更前の `update_or_create` は1回目で id が入るので冪等だった）。集約は在籍・宣言・主将を
    選手ごとに1度ずつ持つので、`save()` から渡す範囲では起きない。
    """
    if not items:
        return
    fields = list(items[0][1])
    ids = [target.id for target, _ in items if target.id is not None]
    # 辞書にするだけなので、モデルの既定の並び（Meta.ordering）は外す
    rows = model._default_manager.filter(id__in=ids).order_by().values("id", *fields)
    current = {row.pop("id"): row for row in rows}

    # ORM の行は作る分だけ作る（変わっていない行まで作ると、それだけで人数に比例する時間がかかる）
    changes: dict[tuple[tuple[str, Any], ...], list[int]] = {}
    created: list[tuple[_HasId, models.Model]] = []
    for target, values in items:
        if target.id is None or target.id not in current:
            created.append((target, model(id=target.id, **values)))
            continue
        now = current[target.id]
        if now != values:
            change = tuple((field, value) for field, value in values.items() if now[field] != value)
            changes.setdefault(change, []).append(target.id)
    if len(changes) <= _GROUPED_UPDATE_LIMIT:
        for change, row_ids in changes.items():
            model._default_manager.filter(id__in=row_ids).update(**dict(change))
    else:
        changed_fields = list(dict.fromkeys(field for change in changes for field, _ in change))
        changed_ids = {row_id for row_ids in changes.values() for row_id in row_ids}
        changed_rows = [model(id=target.id, **values) for target, values in items if target.id in changed_ids]
        model._default_manager.bulk_update(changed_rows, changed_fields, batch_size=_BULK_UPDATE_BATCH)
    if created:
        model._default_manager.bulk_create([row for _, row in created])
        for target, row in created:
            target.id = row.pk


def _saved(value: int | None) -> int:
    """保存した直後の行の id。`_write_changed` を通った後は必ず値がある。"""
    assert value is not None, "保存した行には id がある"
    return value


def _player_values(player: Player) -> dict[str, Any]:
    """選手の行に書く値。比べる列もこのキーで決まる（`_write_changed`）。"""
    return {"name": player.name, "position": player.position.value, **_profile_defaults(player.profile)}


def _stint_values(stint: Stint, player_id: int) -> dict[str, Any]:
    """在籍の行に書く値。比べる列もこのキーで決まる（`_write_changed`）。"""
    return {
        "player_id": player_id,
        "team_id": stint.team_id,
        "number": stint.number.value,
        "from_year": stint.from_year,
        "to_year": stint.to_year,
        "signed_as": stint.signed_as.value,
        "promoted_year": stint.promoted_year,
        "number_before_promotion": (
            stint.number_before_promotion.value if stint.number_before_promotion is not None else None
        ),
        "acquired_via": stint.acquired_via.value if stint.acquired_via is not None else None,
        "left_via": stint.left_via.value if stint.left_via is not None else None,
    }


def _declaration_values(declaration: FreeAgentDeclaration, player_id: int) -> dict[str, Any]:
    """FA 宣言の行に書く値。比べる列もこのキーで決まる（`_write_changed`）。"""
    return {"player_id": player_id, "year": declaration.year, "kind": declaration.kind.value}


def _captaincy_values(captaincy: Captaincy, player_id: int) -> dict[str, Any]:
    """主将在任の行に書く値。比べる列もこのキーで決まる（`_write_changed`）。"""
    return {
        "player_id": player_id,
        "team_id": captaincy.team_id,
        "from_year": captaincy.from_year,
        "to_year": captaincy.to_year,
    }


def draft_of(year: int | None, round_: int | None, *, is_development: bool) -> DraftPick | None:
    """保存済みのドラフトの3列から。年が空ならドラフトを経ていない（None）。参照クエリもこれを通す（読む変換の出典を1つにする）。

    入力（管理画面・サイトの選手の編集）の検査と変換は `DraftPick.from_inputs`（年の無い順位・育成を拒む）。
    """
    if year is None:
        return None
    return DraftPick(year=year, round=round_, is_development=is_development)


def draft_columns(draft: DraftPick | None) -> dict:
    """`draft_of` の逆。ドラフトを経ていなければ3列とも空（育成は False）。"""
    if draft is None:
        return {"draft_year": None, "draft_round": None, "is_development_draft": False}
    return {"draft_year": draft.year, "draft_round": draft.round, "is_development_draft": draft.is_development}


def _profile_defaults(profile: Profile) -> dict:
    return {
        "birth_date": profile.birth_date,
        "throws": profile.throws.value if profile.throws else "",
        "bats": profile.bats.value if profile.bats else "",
        "height_cm": profile.height_cm,
        "weight_kg": profile.weight_kg,
        "birthplace": profile.birthplace,
        **draft_columns(profile.draft),
        "high_school": profile.high_school,
        "university": profile.university,
        "corporate_team": profile.corporate_team,
        "nationality": profile.nationality,
        "name_kana": profile.name_kana,
        "back_name": profile.back_name,
        "is_foreign_player": profile.is_foreign_player,
        "foreign_background": profile.foreign_background.value if profile.foreign_background else "",
    }


def profile_of(row: orm_models.Player) -> Profile:
    return Profile(
        birth_date=row.birth_date,
        throws=Handedness.from_label(row.throws),
        bats=Handedness.from_label(row.bats),
        height_cm=row.height_cm,
        weight_kg=row.weight_kg,
        birthplace=row.birthplace,
        draft=draft_of(row.draft_year, row.draft_round, is_development=row.is_development_draft),
        high_school=row.high_school,
        university=row.university,
        corporate_team=row.corporate_team,
        nationality=row.nationality,
        name_kana=row.name_kana,
        back_name=row.back_name,
        is_foreign_player=row.is_foreign_player,
        foreign_background=ForeignBackground.from_label(row.foreign_background),
    )


# 成績の集計で読む明細の持ち主。範囲（その世界の全選手）か、選手の id の並び（選手の行は世界ごとに別なので、
# id で絞れば範囲の外は混ざらない）のどちらか。**どちらも無い（全世界を読む）呼び出しは書けない**
LineOwners = WorldScope | list[int]


def _line_rows(
    model: type[models.Model], within: LineOwners, *, stages: StageFilter, games: Q | None
) -> QuerySet[Any]:
    """成績の明細の行を、範囲か選手・区分・追加の条件で絞る（`batting_totals` などの共通の入口）。"""
    rows: QuerySet[Any] = model._default_manager.all()
    if isinstance(within, WorldScope):
        rows = rows.filter(game_rows_in_world("game", within))
    else:
        rows = rows.filter(player_id__in=within)
    rows = rows.filter(stage_condition("game", stages))
    return rows if games is None else rows.filter(games)


def batting_totals(within: LineOwners, *, stages: StageFilter, games: Q | None = None) -> dict[int, BattingLine]:
    """選手ごとの打撃成績を SQL の集計で求める。

    `stages` は数える試合の区分（必須。公式戦の成績なら `REGULAR_ONLY`）。省けると、区分を入れ忘れた集計に
    ポストシーズンが例外なしに混ざるので、既定値を持たない。`games` は追加の条件（明細の行から見た、年・期間・
    球団など）で、無ければ通算。`within` は範囲（その世界の全選手。IN 句に何千件も並べずに済む）か選手の id の並び
    （空なら何も読まない）。どちらも無い形（全世界を読む）は作らない。
    """
    if isinstance(within, list) and not within:
        return {}
    rows = _line_rows(orm_models.GameBattingLine, within, stages=stages, games=games)
    totals = rows.values("player_id").annotate(**{f: Sum(f) for f in _BATTING_FIELDS})
    # values() の行から可変のキーで取り出すため、TypedDict の字面キー検査は効かない
    return {r["player_id"]: BattingLine(**{f: r[f] or 0 for f in _BATTING_FIELDS}) for r in totals}  # type: ignore[literal-required]


def plate_appearances_and_outs_by_year(
    within: WorldScope, *, stages: StageFilter, years: Collection[int]
) -> dict[int, dict[int, tuple[int, int]]]:
    """年 → 選手 → (打席数, 投球のアウト数)。複数の年を打撃・投球それぞれ1回の集計で読む（#40 K1c）。

    打席数は年ごとの打撃の合計の `BattingLine.plate_appearances`（`batting_totals` と同じ出典）、アウト数は
    投球回の表記ごとに数えて `InningsPitched` で足す（換算の出典。`pitching_totals` と同じ）。投球のほかの項目は
    集計しない（締める処理の出場機会にはアウト数だけが要る）。どちらも無い選手は含まない。
    """
    wanted = sorted(set(years))
    if not wanted:
        return {}
    games = Q(game__year__in=wanted)
    batting = (
        _line_rows(orm_models.GameBattingLine, within, stages=stages, games=games)
        .values("player_id", "game__year")
        .annotate(**{f: Sum(f) for f in _BATTING_FIELDS})
        .order_by()
    )
    appearances = {
        (r["game__year"], r["player_id"]): BattingLine(**{f: r[f] or 0 for f in _BATTING_FIELDS}).plate_appearances  # type: ignore[literal-required]
        for r in batting
    }
    pitching = (
        _line_rows(orm_models.GamePitchingLine, within, stages=stages, games=games)
        .values("player_id", "game__year", "innings_pitched")
        .annotate(lines=Count("id"))
        .order_by()
    )
    innings: dict[tuple[int, int], InningsPitched] = {}
    for r in pitching:
        key = (r["game__year"], r["player_id"])
        # 同じ表記の行が r["lines"] 件ぶんまとまっている
        innings[key] = innings.get(key, InningsPitched.zero()) + InningsPitched.from_notation(
            r["innings_pitched"]
        ).times(r["lines"])
    result: dict[int, dict[int, tuple[int, int]]] = {year: {} for year in wanted}
    for year, player_id in sorted(appearances.keys() | innings.keys()):
        outs = innings.get((year, player_id))
        result[year][player_id] = (appearances.get((year, player_id), 0), 0 if outs is None else outs.outs)
    return result


def game_counts(
    within: LineOwners, *, stages: StageFilter, games: Q | None = None
) -> tuple[dict[int, int], dict[int, int]]:
    """選手ごとの (出場試合数, 登板数)。引数の意味は `batting_totals` と同じ。

    出場試合数は、打撃か投球のどちらかに明細がある試合の数（打席が無い途中出場も含む）。
    「出場した」の定義は `domain.services.appeared_in` が出典で、ここはそれを SQL で数え直したもの
    （打撃の明細がある試合 ＋ 打撃の明細が無く投げただけの試合）。登板数は投球の明細がある試合の数。
    成績の値オブジェクトには持たせない（守備成績の試合数と同じく、明細の行数から数える値）。
    数の無い選手はキーに現れない。
    """
    if isinstance(within, list) and not within:
        return {}, {}

    batted = {
        r["player_id"]: r["n"]
        for r in _line_rows(orm_models.GameBattingLine, within, stages=stages, games=games)
        .values("player_id")
        .annotate(n=Count("game_id", distinct=True))
        .order_by()
    }
    # 登板と、そのうち打撃の明細が無い（投げただけの）試合を1回の集計で数える
    same_game_batting = orm_models.GameBattingLine.objects.filter(
        game_id=OuterRef("game_id"), player_id=OuterRef("player_id")
    )
    pitching = (
        _line_rows(orm_models.GamePitchingLine, within, stages=stages, games=games)
        .annotate(batted=Exists(same_game_batting))
        .values("player_id")
        .annotate(n=Count("game_id", distinct=True), alone=Count("game_id", distinct=True, filter=Q(batted=False)))
        .order_by()
    )
    pitched: dict[int, int] = {}
    played = dict(batted)
    for r in pitching:
        pitched[r["player_id"]] = r["n"]
        if r["alone"]:
            played[r["player_id"]] = played.get(r["player_id"], 0) + r["alone"]
    return played, pitched


def pitching_totals(within: LineOwners, *, stages: StageFilter, games: Q | None = None) -> dict[int, PitchingLine]:
    """選手ごとの投球成績を求める。引数の意味は `batting_totals` と同じ。

    投球回だけは 5.2 が「5回と2/3」を意味する特殊な表記のため、単純な合計では
    正しくない（5.2 + 5.2 は 10.4 ではなく 11.1）。表記ごとに集計した行を取り出して
    InningsPitched に足し合わせさせる（換算は InningsPitched だけが持つ）。

    登板1回ごとに読むと数万行を Python で足すことになる。現れる表記は数十通りなので、
    SQL で（選手, 表記）ごとに集計してから足す。先発登板数と救援勝利は登板順から導く
    項目なので、同じ集計の中で条件つきに数える。
    """
    if isinstance(within, list) and not within:
        return {}
    rows = _line_rows(orm_models.GamePitchingLine, within, stages=stages, games=games)

    grouped = (
        rows.values("player_id", "innings_pitched")
        .annotate(
            lines=Count("id"),
            starts=Count("id", filter=Q(appearance_order__lte=1)),
            relief_wins=Sum("wins", filter=Q(appearance_order__gt=1)),
            **{f: Sum(f) for f in _PITCHING_COUNTS},
        )
        .order_by()
    )

    innings: dict[int, InningsPitched] = {}
    sums: dict[int, dict[str, int]] = {}
    for r in grouped:
        player_id = r["player_id"]
        # 同じ表記の行が r["lines"] 件ぶんまとまっている
        innings[player_id] = innings.get(player_id, InningsPitched.zero()) + InningsPitched.from_notation(
            r["innings_pitched"]
        ).times(r["lines"])
        entry = sums.setdefault(player_id, dict.fromkeys((*_PITCHING_COUNTS, *_DERIVED_PITCHING_COUNTS), 0))
        for name in entry:
            entry[name] += r[name] or 0  # type: ignore[literal-required]

    # entry は項目名 → 値の辞書を展開するため、引数ごとの型検査は効かない
    return {player_id: PitchingLine(innings=innings[player_id], **entry) for player_id, entry in sums.items()}  # type: ignore[arg-type]


def _to_fielded_by(value: str) -> tuple[FieldingPosition, ...]:
    """「遊-二-一」の1列から打球の処理経路に戻す。空欄は経路なし。"""
    positions = (FieldingPosition.from_label(label) for label in value.split(orm_models.FIELDED_BY_SEPARATOR))
    return tuple(position for position in positions if position is not None)


def _from_fielded_by(positions: tuple[FieldingPosition, ...]) -> str:
    """打球の処理経路を1列にまとめる。読み書きで同じ形に戻ることが条件。"""
    return orm_models.FIELDED_BY_SEPARATOR.join(position.value for position in positions)


def _required_position(label: str) -> FieldingPosition:
    """守備位置を必須として読む。失策には必ず守備者の位置が付く。"""
    position = FieldingPosition.from_label(label)
    if position is None:
        raise InvalidPosition("失策には守備位置が必要です。")
    return position


def _batting_values(entry: GameBatting) -> dict[str, Any]:
    """打撃成績1行の列の値（試合と選手の指定を除く）。`save()` と `add_all()` が同じ写し方を使う。"""
    values: dict[str, Any] = {f: getattr(entry.line, f) for f in _BATTING_FIELDS}
    values.update(
        {
            "batting_order": entry.batting_order,
            "slot_sequence": entry.slot_sequence,
            "fielding_position": (entry.fielding_position.value if entry.fielding_position else ""),
            "team_id": entry.team_id,
            "entered_sequence": entry.entered_sequence,
        }
    )
    return values


def _pitching_values(entry: GamePitching) -> dict[str, Any]:
    """投球成績1行の列の値（試合と選手の指定を除く）。"""
    values: dict[str, Any] = {f: getattr(entry.line, f) for f in _PITCHING_COUNTS}
    values["innings_pitched"] = float(entry.line.innings.to_notation())
    values["appearance_order"] = entry.appearance_order
    values["entered_inning"] = entry.entered_inning
    values["team_id"] = entry.team_id
    return values


@dataclass
class _PlateRows:
    """1試合の打席と、打席に属する進塁・代走・失策の行（まだ保存しない）。

    試合の行や打席の行の主キーが決まる前に組み立てておくため、親の id（`game_id` など）は
    書く直前に入れる。打席ごとの子の行は `rows` と同じ並びで持つ。
    """

    entries: list[PlateAppearance]
    rows: list[orm_models.GamePlateAppearance]
    advances: list[list[orm_models.GameRunnerAdvance]]
    substitutions: list[list[orm_models.GameRunnerSubstitution]]
    errors: list[list[orm_models.GameFieldingError]]

    @classmethod
    def build(cls, game: Game) -> _PlateRows:
        entries = list(game.plate_appearances_in_order())
        return cls(
            entries=entries,
            rows=[
                orm_models.GamePlateAppearance(
                    sequence=entry.sequence,
                    inning=entry.inning,
                    is_bottom=entry.is_bottom,
                    batter_id=entry.batter_id,
                    pitcher_id=entry.pitcher_id,
                    batting_order=entry.batting_order,
                    slot_sequence=entry.slot_sequence,
                    result=entry.result.value,
                    fielded_by=_from_fielded_by(entry.fielded_by),
                )
                for entry in entries
            ],
            advances=[
                [
                    orm_models.GameRunnerAdvance(
                        runner_id=advance.runner_id,
                        from_base=advance.from_base.value,
                        to_base=advance.to_base.value,
                        reason=advance.reason.value,
                        error_index=advance.error_index,
                    )
                    for advance in entry.advances
                ]
                for entry in entries
            ],
            substitutions=[
                [
                    orm_models.GameRunnerSubstitution(
                        base=substitution.base.value,
                        leaving_runner_id=substitution.leaving_runner_id,
                        entering_runner_id=substitution.entering_runner_id,
                    )
                    for substitution in entry.substitutions
                ]
                for entry in entries
            ],
            errors=[
                [
                    orm_models.GameFieldingError(
                        player_id=error.player_id, position=error.position.value, kind=error.kind.value
                    )
                    for error in entry.errors
                ]
                for entry in entries
            ],
        )


def _game_day_values(game: Game) -> dict[str, Any]:
    """試合の開始・終了・中断・観客数の列の値。**3か所（`save`・`_NewGame.build`・`_to_domain`）で同じ対応を使う。**

    `_to_domain` で写し忘れると、一覧用に読んだ集約を保存したときに記録済みの値が消える
    （`update_or_create` は defaults を全部書く）。
    """
    times = game.times
    return {
        "start_time": times.start if times else None,
        "end_time": times.end if times else None,
        "ends_next_day": times.ends_next_day if times else False,
        "interruption_minutes": times.interruption_minutes if times else 0,
        "attendance": game.attendance,
    }


def _times_of(row: orm_models.Game) -> GameTimes | None:
    """行から `GameTimes` を組み立てる。開始と終了が揃っているときだけ（片方だけの行は未記録として扱う）。"""
    if row.start_time is None or row.end_time is None:
        return None
    return GameTimes(
        start=row.start_time,
        end=row.end_time,
        ends_next_day=row.ends_next_day,
        interruption_minutes=row.interruption_minutes,
    )


@dataclass
class _NewGame:
    """新しい試合1つぶんの行（まだ保存しない）。`add_all` の書く前の仕事で組み立てる。"""

    game: Game
    row: orm_models.Game
    batting: list[orm_models.GameBattingLine]
    pitching: list[orm_models.GamePitchingLine]
    fielding: list[orm_models.GameFieldingLine]
    innings: list[orm_models.GameInningScore]
    plate: _PlateRows

    @classmethod
    def build(cls, game: Game) -> _NewGame:
        return cls(
            game=game,
            row=orm_models.Game(
                year=game.season.year,
                played_on=game.played_on,
                home_team_id=game.home_team_id,
                away_team_id=game.away_team_id,
                home_score=game.home_score,
                away_score=game.away_score,
                stage=game.stage.value,
                **_game_day_values(game),
            ),
            batting=[orm_models.GameBattingLine(player_id=e.player_id, **_batting_values(e)) for e in game.batting],
            pitching=[
                orm_models.GamePitchingLine(player_id=e.player_id, **_pitching_values(e)) for e in game.pitching
            ],
            fielding=[
                orm_models.GameFieldingLine(
                    player_id=e.player_id, team_id=e.team_id, **{f: getattr(e.line, f) for f in _FIELDING_FIELDS}
                )
                for e in game.fielding
            ],
            innings=[
                orm_models.GameInningScore(inning=inning, is_home=is_home, runs=values[inning - 1])
                for inning in range(1, game.line_score.innings + 1)
                for is_home, values in ((False, game.line_score.away), (True, game.line_score.home))
                if inning <= len(values)
            ],
            plate=_PlateRows.build(game),
        )


def _bind_game(rows: Iterable[Any], game_id: int | None) -> None:
    """組み立て済みの行に、保存で決まった試合の主キーを入れる。"""
    for row in rows:
        row.game_id = game_id


def _bind_plates(grouped: Sequence[Sequence[Any]], plate_rows: Sequence[Any]) -> list[Any]:
    """打席ごとの子の行（進塁・代走・失策）に、保存で決まった打席の主キーを入れて、1つの並びにする。"""
    children: list[Any] = []
    for plate_row, rows in zip(plate_rows, grouped, strict=True):
        for child in rows:
            child.plate_appearance_id = plate_row.pk
        children.extend(rows)
    return children


# 1回の一括書き込みにまとめる試合数。メモリと、1つの SQL に載せる行数を抑える
_ADD_ALL_CHUNK = 100


class DjangoGameRepository:
    """GameRepository の Django ORM 実装。試合（Game 集約）の永続化。

    範囲（`WorldScope`）を必須で受け取り、読み出しはすべて SQL でその世界の試合に絞る。
    1試合を id で読む・保存するときは区分を問わない（ポストシーズンの試合も開ける）。まとめて読む
    `find_all` などは公式戦だけ（公式戦の集計の材料。ポストシーズンを混ぜない）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_id(self, game_id: int) -> Game:
        try:
            row = (
                self._with_details(StageFilter.ALL_STAGES)
                .prefetch_related(self._plate_appearance_prefetch(), "fielding_lines")
                .get(id=game_id)
            )
        except orm_models.Game.DoesNotExist:
            raise GameNotFound(f"試合が見つかりません（id={game_id}）。") from None
        return self._to_domain(row, with_plate_appearances=True)

    def find_all(self, year: int | None = None) -> list[Game]:
        rows = self._with_details(StageFilter.REGULAR_ONLY)
        if year is not None:
            rows = rows.filter(year=year)
        return [self._to_domain(row) for row in rows]

    def find_by_team(self, team_id: int, year: int | None = None) -> list[Game]:
        rows = self._with_details(StageFilter.REGULAR_ONLY).filter(Q(home_team_id=team_id) | Q(away_team_id=team_id))
        if year is not None:
            rows = rows.filter(year=year)
        return [self._to_domain(row) for row in rows]

    @staticmethod
    def _plate_appearance_prefetch() -> Prefetch:
        """打席を進塁・代走・失策ごとまとめて読む。

        多段の prefetch を素で書くと、SQLite では関連が1000件を超えた時点で
        OR 連結クエリになって落ちる（既知の罠）。打席を軸に1段ずつまとめて読む。
        """
        return Prefetch(
            "plate_appearances",
            queryset=orm_models.GamePlateAppearance.objects.prefetch_related("advances", "substitutions", "errors"),
        )

    def find_between_teams(self, team_ids: set[int], year: int | None = None) -> list[Game]:
        """渡したチームどうしの試合だけ。**絞り込みは SQL 側で行う**。

        全試合を読んでから Python で捨てると、使わない試合の打撃・投球の明細まで
        組み立てることになる（リーグ6チームぶんを得るために全48チームぶんの
        明細を読んでいて、4.5秒かかっていた）。
        """
        rows = self._with_details(StageFilter.REGULAR_ONLY).filter(
            home_team_id__in=team_ids, away_team_id__in=team_ids
        )
        if year is not None:
            rows = rows.filter(year=year)
        return [self._to_domain(row) for row in rows]

    def _with_details(self, stages: StageFilter) -> QuerySet[orm_models.Game]:
        """打撃・投球・イニングスコアの明細つきで、範囲と区分の試合を読む。集約として扱うときに使う。

        **打席は含めない。** 1試合で約280行あり、まとめて読む用途（リーグ集計など）で
        付けると数十万行を組み立てることになる。打席が要るのは1試合を編集するときだけで、
        そこは `find_by_id` が読む。
        """
        return games_in(self._scope, stages=stages).prefetch_related(
            "batting_lines", "pitching_lines", "inning_scores"
        )

    @transaction.atomic
    def save(self, game: Game) -> Game:
        # 打撃・投球の明細は打席から導ける値だが、通算成績の集計のために保存もしている。
        # 同じ事実を2か所に持つので、食い違ったまま保存されないよう集約に照合させる
        if game.read_only:
            raise InvalidGame("参照専用に読んだ試合は保存できません（読んでいない明細が消えます）。")
        ensure_lines_match_plate_appearances(game)
        self._ensure_in_scope(game)
        self._ensure_years_not_closed({game.season.year})
        row, _ = orm_models.Game.objects.update_or_create(  # type: ignore[misc]
            id=game.id,
            defaults={
                "year": game.season.year,
                "played_on": game.played_on,
                "home_team_id": game.home_team_id,
                "away_team_id": game.away_team_id,
                "home_score": game.home_score,
                "away_score": game.away_score,
                "stage": game.stage.value,
                **_game_day_values(game),
            },
        )
        game.id = row.id

        for entry in game.batting:
            line_row, _ = orm_models.GameBattingLine.objects.update_or_create(
                game=row, player_id=entry.player_id, defaults=_batting_values(entry)
            )
            entry.id = line_row.id

        for pitching_entry in game.pitching:
            pitching_row, _ = orm_models.GamePitchingLine.objects.update_or_create(
                game=row, player_id=pitching_entry.player_id, defaults=_pitching_values(pitching_entry)
            )
            pitching_entry.id = pitching_row.id

        self._save_line_score(row, game)
        self._save_plate_appearances(row, game)
        self._save_fielding(row, game)

        # 集約から外された成績は削除する。上書きだけだと、いったん入力した
        # 選手を「出場していない」に戻せない
        orm_models.GameBattingLine.objects.filter(game=row).exclude(
            player_id__in=[e.player_id for e in game.batting]
        ).delete()
        orm_models.GamePitchingLine.objects.filter(game=row).exclude(
            player_id__in=[e.player_id for e in game.pitching]
        ).delete()

        return game

    def add_all(self, games: Sequence[Game]) -> None:
        """新しい試合を種類ごとの一括書き込みで保存する。検査は `save()` と同じで、書く前に全試合ぶん済ませる。"""
        with transaction.atomic():
            self.prepare_add_all(games)()

    def prepare_add_all(self, games: Sequence[Game]) -> Callable[[], None]:
        """`add_all` の、書く前の仕事（検査と行の組み立て）だけを済ませ、書き込みの関数を返す。

        検査と組み立ては CPU の仕事で、DB に触れない（範囲の確認の読み取りだけ）。呼び手が書き込み
        トランザクションの外で済ませ、返った関数だけをトランザクションの中で呼べば、書き込みロックを
        持つのは SQL を流す間だけになる。返す関数を呼ばなければ何も書かれない。
        """
        for game in games:
            if game.id is not None:
                raise InvalidGame("保存済みの試合は add_all では書けません（更新は save を使います）。")
            # `save()` と同じ照合。食い違ったまま保存されないよう、集約に確かめさせる
            ensure_lines_match_plate_appearances(game)
        self._ensure_teams_in_scope({team_id for game in games for team_id in (game.home_team_id, game.away_team_id)})
        self._ensure_years_not_closed({game.season.year for game in games})

        prepared = [_NewGame.build(game) for game in games]

        def write() -> None:
            for start in range(0, len(prepared), _ADD_ALL_CHUNK):
                self._insert_new(prepared[start : start + _ADD_ALL_CHUNK])

        return write

    @classmethod
    def _insert_new(cls, items: Sequence[_NewGame]) -> None:
        """組み立て済みの試合を、試合の行から明細・イニングスコア・打席まで種類ごとに bulk_create する。"""
        rows = orm_models.Game.objects.bulk_create([item.row for item in items])
        # 主キーを返さない DB（SQLite 3.35 未満）では、行と集約を対応づけられない
        if any(row.pk is None for row in rows):
            raise RuntimeError("bulk_create が主キーを返さない DB には対応していません。")
        batting_rows: list[orm_models.GameBattingLine] = []
        pitching_rows: list[orm_models.GamePitchingLine] = []
        fielding_rows: list[orm_models.GameFieldingLine] = []
        inning_rows: list[orm_models.GameInningScore] = []
        for item, row in zip(items, rows, strict=True):
            item.game.id = row.pk
            for lines in (item.batting, item.pitching, item.fielding, item.innings):
                _bind_game(lines, row.pk)
            batting_rows.extend(item.batting)
            pitching_rows.extend(item.pitching)
            fielding_rows.extend(item.fielding)
            inning_rows.extend(item.innings)
        orm_models.GameBattingLine.objects.bulk_create(batting_rows)
        orm_models.GamePitchingLine.objects.bulk_create(pitching_rows)
        orm_models.GameFieldingLine.objects.bulk_create(fielding_rows)
        orm_models.GameInningScore.objects.bulk_create(inning_rows)
        cls._create_plate_appearances([(item.plate, row) for item, row in zip(items, rows, strict=True)])

    def _ensure_teams_in_scope(self, team_ids: set[int]) -> None:
        if teams_in(self._scope).filter(id__in=team_ids).count() != len(team_ids):
            raise TeamNotFound("試合のチームが見つかりません。")

    def _ensure_years_not_closed(self, years: set[int]) -> None:
        """ペナントの世界の、締めた年の試合は書かない（`AlreadyClosed`）。実データには関係しない。

        締めたシーズンのタイトル受賞者は表彰として保存してある（#248。CLAUDE.md の例外）。締めた年の試合が
        書き換わると、保存した受賞者と試合から導いた受賞者がずれるので、書き込みの入口で拒む。
        締めたかの判定は domain の `is_season_closed`（翌年の能力があるか）。締める前の年（シーズン終了後の
        ポストシーズンなど）は書ける。
        """
        if closed := closed_years(self._scope, years):
            raise AlreadyClosed(
                f"{closed[0]}年のシーズンは既に締めているので、その年の試合は書けません。", year=closed[0]
            )

    def _ensure_in_scope(self, game: Game) -> None:
        """範囲の外の試合・チームには書けない（別の世界の試合を書き換えない）。"""
        self._ensure_teams_in_scope({game.home_team_id, game.away_team_id})
        if (
            game.id is not None
            and not games_in(self._scope, stages=StageFilter.ALL_STAGES).filter(id=game.id).exists()
        ):
            raise GameNotFound(f"試合が見つかりません（id={game.id}）。")

    @staticmethod
    def _save_fielding(row: orm_models.Game, game: Game) -> None:
        """守備成績を保存する。**打席を省いて読んだ集約では何もしない。**

        守備成績は打席と一緒に読む（`find_by_id`）。省いて読んだ集約の `fielding` は空だが、
        それは「守備が無い」ではない。空として扱うと、一覧のために読んだ試合を保存しただけで
        守備成績が全部消える（打席と同じ罠）。
        """
        if not game.plate_appearances_loaded:
            return

        for entry in game.fielding:
            fielding_row, _ = orm_models.GameFieldingLine.objects.update_or_create(
                game=row,
                player_id=entry.player_id,
                defaults={"team_id": entry.team_id, **{f: getattr(entry.line, f) for f in _FIELDING_FIELDS}},
            )
            entry.id = fielding_row.id
        orm_models.GameFieldingLine.objects.filter(game=row).exclude(
            player_id__in=[entry.player_id for entry in game.fielding]
        ).delete()

    @staticmethod
    def _save_line_score(row: orm_models.Game, game: Game) -> None:
        """イニングスコアを保存する。回数が減った場合は余った行を消す。"""
        score = game.line_score
        for inning in range(1, score.innings + 1):
            for is_home in (False, True):
                values = score.home if is_home else score.away
                if inning > len(values):
                    continue
                orm_models.GameInningScore.objects.update_or_create(
                    game=row,
                    inning=inning,
                    is_home=is_home,
                    defaults={"runs": values[inning - 1]},
                )
        orm_models.GameInningScore.objects.filter(game=row, inning__gt=score.innings).delete()

    @classmethod
    def _save_plate_appearances(cls, row: orm_models.Game, game: Game) -> None:
        """打席の記録を保存する。

        **打席を省いて読んだ集約では何もしない。** 省略を「記録が無い」と解釈すると、
        一覧のために読んだ試合を保存しただけで記録済みの打席が全部消える
        （既知の罠と同じ形。エラーにならないので気づけない）。

        記録があるときは、その試合の打席をいったん消してから入れ直す。進塁・代走・失策は
        打席の中の位置で識別する（`error_index` が並び順を指す）ため、1行ずつ突き合わせても
        安定した対応が付けられない。1試合あたり6クエリで済み、行ごとの更新より速い。
        """
        if not game.plate_appearances_loaded:
            return

        orm_models.GamePlateAppearance.objects.filter(game=row).delete()
        cls._create_plate_appearances([(_PlateRows.build(game), row)])

    @staticmethod
    def _create_plate_appearances(items: Sequence[tuple[_PlateRows, orm_models.Game]]) -> None:
        """打席・進塁・代走・失策を、試合をまたいで種類ごとに bulk_create する。

        (組み立て済みの打席の行, 保存済みの試合の行) の組を渡す。保存した打席の id は集約の打席に入る。
        """
        entries: list[PlateAppearance] = []
        plate_rows: list[orm_models.GamePlateAppearance] = []
        advance_rows: list[list[orm_models.GameRunnerAdvance]] = []
        substitution_rows: list[list[orm_models.GameRunnerSubstitution]] = []
        error_rows: list[list[orm_models.GameFieldingError]] = []
        for plate, row in items:
            for plate_row in plate.rows:
                plate_row.game_id = row.pk
            entries.extend(plate.entries)
            plate_rows.extend(plate.rows)
            advance_rows.extend(plate.advances)
            substitution_rows.extend(plate.substitutions)
            error_rows.extend(plate.errors)
        if not plate_rows:
            return

        saved = orm_models.GamePlateAppearance.objects.bulk_create(plate_rows)
        if any(r.pk is None for r in saved):
            # bulk_create が主キーを返すかは DB に依存するため、返さないときは読み直して対応づける
            by_key = {
                (r.game_id, r.sequence): r
                for r in orm_models.GamePlateAppearance.objects.filter(game_id__in={row.pk for _, row in items})
            }
            saved = [by_key[(r.game_id, r.sequence)] for r in plate_rows]
        for entry, plate_row in zip(entries, saved, strict=True):
            entry.id = plate_row.pk

        orm_models.GameRunnerAdvance.objects.bulk_create(_bind_plates(advance_rows, saved))
        orm_models.GameRunnerSubstitution.objects.bulk_create(_bind_plates(substitution_rows, saved))
        orm_models.GameFieldingError.objects.bulk_create(_bind_plates(error_rows, saved))

    @staticmethod
    def _to_plate_appearances(row: orm_models.Game) -> list[PlateAppearance]:
        """行から打席の記録を組み立てる。進塁・代走・失策は打席の中の並びを保つ。"""
        return [
            PlateAppearance(
                id=pa.id,
                sequence=pa.sequence,
                inning=pa.inning,
                is_bottom=pa.is_bottom,
                batter_id=pa.batter_id,
                pitcher_id=pa.pitcher_id,
                batting_order=pa.batting_order,
                slot_sequence=pa.slot_sequence,
                result=PlateAppearanceResult.from_label(pa.result),
                fielded_by=_to_fielded_by(pa.fielded_by),
                advances=[
                    RunnerAdvance(
                        runner_id=advance.runner_id,
                        from_base=Base(advance.from_base),
                        to_base=Base(advance.to_base),
                        reason=AdvanceReason.from_label(advance.reason),
                        error_index=advance.error_index,
                    )
                    for advance in pa.advances.all()
                ],
                substitutions=[
                    RunnerSubstitution(
                        base=Base(substitution.base),
                        leaving_runner_id=substitution.leaving_runner_id,
                        entering_runner_id=substitution.entering_runner_id,
                    )
                    for substitution in pa.substitutions.all()
                ],
                errors=[
                    FieldingError(
                        player_id=error.player_id,
                        position=_required_position(error.position),
                        kind=ErrorKind.from_label(error.kind),
                    )
                    for error in pa.errors.all()
                ],
            )
            for pa in row.plate_appearances.all()
        ]

    @staticmethod
    def _to_fielding(row: orm_models.Game) -> list[GameFielding]:
        return [
            GameFielding(
                id=f.id,
                player_id=f.player_id,
                line=FieldingLine(**{name: getattr(f, name) for name in _FIELDING_FIELDS}),
                team_id=f.team_id,
            )
            for f in row.fielding_lines.all()
        ]

    @staticmethod
    def _to_line_score(row: orm_models.Game) -> LineScore:
        """行から回ごとの得点を組み立てる。抜けている回は 0 で埋める。"""
        halves: dict[bool, dict[int, int]] = {False: {}, True: {}}
        for entry in row.inning_scores.all():
            halves[entry.is_home][entry.inning] = entry.runs

        def to_tuple(values: dict[int, int]) -> tuple[int, ...]:
            if not values:
                return ()
            return tuple(values.get(i, 0) for i in range(1, max(values) + 1))

        return LineScore(away=to_tuple(halves[False]), home=to_tuple(halves[True]))

    @classmethod
    def _to_domain(cls, row: orm_models.Game, *, with_plate_appearances: bool = False) -> Game:
        """行から集約を組み立てる。

        打席を読んだかどうかは集約に持たせる。読んでいない集約をそのまま保存しても
        記録済みの打席が消えないようにするため（`_save_plate_appearances` を参照）。
        """
        game = Game(
            id=row.id,
            season=Season(row.year),
            played_on=row.played_on,
            home_team_id=row.home_team_id,
            away_team_id=row.away_team_id,
            home_score=row.home_score,
            away_score=row.away_score,
            line_score=cls._to_line_score(row),
            plate_appearances=cls._to_plate_appearances(row) if with_plate_appearances else [],
            fielding=cls._to_fielding(row) if with_plate_appearances else [],
            plate_appearances_loaded=with_plate_appearances,
            times=_times_of(row),
            attendance=row.attendance,
            stage=GameStage.from_label(row.stage),
        )
        game.batting = [game_batting_of(b) for b in row.batting_lines.all()]
        game.pitching = [game_pitching_of(p) for p in row.pitching_lines.all()]
        return game


def game_batting_of(row: orm_models.GameBattingLine) -> GameBatting:
    """打撃の明細の行を、試合の中の1人ぶんの打撃にする。"""
    return GameBatting(
        id=row.id,
        player_id=row.player_id,
        line=BattingLine(**{f: getattr(row, f) for f in _BATTING_FIELDS}),
        team_id=row.team_id,
        entered_sequence=row.entered_sequence,
        batting_order=row.batting_order,
        slot_sequence=row.slot_sequence,
        fielding_position=FieldingPosition.from_label(row.fielding_position),
    )


def game_pitching_of(row: orm_models.GamePitchingLine) -> GamePitching:
    """投球の明細の行を、試合の中の1人ぶんの投球にする。"""
    return GamePitching(
        id=row.id,
        player_id=row.player_id,
        line=PitchingLine(
            innings=InningsPitched.from_notation(row.innings_pitched),
            **{f: getattr(row, f) for f in _PITCHING_COUNTS},
            # 1試合の行なので、先発なら1、救援での勝利ならその勝利数
            starts=1 if row.appearance_order <= 1 else 0,
            relief_wins=row.wins if row.appearance_order > 1 else 0,
        ),
        team_id=row.team_id,
        appearance_order=row.appearance_order,
        entered_inning=row.entered_inning,
    )


# リーグの外国人枠の3列（計・投手・野手）。`ForeignPlayerRules` との変換は下の2つの関数だけが行う
# （リポジトリと参照クエリが同じ変換を使う）
FOREIGN_RULE_FIELDS = ("foreign_active_limit", "foreign_active_pitcher_limit", "foreign_active_batter_limit")


def foreign_rules_from(active: int | None, pitchers: int | None, batters: int | None) -> ForeignPlayerRules:
    """リーグの3列（`FOREIGN_RULE_FIELDS` の順）から外国人枠を作る。"""
    return ForeignPlayerRules(active=active, pitchers=pitchers, batters=batters)


def foreign_rule_values(rules: ForeignPlayerRules) -> dict[str, int | None]:
    """外国人枠を、リーグの3列の値にする。"""
    return dict(zip(FOREIGN_RULE_FIELDS, (rules.active, rules.pitchers, rules.batters), strict=True))


# --- 登録（リーグ・チーム・球場の作成・編集・削除。W3 #79）の部品 ---
#
# 「消してよいか」の材料の数え方。**出典はここだけ**で、リポジトリの削除と参照クエリの一覧（`DjangoSetupQuery`）が
# 同じ注釈を使う（数え方が2か所でずれると、一覧では消せると出るのに消すと弾かれる）。どれも相関した副問い合わせで
# 数えるので、ほかの数と結合で掛け合わさらず、一覧の行数によらずクエリは1本のまま。


def _count_of(rows: QuerySet[Any]) -> Subquery:
    """`OuterRef` で外側の行に相関させた `rows` の行数（副問い合わせ1つ。GROUP BY を作らない COUNT）。"""
    counted = rows.order_by().annotate(n=Func(F("pk"), function="COUNT", output_field=IntegerField())).values("n")
    return Subquery(counted, output_field=IntegerField())


def league_usage() -> dict[str, Subquery]:
    """リーグを消してよいかの材料（`league_deletion_blocker`）: 所属するチームの数。"""
    return {"team_count": _count_of(orm_models.Team.objects.filter(league_id=OuterRef("pk")))}


def team_game_count() -> Subquery:
    """チームの試合の数（`OuterRef("pk")` のチーム）。消してよいか・所属リーグを変えてよいかの材料。

    区分（公式戦・ポストシーズン）もホーム・ビジターも問わず数える（消すと連鎖で消える試合の全部）。
    """
    pk = OuterRef("pk")
    games = orm_models.Game.objects.filter(stage_condition("", StageFilter.ALL_STAGES))
    return _count_of(games.filter(Q(home_team_id=pk) | Q(away_team_id=pk)))


def team_usage() -> dict[str, Subquery]:
    """チームを消してよいかの材料（`team_deletion_blocker`）と、消すと外れる担当者の数。

    試合の数は `team_game_count`（所属リーグの変更の検査と同じ数え方）。
    """
    pk = OuterRef("pk")
    return {
        "stint_count": _count_of(orm_models.PlayerStint.objects.filter(team_id=pk)),
        "captaincy_count": _count_of(orm_models.Captaincy.objects.filter(team_id=pk)),
        "game_count": team_game_count(),
        "manager_count": _count_of(orm_models.Team.managers.through.objects.filter(team_id=pk)),
    }


def stadium_usage(scope: WorldScope) -> dict[str, Subquery]:
    """球場を消してよいかの材料（`stadium_deletion_blocker`）: 本拠地にしている実データのチームと、世界の球団の数。

    世界の球団は、範囲のワークスペースの世界（全部）の球団を数える（世界は球場を共有する。2026-10-25 決定）。
    """
    pk = OuterRef("pk")
    return {
        "real_home_team_count": _count_of(teams_in(scope).filter(home_stadium_id=pk)),
        "world_home_team_count": _count_of(teams_of_worlds_in(scope.workspace_id).filter(home_stadium_id=pk)),
    }


def usage_counts(rows: QuerySet[Any], usage: dict[str, Subquery]) -> dict[str, int] | None:
    """`rows`（範囲で絞った1行）の、`usage`（上の注釈のどれか）の数。行が無ければ None。クエリ1本。"""
    return rows.annotate(**usage).values(*usage).first()


class _Ordered(Protocol):
    id: int | None
    display_order: int


def _write_display_orders(
    model: type[orm_models.League] | type[orm_models.Team],
    rows: QuerySet[Any],
    items: Sequence[_Ordered],
    not_found: Callable[[int | None], DomainError],
) -> None:
    """範囲の行（`rows`）のうち `items` の表示順だけを書く（W3 T8）。読む1本と、変わった行の `bulk_update`。

    `items` に範囲の外の id（id の無い行を含む）が1つでもあれば `not_found` の例外で、何も書かない。
    """
    orders = {item.id: item.display_order for item in items}
    found = list(rows.filter(id__in=[i for i in orders if i is not None]).only("id", "display_order"))
    missing = set(orders) - {row.id for row in found}
    if missing:
        raise not_found(next(iter(missing)))
    changed = [row for row in found if row.display_order != orders[row.id]]
    for row in changed:
        row.display_order = orders[row.id]
    if changed:
        model.objects.bulk_update(changed, ["display_order"])


def _name_taken(rows: QuerySet[Any], name: str, own_id: int | None) -> bool:
    """範囲の行（`rows`）に、自分（`own_id`）以外で同じ名前の行があるか。"""
    same = rows.filter(name=name)
    if own_id is not None:
        same = same.exclude(id=own_id)
    return same.exists()


def duplicate_team_name(name: str) -> DuplicateName:
    """チーム名の重複の例外（文言の出典）。"""
    return DuplicateName(f"同じ名前のチーム「{name}」がすでにあります。")


def ensure_team_name_free(teams: QuerySet[orm_models.Team], name: str, own_id: int | None) -> None:
    """`teams`（範囲の実データのチーム）に、自分（`own_id`）以外で同じ名前のチームがあれば `DuplicateName`。

    チーム名の一意（ワークスペースの中。W3 #79）の検査の**出典はここだけ**で、`DjangoTeamRepository.save` と
    管理画面のチームのフォーム（`admin.TeamForm`・リーグの変更画面のインライン）が同じ関数を通す。
    チームの帰属はリーグ経由なので DB の一意制約では書けない。
    """
    if _name_taken(teams, name, own_id):
        raise duplicate_team_name(name)


def _violates_unique(error: IntegrityError, model: type[models.Model], constraint_names: Sequence[str]) -> bool:
    """`error` が `model` の一意制約（`constraint_names`）の違反か。

    制約の出典は ORM の `Meta.constraints`（0076）。SQLite は違反の文言に制約名ではなく列（「表.列, 表.列」）を
    出すので、制約名と、制約の列から組み立てた文言のどちらかを含むかで見る。
    """
    message = str(error)
    for constraint in model._meta.constraints:
        if constraint.name not in constraint_names or not isinstance(constraint, models.UniqueConstraint):
            continue
        fields = [model._meta.get_field(name) for name in constraint.fields]
        columns = ", ".join(
            f"{model._meta.db_table}.{field.column}" for field in fields if isinstance(field, models.Field)
        )
        if constraint.name in message or columns in message:
            return True
    return False


# 名前の一意制約（0076 と、ペナントの世界の中の一意）。
# 保存の前の確認をすり抜けた同時の書き込みは、これで `DuplicateName` に訳す
_LEAGUE_NAME_CONSTRAINTS = ("unique_workspace_league_name", "unique_world_league_name")
_STADIUM_NAME_CONSTRAINTS = ("unique_workspace_stadium_name",)


class DjangoLeagueRepository:
    """LeagueRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    名前の一意（範囲の中）は2段で守る: 保存の前に範囲の中の同名を確かめ（ふだんはここで `DuplicateName`）、
    確かめた後の同時の書き込みで DB の一意制約に当たったら、その `IntegrityError` を `DuplicateName` に訳す。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_id(self, league_id: int) -> League:
        try:
            row = leagues_in(self._scope).get(id=league_id)
        except orm_models.League.DoesNotExist:
            raise LeagueNotFound(f"リーグが見つかりません（id={league_id}）。") from None
        return self._to_domain(row)

    def find_all(self) -> list[League]:
        # 管理画面で手動設定した表示順を既定にする。順位表・ダッシュボードの
        # タブ・チーム一覧の並びが、この順に揃う
        return [self._to_domain(row) for row in leagues_in(self._scope).order_by("display_order", "name")]

    @transaction.atomic
    def save(self, league: League) -> League:
        """リーグを保存する。新しいリーグは範囲の世界に属する。範囲の外のリーグには書けない。

        範囲の中に同じ名前のリーグがあれば `DuplicateName` で、何も書かない。
        """
        if league.id is not None and not leagues_in(self._scope).filter(id=league.id).exists():
            raise LeagueNotFound(f"リーグが見つかりません（id={league.id}）。")
        if _name_taken(leagues_in(self._scope), league.name, league.id):
            raise self._duplicate(league.name)
        defaults: dict[str, object] = {
            "name": league.name,
            "display_order": league.display_order,
            **foreign_rule_values(league.foreign_rules),
            "registered_player_limit": league.registered_player_limit,
        }
        if league.id is None:
            # 帰属は作るときに決め、既存のリーグの workspace・world は書き換えない。
            # 実データのリーグは範囲のワークスペースに、ペナントのリーグは世界（経由でワークスペース）に属す
            if self._scope.world_id is None:
                defaults["workspace_id"] = self._scope.workspace_id
                defaults["world_id"] = None
            else:
                defaults["workspace_id"] = None
                defaults["world_id"] = self._scope.world_id
        try:
            # 違反しても外側のトランザクションを使い続けられるよう、書き込みだけをセーブポイントで包む
            with transaction.atomic():
                row, _ = orm_models.League.objects.update_or_create(  # type: ignore[misc]
                    id=league.id,
                    defaults=defaults,
                )
        except IntegrityError as error:
            if _violates_unique(error, orm_models.League, _LEAGUE_NAME_CONSTRAINTS):
                raise self._duplicate(league.name) from None
            raise
        league.id = row.id
        return league

    @transaction.atomic
    def save_display_orders(self, leagues: Sequence[League]) -> None:
        """渡したリーグの表示順だけを書く（W3 T8）。範囲の外のリーグがあれば `LeagueNotFound` で何も書かない。"""
        _write_display_orders(
            orm_models.League,
            leagues_in(self._scope),
            leagues,
            lambda league_id: LeagueNotFound(f"リーグが見つかりません（id={league_id}）。"),
        )

    @transaction.atomic
    def delete(self, league_id: int) -> None:
        """リーグを消す。範囲の外は `LeagueNotFound`、チームがあれば `NotDeletable`（何も消さない）。

        数を読む → domain の規則（`league_deletion_blocker`）→ 範囲で絞った1行を消す、を1つのトランザクションで行う。
        """
        rows = leagues_in(self._scope).filter(id=league_id)
        counts = usage_counts(rows, league_usage())
        if counts is None:
            raise LeagueNotFound(f"リーグが見つかりません（id={league_id}）。")
        if (reason := league_deletion_blocker(counts["team_count"])) is not None:
            raise NotDeletable(reason)
        rows.delete()

    @staticmethod
    def _duplicate(name: str) -> DuplicateName:
        return DuplicateName(f"同じ名前のリーグ「{name}」がすでにあります。")

    @staticmethod
    def _to_domain(row: orm_models.League) -> League:
        return League(
            id=row.id,
            name=row.name,
            foreign_rules=foreign_rules_from(
                row.foreign_active_limit, row.foreign_active_pitcher_limit, row.foreign_active_batter_limit
            ),
            display_order=row.display_order,
            registered_player_limit=row.registered_player_limit,
        )


class DjangoStadiumRepository:
    """StadiumRepository の Django ORM 実装。**実データの範囲だけ**で組み立てる（ペナントの範囲なら `InvalidWorld`）。

    球場はワークスペースに直属し、そのワークスペースのペナントの世界と共有する（2026-10-25 決定）。読み書きは
    範囲の球場（`stadiums_in`）に絞り、ほかのワークスペースの球場の id は `StadiumNotFound`。
    名前の一意は `DjangoLeagueRepository` と同じ2段（保存の前の確認と、一意制約の違反の訳し）で守る。
    """

    def __init__(self, scope: WorldScope) -> None:
        if scope.is_pennant:
            raise InvalidWorld("球場は実データの範囲で読み書きします。ペナントの世界の範囲は渡せません。")
        self._scope = scope

    def find_by_id(self, stadium_id: int) -> Stadium:
        try:
            row = stadiums_in(self._scope).get(id=stadium_id)
        except orm_models.Stadium.DoesNotExist:
            raise StadiumNotFound(f"球場が見つかりません（id={stadium_id}）。") from None
        return self._to_domain(row)

    @transaction.atomic
    def save(self, stadium: Stadium) -> Stadium:
        """球場を保存する。新しい球場は範囲のワークスペースに属する（既存の球場のワークスペースは書き換えない）。"""
        rows = stadiums_in(self._scope)
        if stadium.id is not None and not rows.filter(id=stadium.id).exists():
            raise StadiumNotFound(f"球場が見つかりません（id={stadium.id}）。")
        if _name_taken(rows, stadium.name, stadium.id):
            raise self._duplicate(stadium.name)
        profile = stadium.profile
        values: dict[str, Any] = {
            "name": stadium.name,
            "city": profile.city,
            "capacity": profile.capacity,
            "surface": profile.surface,
            "roof": profile.roof,
            "opened_year": profile.opened_year,
        }
        try:
            with transaction.atomic():
                if stadium.id is None:
                    stadium.id = orm_models.Stadium.objects.create(workspace_id=self._scope.workspace_id, **values).id
                else:
                    rows.filter(id=stadium.id).update(**values)
        except IntegrityError as error:
            if _violates_unique(error, orm_models.Stadium, _STADIUM_NAME_CONSTRAINTS):
                raise self._duplicate(stadium.name) from None
            raise
        return stadium

    @transaction.atomic
    def delete(self, stadium_id: int) -> None:
        """球場を消す。範囲の外は `StadiumNotFound`、本拠地にしているチーム（世界の球団を含む）があれば
        `NotDeletable`。

        数を読む → domain の規則（`stadium_deletion_blocker`）→ 範囲で絞った1行を消す、を1つのトランザクションで行う。
        """
        rows = stadiums_in(self._scope).filter(id=stadium_id)
        counts = usage_counts(rows, stadium_usage(self._scope))
        if counts is None:
            raise StadiumNotFound(f"球場が見つかりません（id={stadium_id}）。")
        reason = stadium_deletion_blocker(counts["real_home_team_count"], counts["world_home_team_count"])
        if reason is not None:
            raise NotDeletable(reason)
        rows.delete()

    @staticmethod
    def _duplicate(name: str) -> DuplicateName:
        return DuplicateName(f"同じ名前の球場「{name}」がすでにあります。")

    @staticmethod
    def _to_domain(row: orm_models.Stadium) -> Stadium:
        return Stadium(id=row.id, name=row.name, profile=stadium_profile_of(row))


def stadium_profile_of(row: orm_models.Stadium) -> StadiumProfile:
    """球場の行の属性（所在地・収容人数・グラウンド・屋根・開場年）。リポジトリと参照クエリが同じ変換を使う。"""
    return StadiumProfile(
        city=row.city,
        capacity=row.capacity,
        surface=row.surface,
        opened_year=row.opened_year,
        roof=row.roof,
    )


# 範囲（世界・ワークスペースの実データ）に属する行を消す順（子から親へ）。(モデル, そのモデルから League へ至る道)。
# 世界の削除（`DjangoWorldRepository.delete`）とワークスペースの削除（`DjangoWorkspaceRepository.delete`）が使う。
# どちらも Django の CASCADE の collector に任せない。打席などは1シーズンで数十万行
# あり、collector は消す行を Python に集めてしまうため。ここに挙げたモデルと、選手・球団・
# リーグ・世界は、`tests/integration/test_world_isolation.py` の分類表が「世界に属する」と
# したものと一致することを検査している（足したモデルを消し忘れると、そのテストが落ちる）。
# 試合とその明細は区分（公式戦・ポストシーズン）を問わず全部消すので、`game_rows_condition` ではなく範囲だけで絞る
_GAME_ROUTE = "home_team__league"


def closed_years(scope: WorldScope, years: Iterable[int]) -> list[int]:
    """ペナントの世界の、`years` のうち締めた年（昇順）。実データの範囲は常に空。

    締めたかの判定は domain の `is_season_closed`（翌年の能力があるか）。締めた年の試合（`DjangoGameRepository`）と
    人気（`DjangoPopularityRepository`）を書かないための検査が共有する。

    世界の行は範囲のワークスペースの台帳から引く（ほかのワークスペースの世界の行を読まない）。引けなければ範囲の
    取り違え（ほかのワークスペースの世界）なので、検査を飛ばさずに `WorldNotFound` で拒む。
    """
    world_id = scope.world_id
    wanted = set(years)
    if world_id is None or not wanted:
        return []
    start_year = worlds_in(scope.workspace_id).filter(id=world_id).values_list("start_year", flat=True).first()
    if start_year is None:
        raise WorldNotFound(f"世界が見つかりません（id={world_id}）。")
    # 翌年の能力の有無は年ごとの exists（最初の1行で止まる。ふつうは1年ぶんの1クエリ）
    return sorted(
        year
        for year in wanted
        if is_season_closed(
            year=year,
            start_year=start_year,
            next_year_ratings_exist=ratings_in(scope).filter(year=year + 1).exists(),
        )
    )


_SCOPE_ROWS_CHILD_FIRST: tuple[tuple[type[models.Model], str], ...] = (
    # ドラフト会議の記録は世界を直接指し、行動と人数の幅は球団を指すので、球団を消す前に消す（行から先に）
    (orm_models.PennantDraftAction, "draft"),
    (orm_models.PennantDraftSlot, "draft"),
    (orm_models.PennantDraft, ""),
    # 締めた年の抽選は選手を、入札は球団を指すので、それらを消す前に消す（入札から先に）
    (orm_models.PennantDraftLotteryBid, "team__league"),
    (orm_models.PennantDraftLottery, "player__stints__team__league"),
    # 能力は選手の在籍をたどって世界が決まるので、在籍を消す前に消す
    # 表彰は選手・球団・リーグを指すので、それらを消す前に消す
    (orm_models.PennantAward, "league"),
    # 日本一の記録は球団を指すので、球団を消す前に消す
    (orm_models.PennantChampionship, "team__league"),
    # 球団の人気も球団を指すので、球団を消す前に消す（#208 E1）
    (orm_models.PennantClubPopularity, "team__league"),
    # 年俸の契約は選手を指すので、選手を消す前に消す（#40 K1a）
    (orm_models.PennantSalaryContract, "player__stints__team__league"),
    # 手動のチケットの値段も球団を指すので、球団を消す前に消す（#208 E2）
    (orm_models.PennantTicketPrice, "team__league"),
    # 首脳陣の就任は球団を指すので、球団を消す前に消す（#210 M1）。人は就任をたどって範囲が決まるので、選手と
    # 同じく就任を消す前に id を控え、就任の後・選手の前に消す（`_staff_member_ids`。指す側＝就任を先に、
    # 元の選手を指す人（#210 M2）を選手より先に消す順を守る）
    (orm_models.PennantStaffTenure, "team__league"),
    # 編成と戦力外の指名は選手を指すので、選手を消す前に消す（行から先に）
    (orm_models.PennantClubPlanEntry, "plan__team__league"),
    (orm_models.PennantClubPlan, "team__league"),
    (orm_models.PennantReleasePlanEntry, "plan__team__league"),
    (orm_models.PennantReleasePlan, "team__league"),
    (orm_models.PennantDevelopmentPlanEntry, "plan__team__league"),
    (orm_models.PennantDevelopmentPlan, "team__league"),
    (orm_models.PennantForeignSigningPlanEntry, "plan__team__league"),
    (orm_models.PennantForeignSigningPlan, "team__league"),
    # 期中の支配下登録も選手・球団を指すので、選手・球団を消す前に消す
    (orm_models.PennantMidseasonRegistration, "team__league"),
    (orm_models.PennantPlayerRatings, "player__stints__team__league"),
    # FA 宣言も選手の在籍をたどって世界が決まるので、在籍を消す前に消す
    (orm_models.PlayerFreeAgentDeclaration, "player__stints__team__league"),
    (orm_models.PennantFixture, "home_team__league"),
    (orm_models.GameRunnerAdvance, f"plate_appearance__game__{_GAME_ROUTE}"),
    (orm_models.GameRunnerSubstitution, f"plate_appearance__game__{_GAME_ROUTE}"),
    (orm_models.GameFieldingError, f"plate_appearance__game__{_GAME_ROUTE}"),
    (orm_models.GamePlateAppearance, f"game__{_GAME_ROUTE}"),
    (orm_models.GameFieldingLine, f"game__{_GAME_ROUTE}"),
    (orm_models.GameBattingLine, f"game__{_GAME_ROUTE}"),
    (orm_models.GamePitchingLine, f"game__{_GAME_ROUTE}"),
    (orm_models.GameInningScore, f"game__{_GAME_ROUTE}"),
    (orm_models.Game, _GAME_ROUTE),
    (orm_models.Captaincy, "team__league"),
    (orm_models.PlayerStint, "team__league"),
)
# 世界を直接指すモデル（ドラフト会議）。League を通らないので `world_direct_condition` で絞る
# （道は世界を持つモデルまで）
_WORLD_DIRECT_MODELS: frozenset[type[models.Model]] = frozenset(
    {orm_models.PennantDraft, orm_models.PennantDraftSlot, orm_models.PennantDraftAction}
)


def _scope_rows_condition(model: type[models.Model], route: str, scope: WorldScope) -> Q:
    """`_SCOPE_ROWS_CHILD_FIRST` の1行の、範囲で消す行の条件。

    世界を直接指すモデルは、実データの範囲では何にも当たらない。
    """
    if model in _WORLD_DIRECT_MODELS:
        return world_direct_condition(route, scope)
    return world_condition(route, scope)


_PLAYER_DELETE_CHUNK = 500


def _staff_member_ids(scope: WorldScope) -> list[int]:
    """範囲の首脳陣の人の id（#210 M1）。人は就任をたどって範囲が決まるので、就任を消す前に控える。

    人は世界ごとに作る（世界をまたいで就任しない）ので、範囲の就任の人はすべて消してよい。数は球団 × 締めた回数まで。
    """
    return list(staff_tenures_in(scope).values_list("member_id", flat=True).distinct())


def _delete_staff_members(member_ids: list[int]) -> None:
    """控えた首脳陣の人を消す（就任を消した後・選手を消す前に呼ぶ。人は元の選手を指す。#210 M2）。

    空でもクエリを1本出す（`id IN ()` は Django がクエリごと省く）。削除のクエリ数を首脳陣の有無によらず一定にする
    （`DeletionQueryCountTest`）。
    """
    condition = Q(id__in=member_ids) if member_ids else Q(pk__isnull=True)
    orm_models.PennantStaffMember.objects.filter(condition)._raw_delete(orm_models.PennantStaffMember.objects.db)


# ワークスペースの削除で、範囲の行（`_SCOPE_ROWS_CHILD_FIRST`）と選手を消した後に消す行（子から親へ）。
# (モデル, そのモデルのワークスペースの id の列への道)。どれも件数の少ない表で、範囲で絞って `_raw_delete` で消す
# （collector を通さない）。担当と招待の担当チームの中間表は、指すチーム・招待より先に消す。
# `tests/integration/test_workspace_delete.py` が、分類表のモデル（世界を除く）と多対多の中間表がすべて、
# `_SCOPE_ROWS_CHILD_FIRST`・選手・ここのどれかに入っていることを検査する。
_WORKSPACE_ROWS_CHILD_FIRST: tuple[tuple[type[models.Model], str], ...] = (
    (orm_models.Team.managers.through, "team__league__workspace_id"),
    (orm_models.WorkspaceInvitation.teams.through, "workspaceinvitation__workspace_id"),
    (orm_models.Team, "league__workspace_id"),
    (orm_models.League, "workspace_id"),
    (orm_models.Stadium, "workspace_id"),
    (orm_models.WorkspaceInvitation, "workspace_id"),
    (orm_models.WorkspaceEditor, "workspace_id"),
    (orm_models.Workspace, "id"),
)
# 消す行を、消さない行（ほかのワークスペース・世界）が指しうる SET_NULL の参照。`_raw_delete` は on_delete を
# 働かせないので、Django の SET_NULL と同じく先に外す（管理画面の直書きなどで、ほかのワークスペースのチームが
# このワークスペースの球場を本拠地にしていることがある）。(モデル, 外す列, 指す先のワークスペースの id への道)。
# `tests/integration/test_workspace_delete.py` が、消す表を指す SET_NULL の参照がすべてここにあることを検査する。
_WORKSPACE_DETACHED_REFERENCES: tuple[tuple[type[models.Model], str, str], ...] = (
    (orm_models.Team, "home_stadium", "home_stadium__workspace_id"),
    (orm_models.PennantWorld, "managed_team", "managed_team__league__workspace_id"),
    (orm_models.PennantClubPlan, "closer", "closer__stints__team__league__workspace_id"),
)


def _workspace_deleted_models() -> list[type[models.Model]]:
    """ワークスペースの削除で消すモデル（消す順）: 範囲の行 → 首脳陣の人・選手（人が選手を指す） → ワークスペース。"""
    return [
        *(model for model, _ in _SCOPE_ROWS_CHILD_FIRST),
        orm_models.PennantStaffMember,
        orm_models.Player,
        *(model for model, _ in _WORKSPACE_ROWS_CHILD_FIRST),
    ]


def _workspace_deleted_rows(workspace_id: int) -> dict[type[models.Model], Q]:
    """消すモデルごとの、消す行の条件（そのモデルから見た `Q`）。消すときと同じ絞り方。"""
    scope = WorldScope.real(workspace_id)
    conditions: dict[type[models.Model], Q] = {
        model: _scope_rows_condition(model, route, scope) for model, route in _SCOPE_ROWS_CHILD_FIRST
    }
    conditions[orm_models.Player] = Q(pk__in=players_in(scope).values("pk"))
    conditions[orm_models.PennantStaffMember] = Q(pk__in=staff_tenures_in(scope).values("member_id"))
    conditions.update({model: Q(**{column: workspace_id}) for model, column in _WORKSPACE_ROWS_CHILD_FIRST})
    return conditions


def _workspace_incoming_references() -> list[tuple[type[models.Model], models.Field]]:
    """消すモデルを指す外部キーのうち、空にして外すもの（`_WORKSPACE_DETACHED_REFERENCES`）を除いたすべて。

    手で並べず、全アプリのモデル（多対多の中間表を含む）のメタ情報から導く（モデルや外部キーを足しても検査が漏れない）。
    消さない行がこれで消す行を指していると、`_raw_delete` の後に指す先が無くなり、コミットの外部キーの検査で落ちる。
    """
    deleted = set(_workspace_deleted_models())
    detached = {(model, column) for model, column, _ in _WORKSPACE_DETACHED_REFERENCES}
    return [
        (model, field)
        for model in apps.get_models(include_auto_created=True)
        for field in model._meta.concrete_fields
        if field.is_relation and field.related_model in deleted and (model, field.name) not in detached
    ]


def _model_label(model: type[models.Model]) -> str:
    """利用者に見せるモデルの名前。多対多の中間表は、それを持つモデルの名前（「チーム」「ワークスペースへの招待」）。"""
    owner = model._meta.auto_created
    return str((owner if isinstance(owner, type) else model)._meta.verbose_name)


def _row_id_column(model: type[models.Model]) -> str:
    """利用者に見せる行の id の列。多対多の中間表は、それを持つモデルの行の id（管理画面でその行を開けるように）。"""
    owner = model._meta.auto_created
    if isinstance(owner, type):
        for field in model._meta.concrete_fields:
            if field.is_relation and field.related_model is owner:
                return field.attname
    return "pk"


def _outside_reference_blocker(workspace_id: int) -> str | None:
    """消さない行（ほかのワークスペースとその世界の行）が、消す行を指していれば、消せない理由。

    参照の種類ごとに1本（行数によらない）。空にして外す参照（本拠地・受け持つ球団・編成の抑え）は見ない
    （2026-10-25 ユーザー決定: 空にできる参照は空にして消し、空にできない参照は消す前に拒む）。
    """
    conditions = _workspace_deleted_rows(workspace_id)
    for model, field in _workspace_incoming_references():
        target = field.related_model
        assert isinstance(target, type)
        rows = model._default_manager.filter(
            **{f"{field.attname}__in": target._default_manager.filter(conditions[target]).values("pk")}
        )
        if model in conditions:
            rows = rows.exclude(conditions[model])
        found = rows.values_list(_row_id_column(model), flat=True).first()
        if found is not None:
            return (
                f"ほかのワークスペースの{_model_label(model)}（id={found}）がこのワークスペースの"
                f"{_model_label(target)}を指しているため削除できません。運営者に連絡してください。"
            )
    return None


_RATING_COLUMNS = {
    BatterRatings: tuple(BatterRatings.LABELS),
    PitcherRatings: tuple(PitcherRatings.LABELS),
}
_RATINGS_CHUNK = 500
_FIXTURE_CHUNK = 500


class DjangoRatingsRepository:
    """RatingsRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    能力はペナント専用で、実データの範囲には書けない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    @transaction.atomic
    def add_all(self, ratings: Sequence[PlayerRatings]) -> None:
        if self._scope.is_real:
            raise InvalidWorld("能力はペナントの世界にだけ保存できます。")
        player_ids = {item.player_id for item in ratings}
        positions = dict(players_in(self._scope).filter(id__in=player_ids).values_list("id", "position"))
        if missing := sorted(player_ids - positions.keys()):
            raise PlayerNotFound(f"この世界に居ない選手の能力は保存できません（id={missing[0]}）。")
        for item in ratings:
            # 登録位置が投手の選手に投手の能力、それ以外に野手の能力。取り違えると、行はチェック制約を
            # 通ってしまい（どちらの組も埋まっていれば通る）、シミュレーションで別の項目として読まれる
            if Position.from_label(positions[item.player_id]).is_pitcher != item.is_pitcher:
                kind = "投手" if item.is_pitcher else "野手"
                raise InvalidRatings(f"登録位置と能力の種類が合いません（選手 id={item.player_id} に{kind}の能力）。")
        keys = [(item.player_id, item.year) for item in ratings]
        if len(set(keys)) != len(keys):
            raise InvalidRatings("同じ選手・同じ年の能力が重複しています。")
        years = {item.year for item in ratings}
        if saved := ratings_in(self._scope).filter(player_id__in=player_ids, year__in=years).first():
            raise InvalidRatings(f"すでに能力があります（選手 id={saved.player_id}・{saved.year}年）。")
        orm_models.PennantPlayerRatings.objects.bulk_create(
            [self._to_row(item) for item in ratings], batch_size=_RATINGS_CHUNK
        )

    def find_by_year(self, year: int) -> list[PlayerRatings]:
        rows = ratings_in(self._scope).filter(year=year).order_by("player_id")
        return [self._to_domain(row) for row in rows]

    def find_by_player(self, player_id: int) -> list[PlayerRatings]:
        rows = ratings_in(self._scope).filter(player_id=player_id).order_by("year")
        return [self._to_domain(row) for row in rows]

    def find_by_players(self, player_ids: Sequence[int], year: int) -> list[PlayerRatings]:
        rows = ratings_in(self._scope).filter(player_id__in=list(player_ids), year=year).order_by("player_id")
        return [self._to_domain(row) for row in rows]

    @staticmethod
    def _to_row(item: PlayerRatings) -> orm_models.PennantPlayerRatings:
        values = {name: getattr(item.ratings, name) for name in _RATING_COLUMNS[type(item.ratings)]}
        return orm_models.PennantPlayerRatings(
            player_id=item.player_id,
            year=item.year,
            growth=item.ratings.growth.value,
            potential=None if item.ratings.potential is None else item.ratings.potential.value,
            **values,
        )

    @staticmethod
    def _to_domain(row: orm_models.PennantPlayerRatings) -> PlayerRatings:
        growth = GrowthType(row.growth)
        potential = None if row.potential is None else Potential(row.potential)
        ratings: BatterRatings | PitcherRatings
        if row.contact is not None:
            ratings = BatterRatings(
                **{name: getattr(row, name) for name in BatterRatings.LABELS}, growth=growth, potential=potential
            )
        else:
            ratings = PitcherRatings(
                **{name: getattr(row, name) for name in PitcherRatings.LABELS}, growth=growth, potential=potential
            )
        return PlayerRatings(player_id=row.player_id, year=row.year, ratings=ratings)


class DjangoFixtureRepository:
    """FixtureRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    日程はペナント専用で、実データの範囲には書けない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    @transaction.atomic
    def add_all(self, fixtures: Sequence[Fixture]) -> None:
        if self._scope.is_real:
            raise InvalidWorld("日程はペナントの世界にだけ保存できます。")
        team_ids = {team_id for f in fixtures for team_id in (f.home_team_id, f.visitor_team_id)}
        if teams_in(self._scope).filter(id__in=team_ids).count() != len(team_ids):
            raise TeamNotFound("日程の球団がこの世界に見つかりません。")
        keys = {self._key(f) for f in fixtures}
        if len(keys) != len(fixtures):
            raise InvalidSchedule("同じ日の同じ対戦が重複しています。")
        saved = fixtures_in(self._scope).filter(date__in={f.date for f in fixtures})
        if any(
            (day, home, visitor) in keys
            for day, home, visitor in saved.values_list("date", "home_team_id", "visitor_team_id")
        ):
            raise InvalidSchedule("同じ日の同じ対戦がすでに保存されています。")
        orm_models.PennantFixture.objects.bulk_create(
            [
                orm_models.PennantFixture(date=f.date, home_team_id=f.home_team_id, visitor_team_id=f.visitor_team_id)
                for f in fixtures
            ],
            batch_size=_FIXTURE_CHUNK,
        )

    def find_all(self) -> list[Fixture]:
        rows = (
            fixtures_in(self._scope)
            .order_by("date", "home_team_id")
            .values_list("date", "home_team_id", "visitor_team_id")
        )
        return [Fixture(date=day, home_team_id=home, visitor_team_id=visitor) for day, home, visitor in rows]

    def first_date(self, team_id: int | None = None) -> date | None:
        fixtures = fixtures_in(self._scope)
        if team_id is not None:
            fixtures = fixtures.filter(Q(home_team_id=team_id) | Q(visitor_team_id=team_id))
        return fixtures.aggregate(first=Min("date"))["first"]

    @transaction.atomic
    def remove(self, fixtures: Sequence[Fixture]) -> None:
        by_date: dict[date, list[Fixture]] = {}
        for fixture in fixtures:
            by_date.setdefault(fixture.date, []).append(fixture)
        removed = 0
        for day, items in by_date.items():
            # 1日に組まれる試合は多くても数十なので、式が大きくなりすぎない
            condition = Q()
            for fixture in items:
                condition |= Q(home_team_id=fixture.home_team_id, visitor_team_id=fixture.visitor_team_id)
            deleted, _ = fixtures_in(self._scope).filter(date=day).filter(condition).delete()
            removed += deleted
        if removed != len(fixtures):
            # 例外で、この呼び出しの削除はすべて取り消される
            raise InvalidSchedule("すでに消化された対戦が含まれています。")

    @staticmethod
    def _key(fixture: Fixture) -> tuple[date, int, int]:
        return (fixture.date, fixture.home_team_id, fixture.visitor_team_id)


class DjangoClubPlanRepository:
    """ClubPlanRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    編成はペナント専用で、実データの範囲には書けない。他の世界の球団の編成は、読めも書けもしない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_all(self) -> list[ClubPlan]:
        rows = club_plans_in(self._scope).prefetch_related("entries").order_by("team_id")
        return [self._to_domain(row) for row in rows]

    def find_by_team(self, team_id: int) -> ClubPlan:
        if not teams_in(self._scope).filter(id=team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={team_id}）。")
        row = club_plans_in(self._scope).prefetch_related("entries").filter(team_id=team_id).first()
        return ClubPlan(team_id=team_id) if row is None else self._to_domain(row)

    @transaction.atomic
    def save(self, plan: ClubPlan) -> ClubPlan:
        if self._scope.is_real:
            raise InvalidWorld("編成はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=plan.team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={plan.team_id}）。")
        player_ids = {c.player_id for c in plan.lineup or ()}
        player_ids |= set(plan.active_ids or ()) | set(plan.rotation or ())
        if plan.closer_id is not None:
            player_ids.add(plan.closer_id)
        known = set(players_in(self._scope).filter(id__in=player_ids).values_list("id", flat=True))
        if missing := sorted(player_ids - known):
            raise PlayerNotFound(f"この世界に居ない選手は編成に入れられません（id={missing[0]}）。")

        if plan.is_empty:
            club_plans_in(self._scope).filter(team_id=plan.team_id).delete()
            return plan
        row, _ = orm_models.PennantClubPlan.objects.update_or_create(  # type: ignore[misc]
            team_id=plan.team_id, defaults={"closer_id": plan.closer_id}
        )
        row.entries.all().delete()
        entries = orm_models.PennantClubPlanEntry
        rows = [
            entries(plan=row, section=entries.ACTIVE, order=order, player_id=player_id)
            for order, player_id in enumerate(plan.active_ids or (), start=1)
        ]
        rows += [
            entries(
                plan=row,
                section=entries.LINEUP,
                order=order,
                player_id=choice.player_id,
                fielding_position=choice.position.value,
            )
            for order, choice in enumerate(plan.lineup or (), start=1)
        ]
        rows += [
            entries(plan=row, section=entries.ROTATION, order=order, player_id=player_id)
            for order, player_id in enumerate(plan.rotation or (), start=1)
        ]
        entries.objects.bulk_create(rows)
        return plan

    @staticmethod
    def _to_domain(row: orm_models.PennantClubPlan) -> ClubPlan:
        entries = sorted(row.entries.all(), key=lambda e: (e.section, e.order))
        section = orm_models.PennantClubPlanEntry
        active = tuple(e.player_id for e in entries if e.section == section.ACTIVE)
        lineup = tuple(
            LineupChoice(e.player_id, FieldingPosition(e.fielding_position))
            for e in entries
            if e.section == section.LINEUP
        )
        rotation = tuple(e.player_id for e in entries if e.section == section.ROTATION)
        # 区画の行が1つも無ければ自動
        return ClubPlan(
            team_id=row.team_id,
            active_ids=active or None,
            lineup=lineup or None,
            rotation=rotation or None,
            closer_id=row.closer_id,
        )


class DjangoReleasePlanRepository:
    """ReleasePlanRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    戦力外の指名はペナント専用で、実データの範囲には書けない。他の世界の球団の指名は、読めも書けもしない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_team(self, team_id: int) -> ReleasePlan | None:
        if not teams_in(self._scope).filter(id=team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={team_id}）。")
        row = release_plans_in(self._scope).prefetch_related("entries").filter(team_id=team_id).first()
        if row is None:
            return None
        return ReleasePlan(
            team_id=row.team_id, year=row.year, player_ids=frozenset(entry.player_id for entry in row.entries.all())
        )

    @transaction.atomic
    def save(self, plan: ReleasePlan) -> ReleasePlan:
        if self._scope.is_real:
            raise InvalidWorld("戦力外の指名はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=plan.team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={plan.team_id}）。")
        if plan.player_ids is None:
            release_plans_in(self._scope).filter(team_id=plan.team_id).delete()
            return plan
        known = set(players_in(self._scope).filter(id__in=plan.player_ids).values_list("id", flat=True))
        if missing := sorted(plan.player_ids - known):
            raise PlayerNotFound(f"この世界に居ない選手は戦力外に指名できません（id={missing[0]}）。")
        row, _ = orm_models.PennantReleasePlan.objects.update_or_create(  # type: ignore[misc]
            team_id=plan.team_id, defaults={"year": plan.year}
        )
        row.entries.all().delete()
        entries = orm_models.PennantReleasePlanEntry
        entries.objects.bulk_create([entries(plan=row, player_id=player_id) for player_id in sorted(plan.player_ids)])
        return plan

    def delete_all(self) -> None:
        # 行は外部キーの CASCADE で消える（1世界に高々球団の数だけなので、collector に任せてよい）
        release_plans_in(self._scope).delete()


class DjangoDevelopmentPlanRepository:
    """DevelopmentPlanRepository の Django ORM 実装（#170 P2）。範囲（`WorldScope`）を必須で受け取る。

    育成の指名はペナント専用で、実データの範囲には書けない。他の世界の球団の指名は、読めも書けもしない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_team(self, team_id: int) -> DevelopmentPlan | None:
        if not teams_in(self._scope).filter(id=team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={team_id}）。")
        row = development_plans_in(self._scope).prefetch_related("entries").filter(team_id=team_id).first()
        if row is None:
            return None
        return DevelopmentPlan(
            team_id=row.team_id,
            year=row.year,
            decisions={entry.player_id: DevelopmentDecision(entry.decision) for entry in row.entries.all()},
        )

    @transaction.atomic
    def save(self, plan: DevelopmentPlan) -> DevelopmentPlan:
        if self._scope.is_real:
            raise InvalidWorld("育成の指名はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=plan.team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={plan.team_id}）。")
        if plan.decisions is None:
            development_plans_in(self._scope).filter(team_id=plan.team_id).delete()
            return plan
        known = set(players_in(self._scope).filter(id__in=plan.decisions).values_list("id", flat=True))
        if missing := sorted(set(plan.decisions) - known):
            raise PlayerNotFound(f"この世界に居ない選手は育成の指名に入れられません（id={missing[0]}）。")
        row, _ = orm_models.PennantDevelopmentPlan.objects.update_or_create(  # type: ignore[misc]
            team_id=plan.team_id, defaults={"year": plan.year}
        )
        row.entries.all().delete()
        entries = orm_models.PennantDevelopmentPlanEntry
        entries.objects.bulk_create(
            [
                entries(plan=row, player_id=player_id, decision=decision.value)
                for player_id, decision in sorted(plan.decisions.items())
            ]
        )
        return plan

    def delete_all(self) -> None:
        # 行は外部キーの CASCADE で消える（1世界に高々球団の数だけなので、collector に任せてよい）
        development_plans_in(self._scope).delete()


class DjangoForeignSigningPlanRepository:
    """ForeignSigningPlanRepository の Django ORM 実装（#169 F2）。範囲（`WorldScope`）を必須で受け取る。

    外国人の指名はペナント専用で、実データの範囲には書けない。他の世界の球団の指名は、読めも書けもしない。
    行は候補の添字だけを持ち、鍵は締める年から作り直す（`offseason_key`）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_team(self, team_id: int) -> ForeignSigningPlan | None:
        if not teams_in(self._scope).filter(id=team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={team_id}）。")
        row = foreign_signing_plans_in(self._scope).prefetch_related("entries").filter(team_id=team_id).first()
        if row is None:
            return None
        return ForeignSigningPlan(
            team_id=row.team_id,
            year=row.year,
            keys=frozenset(offseason_key(row.year, entry.candidate_index) for entry in row.entries.all()),
        )

    @transaction.atomic
    def save(self, plan: ForeignSigningPlan) -> ForeignSigningPlan:
        if self._scope.is_real:
            raise InvalidWorld("外国人の指名はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=plan.team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={plan.team_id}）。")
        if plan.keys is None:
            foreign_signing_plans_in(self._scope).filter(team_id=plan.team_id).delete()
            return plan
        row, _ = orm_models.PennantForeignSigningPlan.objects.update_or_create(  # type: ignore[misc]
            team_id=plan.team_id, defaults={"year": plan.year}
        )
        row.entries.all().delete()
        entries = orm_models.PennantForeignSigningPlanEntry
        entries.objects.bulk_create([entries(plan=row, candidate_index=index) for index in sorted(plan.indices)])
        return plan

    def delete_all(self) -> None:
        # 行は外部キーの CASCADE で消える（1世界に高々球団の数だけなので、collector に任せてよい）
        foreign_signing_plans_in(self._scope).delete()


class DjangoMidseasonRegistrationRepository:
    """MidseasonRegistrationRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    期中の支配下登録はペナント専用で、実データの範囲には書けない。他の世界の球団の登録は、読めも書けもしない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def add(self, registration: MidseasonRegistration) -> None:
        if self._scope.is_real:
            raise InvalidWorld("期中の支配下登録はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=registration.team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={registration.team_id}）。")
        stint = (
            stints_in(self._scope)
            .filter(team_id=registration.team_id, player_id=registration.player_id, to_year__isnull=True)
            .values("promoted_year", "from_year", "acquired_via")
            .first()
        )
        if stint is None:
            raise PlayerNotFound(f"この球団に在籍していない選手は登録できません（id={registration.player_id}）。")
        # 同じ事実（昇格の年・獲得した年）が在籍と登録日の2か所にあるので、書く前に照合する
        ensure_registration_matches_stint(
            registration,
            promoted_year=stint["promoted_year"],
            from_year=stint["from_year"],
            acquired_via=AcquisitionRoute.from_label(stint["acquired_via"]) if stint["acquired_via"] else None,
        )
        orm_models.PennantMidseasonRegistration.objects.create(
            team_id=registration.team_id,
            player_id=registration.player_id,
            registered_on=registration.registered_on,
            kind=registration.kind.value,
        )

    def find_by_team(self, team_id: int) -> list[MidseasonRegistration]:
        if not teams_in(self._scope).filter(id=team_id).exists():
            raise TeamNotFound(f"球団が見つかりません（id={team_id}）。")
        rows = midseason_registrations_in(self._scope).filter(team_id=team_id).order_by("registered_on", "player_id")
        return [
            MidseasonRegistration(
                team_id=row.team_id,
                player_id=row.player_id,
                registered_on=row.registered_on,
                kind=RegistrationKind(row.kind),
            )
            for row in rows
        ]

    def find_in_year(self, year: int) -> list[MidseasonRegistration]:
        rows = (
            midseason_registrations_in(self._scope)
            .filter(registered_on__year=year)
            .order_by("team_id", "registered_on", "player_id")
            .values_list("team_id", "player_id", "registered_on", "kind")
        )
        return [
            MidseasonRegistration(
                team_id=team_id, player_id=player_id, registered_on=registered_on, kind=RegistrationKind(kind)
            )
            for team_id, player_id, registered_on, kind in rows
        ]


class DjangoAwardRepository:
    """AwardRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    表彰はペナント専用で、実データの範囲には書けない。他の世界の表彰は、読めも書けもしない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    @transaction.atomic
    def add_all(self, awards: Sequence[Award]) -> None:
        if self._scope.is_real:
            raise InvalidWorld("表彰はペナントの世界にだけ保存できます。")
        if not awards:
            return
        self._ensure_in_scope(awards)
        keys = [(a.league_id, a.year, a.title, a.player_id) for a in awards]
        if len(set(keys)) != len(keys):
            raise InvalidAward("同じ表彰が重複しています。")
        years = {award.year for award in awards}
        if recorded := sorted(years & self.recorded_years()):
            raise InvalidAward(f"{recorded[0]}年の表彰は既に記録しています。")
        orm_models.PennantAward.objects.bulk_create(
            [
                orm_models.PennantAward(
                    league_id=award.league_id,
                    year=award.year,
                    title=award.title.value,
                    player_id=award.player_id,
                    team_id=award.team_id,
                    value=award.value,
                )
                for award in awards
            ]
        )

    def recorded_years(self) -> frozenset[int]:
        return frozenset(awards_in(self._scope).values_list("year", flat=True).distinct())

    def count_by_player(self) -> dict[int, int]:
        rows = awards_in(self._scope).values("player_id").annotate(count=Count("id")).order_by()
        return {row["player_id"]: row["count"] for row in rows}

    def count_by_player_through(self, year: int) -> dict[int, int]:
        rows = awards_in(self._scope).filter(year__lte=year).values("player_id").annotate(count=Count("id")).order_by()
        return {row["player_id"]: row["count"] for row in rows}

    def _ensure_in_scope(self, awards: Sequence[Award]) -> None:
        """範囲の外のリーグ・球団・選手を指す表彰は書かない（球団はリーグとの組も確かめる）。"""
        league_ids = {award.league_id for award in awards}
        if missing := sorted(
            league_ids - set(leagues_in(self._scope).filter(id__in=league_ids).values_list("id", flat=True))
        ):
            raise InvalidAward(f"この世界に無いリーグの表彰は保存できません（id={missing[0]}）。")
        team_ids = {award.team_id for award in awards}
        league_of = dict(teams_in(self._scope).filter(id__in=team_ids).values_list("id", "league_id"))
        if wrong := sorted(a.team_id for a in awards if league_of.get(a.team_id) != a.league_id):
            raise InvalidAward(f"この世界のそのリーグに無い球団の表彰は保存できません（id={wrong[0]}）。")
        player_ids = {award.player_id for award in awards}
        known = set(players_in(self._scope).filter(id__in=player_ids).values_list("id", flat=True))
        if missing := sorted(player_ids - known):
            raise InvalidAward(f"この世界に居ない選手の表彰は保存できません（id={missing[0]}）。")


class DjangoChampionshipRepository:
    """ChampionshipRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    日本一の記録はペナント専用で、実データの範囲には書けない。他の世界の記録は、読めも書けもしない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    @transaction.atomic
    def add(self, championship: Championship) -> None:
        if self._scope.is_real:
            raise InvalidWorld("日本一の記録はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=championship.team_id).exists():
            raise InvalidChampionship(f"この世界に無い球団の日本一は保存できません（id={championship.team_id}）。")
        # 1世界1年に1つ（世界は球団のリーグで決まるので、DB の一意制約では言えない）
        if championships_in(self._scope).filter(year=championship.year).exists():
            raise InvalidChampionship(f"{championship.year}年の日本一は既に記録しています。")
        orm_models.PennantChampionship.objects.create(team_id=championship.team_id, year=championship.year)


class DjangoPopularityRepository:
    """PopularityRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る（#208 E1）。

    人気はペナント専用で、実データの範囲には書けない。他の世界の人気は、読めも書けもしない。
    1年ぶんは球団の数（8リーグで48行）なので、1回の `bulk_create` で書く。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_year(self, year: int) -> list[ClubPopularity]:
        return [
            self._to_domain(team_id, row_year, value)
            for team_id, row_year, value in popularities_in(self._scope)
            .filter(year=year)
            .order_by("team_id")
            .values_list("team_id", "year", "value")
        ]

    def find_by_team(self, team_id: int) -> list[ClubPopularity]:
        return [
            self._to_domain(row_team, year, value)
            for row_team, year, value in popularities_in(self._scope)
            .filter(team_id=team_id)
            .order_by("year")
            .values_list("team_id", "year", "value")
        ]

    @transaction.atomic
    def add_all(self, popularities: Sequence[ClubPopularity]) -> None:
        if not popularities:
            return
        if self._scope.is_real:
            raise InvalidWorld("球団の人気はペナントの世界にだけ保存できます。")
        keys = [(item.team_id, item.year) for item in popularities]
        if len(set(keys)) != len(keys):
            raise InvalidPopularity("同じ球団・年の人気を2回は保存できません。")
        team_ids = {item.team_id for item in popularities}
        known = set(teams_in(self._scope).filter(id__in=team_ids).values_list("id", flat=True))
        if missing := sorted(team_ids - known):
            raise InvalidPopularity(f"この世界に無い球団の人気は保存できません（id={missing[0]}）。")
        if closed := closed_years(self._scope, {item.year for item in popularities}):
            raise AlreadyClosed(
                f"{closed[0]}年のシーズンは既に締めているので、その年の人気は書けません。", year=closed[0]
            )
        years = {item.year for item in popularities}
        existing = set(
            popularities_in(self._scope).filter(year__in=years, team_id__in=team_ids).values_list("team_id", "year")
        )
        if duplicated := sorted(existing & set(keys)):
            team_id, year = duplicated[0]
            raise InvalidPopularity(f"{year}年の人気は既に保存しています（球団 id={team_id}）。")
        orm_models.PennantClubPopularity.objects.bulk_create(
            [
                orm_models.PennantClubPopularity(team_id=item.team_id, year=item.year, value=item.popularity.value)
                for item in popularities
            ]
        )

    @staticmethod
    def _to_domain(team_id: int, year: int, value: int) -> ClubPopularity:
        return ClubPopularity(team_id=team_id, year=year, popularity=Popularity(value))


class DjangoSalaryContractRepository:
    """SalaryContractRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る（#40 K1a）。

    年俸の契約はペナント専用で、実データの範囲には書けない。他の世界の契約は、読めも書けもしない。
    1年ぶんは世界の選手の数（8リーグで約4,000行）なので、`bulk_create` で書く。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_year(self, year: int) -> list[SalaryContract]:
        rows = (
            salary_contracts_in(self._scope)
            .filter(first_year__lte=year, last_year__gte=year)
            .order_by("player_id")
            .values_list("player_id", "first_year", "last_year", "salary", "holdout")
        )
        return [self._to_domain(*row) for row in rows]

    def for_players(self, player_ids: Collection[int]) -> list[SalaryContract]:
        wanted = set(player_ids)
        if not wanted:
            return []
        rows = (
            salary_contracts_in(self._scope)
            .filter(player_id__in=wanted)
            .order_by("player_id", "first_year")
            .values_list("player_id", "first_year", "last_year", "salary", "holdout")
        )
        return [self._to_domain(*row) for row in rows]

    @transaction.atomic
    def add_all(self, contracts: Sequence[SalaryContract]) -> None:
        if not contracts:
            return
        if self._scope.is_real:
            raise InvalidWorld("年俸の契約はペナントの世界にだけ保存できます。")
        player_ids = {item.player_id for item in contracts}
        known = set(players_in(self._scope).filter(id__in=player_ids).values_list("id", flat=True))
        if missing := sorted(player_ids - known):
            raise PlayerNotFound(f"この世界に居ない選手の年俸の契約は保存できません（id={missing[0]}）。")
        years = {year for item in contracts for year in range(item.first_year, item.last_year + 1)}
        if closed := closed_years(self._scope, years):
            raise AlreadyClosed(
                f"{closed[0]}年のシーズンは既に締めているので、その年の年俸の契約は書けません。", year=closed[0]
            )
        # 渡した契約どうしと、保存済みの契約との重なりを1回で確かめる（同じ選手の期間は重ならない）。保存済みは
        # 渡した期間にかかりうる行だけ読む（締める処理の翌年の契約なら、締める年までの行は読まない）
        saved = (
            salary_contracts_in(self._scope)
            .filter(player_id__in=player_ids, first_year__lte=max(years), last_year__gte=min(years))
            .values_list("player_id", "first_year", "last_year", "salary", "holdout")
        )
        ensure_no_overlap([*(self._to_domain(*row) for row in saved), *contracts])
        orm_models.PennantSalaryContract.objects.bulk_create(
            [
                orm_models.PennantSalaryContract(
                    player_id=item.player_id,
                    first_year=item.first_year,
                    last_year=item.last_year,
                    salary=item.salary.yen,
                    holdout=item.holdout,
                )
                for item in contracts
            ],
            batch_size=_RATINGS_CHUNK,
        )

    @staticmethod
    def _to_domain(player_id: int, first_year: int, last_year: int, salary: int, holdout: bool) -> SalaryContract:
        return SalaryContract(
            player_id=player_id, first_year=first_year, last_year=last_year, salary=Salary(salary), holdout=holdout
        )


class DjangoTicketPriceRepository:
    """TicketPriceRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る（#208 E2）。

    手動のチケットの値段はペナント専用で、実データの範囲には書けない。他の世界の値段は、読めも書けもしない。
    書く前に、締めた年（`closed_years`）と開幕した年（その年の試合がある。domain の `ticket_price_change_blocker`）を
    トランザクションの中で確かめる。進める処理は書き出すときに手動の値段を読み直す（`PennantSeasonService._flush`）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_by_year(self, year: int) -> list[ClubTicketPrice]:
        return [
            self._to_domain(team_id, row_year, price)
            for team_id, row_year, price in ticket_prices_in(self._scope)
            .filter(year=year)
            .order_by("team_id")
            .values_list("team_id", "year", "price")
        ]

    def find_by_team(self, team_id: int) -> list[ClubTicketPrice]:
        return [
            self._to_domain(row_team, year, price)
            for row_team, year, price in ticket_prices_in(self._scope)
            .filter(team_id=team_id)
            .order_by("year")
            .values_list("team_id", "year", "price")
        ]

    @transaction.atomic
    def save(self, price: ClubTicketPrice) -> None:
        self._ensure_writable(price.team_id, price.year)
        orm_models.PennantTicketPrice.objects.update_or_create(
            team_id=price.team_id, year=price.year, defaults={"price": price.price.value}
        )

    @transaction.atomic
    def delete(self, team_id: int, year: int) -> None:
        self._ensure_writable(team_id, year)
        ticket_prices_in(self._scope).filter(team_id=team_id, year=year).delete()

    def _ensure_writable(self, team_id: int, year: int) -> None:
        if self._scope.is_real:
            raise InvalidWorld("チケットの値段はペナントの世界にだけ保存できます。")
        if not teams_in(self._scope).filter(id=team_id).exists():
            raise InvalidTicketPrice(f"この世界に無い球団の値段は保存できません（id={team_id}）。")
        if closed_years(self._scope, [year]):
            raise AlreadyClosed(f"{year}年のシーズンは既に締めているので、その年の値段は変えられません。", year=year)
        last_played_on = (
            games_in(self._scope, stages=StageFilter.ALL_STAGES)
            .filter(year__gte=year)
            .aggregate(last=Max("played_on"))["last"]
        )
        if blocker := ticket_price_change_blocker(year=year, last_played_on=last_played_on):
            raise TicketPriceLocked(blocker)

    @staticmethod
    def _to_domain(team_id: int, year: int, price: str) -> ClubTicketPrice:
        return ClubTicketPrice(team_id=team_id, year=year, price=TicketPrice(price))


class DjangoStaffRepository:
    """StaffRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る（#210 M1）。

    首脳陣はペナント専用で、実データの範囲には書けない。他の世界の首脳陣は、読めも書けもしない。
    1世界の就任は多くても球団の数 × 締めた回数なので、検査は世界の就任を全部読んで domain の関数に渡す。
    元選手から就いた人（#210 M2）は名前・よみ・生年月日を選手から読み（`staff_member_of`）、書くときは写さない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find_serving(self, year: int) -> list[StaffAssignment]:
        rows = (
            staff_tenures_in(self._scope)
            .filter(Q(last_year__isnull=True) | Q(last_year__gte=year), first_year__lte=year)
            .select_related("member__player")
            .order_by("team_id", "role")
        )
        return [StaffAssignment(member=staff_member_of(row.member), tenure=self._tenure(row)) for row in rows]

    def find_history(self) -> list[StaffAssignment]:
        rows = staff_tenures_in(self._scope).select_related("member__player").order_by("team_id", "first_year", "id")
        return [StaffAssignment(member=staff_member_of(row.member), tenure=self._tenure(row)) for row in rows]

    @transaction.atomic
    def apply(self, *, departures: Sequence[StaffTenure], appointments: Sequence[Appointment]) -> None:
        if not departures and not appointments:
            return
        if self._scope.is_real:
            raise InvalidWorld("首脳陣はペナントの世界にだけ保存できます。")
        team_ids = {item.team_id for item in departures} | {item.team_id for item in appointments}
        known = set(teams_in(self._scope).filter(id__in=team_ids).values_list("id", flat=True))
        if missing := sorted(team_ids - known):
            raise InvalidStaffTenure(f"この世界に無い球団の首脳陣は保存できません（id={missing[0]}）。")
        years = {item.last_year for item in departures if item.last_year is not None}
        years |= {item.first_year for item in appointments}
        if closed := closed_years(self._scope, years):
            raise AlreadyClosed(
                f"{closed[0]}年のシーズンは既に締めているので、その年の首脳陣は書き換えられません。", year=closed[0]
            )

        rows = {row.id: row for row in staff_tenures_in(self._scope)}
        current = {row_id: self._tenure(row) for row_id, row in rows.items()}
        closing: dict[int, StaffTenure] = {}
        for departed in departures:
            if departed.last_year is None or departed.left_via is None:
                raise InvalidStaffTenure("閉じる就任には最終年と退いた理由が要ります。")
            row_id = next(
                (
                    row_id
                    for row_id, tenure in current.items()
                    if tenure.is_current
                    and (tenure.member_id, tenure.team_id, tenure.role, tenure.first_year)
                    == (departed.member_id, departed.team_id, departed.role, departed.first_year)
                ),
                None,
            )
            if row_id is None:
                raise InvalidStaffTenure(f"閉じる就任が見つかりません（球団 id={departed.team_id}）。")
            current[row_id] = departed
            closing[row_id] = departed
        self._ensure_appointable(appointments, {tenure.member_id for tenure in current.values()})
        # 新しい人はまだ id を持たないので、検査では重ならない仮の id（負の数）で就任を並べる。再就任は人の id のまま
        pending = [
            appointment.tenure(appointment.member.id if appointment.member.id is not None else -index)
            for index, appointment in enumerate(appointments, start=1)
        ]
        ensure_valid_tenures([*current.values(), *pending])

        for row_id, departed in closing.items():
            row = rows[row_id]
            row.last_year = departed.last_year
            row.left_via = departed.left_via.value if departed.left_via is not None else None
            row.save(update_fields=["last_year", "left_via"])
        newcomers = [appointment for appointment in appointments if appointment.member.id is None]
        created = iter(
            orm_models.PennantStaffMember.objects.bulk_create(
                [self._member_row(appointment.member) for appointment in newcomers]
            )
        )
        orm_models.PennantStaffTenure.objects.bulk_create(
            [
                orm_models.PennantStaffTenure(
                    member_id=appointment.member.id if appointment.member.id is not None else next(created).id,
                    team_id=appointment.team_id,
                    role=appointment.role.value,
                    first_year=appointment.first_year,
                )
                for appointment in appointments
            ]
        )

    def _ensure_appointable(self, appointments: Sequence[Appointment], world_members: set[int]) -> None:
        """就ける人が、この世界の人（再就任）か、この世界の選手でまだ首脳陣でない人（元選手）かを確かめる。"""
        if outsiders := sorted(
            {a.member.id for a in appointments if a.member.id is not None and a.member.id not in world_members}
        ):
            raise InvalidStaffTenure(f"この世界に無い人は就けられません（id={outsiders[0]}）。")
        player_ids = [a.member.player_id for a in appointments if a.member.id is None and a.member.player_id]
        if len(player_ids) != len(set(player_ids)):
            raise InvalidStaffTenure("同じ選手から2人の首脳陣は作れません。")
        if not player_ids:
            return
        known = set(players_in(self._scope).filter(id__in=player_ids).values_list("id", flat=True))
        if missing := sorted(set(player_ids) - known):
            raise InvalidStaffTenure(f"この世界に無い選手は首脳陣にできません（id={missing[0]}）。")
        # 選手と首脳陣は兼ねない（候補の条件は domain の `eligible_former_player`。ここは書き手を問わず止める最後の砦）
        active = stints_in(self._scope).filter(player_id__in=player_ids, to_year__isnull=True)
        if playing := sorted(set(active.values_list("player_id", flat=True))):
            raise InvalidStaffTenure(f"現役の選手は首脳陣にできません（id={playing[0]}）。")
        staffed = orm_models.PennantStaffMember.objects.filter(player_id__in=player_ids).values_list(
            "player_id", flat=True
        )
        if taken := sorted(player_id for player_id in staffed if player_id is not None):
            raise InvalidStaffTenure(f"既に首脳陣になった選手です（id={taken[0]}）。")

    @staticmethod
    def _member_row(member: StaffMember) -> orm_models.PennantStaffMember:
        style = member.style
        # 元選手は選手を指すだけで、名前・よみ・生年月日は写さない（CHECK がどちらか一方を求める）
        is_player = member.player_id is not None
        return orm_models.PennantStaffMember(
            name=None if is_player else member.name,
            name_kana=None if is_player else member.name_kana,
            birth_date=None if is_player else member.birth_date,
            player_id=member.player_id,
            starter_leash=int(style.starter_leash),
            pinch_hitting=int(style.pinch_hitting),
            base_stealing=int(style.base_stealing),
            bunting=int(style.bunting),
        )

    @staticmethod
    def _tenure(row: orm_models.PennantStaffTenure) -> StaffTenure:
        return StaffTenure(
            member_id=row.member_id,
            team_id=row.team_id,
            role=StaffRole(row.role),
            first_year=row.first_year,
            last_year=row.last_year,
            left_via=StaffDeparture(row.left_via) if row.left_via else None,
        )


def staff_identity_of(row: orm_models.PennantStaffMember) -> tuple[str, str, date]:
    """首脳陣の人の名前・よみ・生年月日。元選手は選手から読む（`select_related("player")` で読んだ行を渡す）。"""
    if row.player_id is not None:
        player = row.player
        assert player is not None and player.birth_date is not None, "元選手の首脳陣には生年月日のある選手がいる"
        return player.name, player.name_kana, player.birth_date
    assert row.name is not None and row.name_kana is not None and row.birth_date is not None, "架空の人は名前を持つ"
    return row.name, row.name_kana, row.birth_date


def staff_style_of(row: orm_models.PennantStaffMember) -> ManagerStyle:
    return ManagerStyle(
        starter_leash=TacticLevel(row.starter_leash),
        pinch_hitting=TacticLevel(row.pinch_hitting),
        base_stealing=TacticLevel(row.base_stealing),
        bunting=TacticLevel(row.bunting),
    )


def staff_member_of(row: orm_models.PennantStaffMember) -> StaffMember:
    name, name_kana, birth_date = staff_identity_of(row)
    return StaffMember(
        id=row.id,
        name=name,
        name_kana=name_kana,
        birth_date=birth_date,
        style=staff_style_of(row),
        player_id=row.player_id,
    )


class DjangoDraftRepository:
    """DraftRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    ドラフト会議の記録はペナント専用で、実データの範囲には書けない。他の世界の会議は、読めも書けもしない。
    1会議あたり行動は約600行・人数の幅は約50行（8リーグ）なので、行動と人数の幅はそれぞれ1本のクエリで読む。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def find(self, year: int) -> DraftRecord | None:
        row = drafts_in(self._scope).filter(year=year).first()
        if row is None:
            return None
        slots = tuple(
            DraftSlot(
                team_id=slot.team_id,
                minimum=slot.minimum,
                maximum=slot.maximum,
                planned=tuple(Position(value) for value in slot.planned),
                base_counts={Position(value): count for value, count in slot.base_counts.items()},
                development_planned=tuple(Position(value) for value in slot.development_planned),
                development_max=slot.development_max,
            )
            for slot in orm_models.PennantDraftSlot.objects.filter(draft=row).order_by("team_id")
        )
        actions = tuple(
            DraftAction(
                kind=DraftActionKind(kind),
                team_id=team_id,
                prospect_key=prospect_key,
                extra_position=Position(extra) if extra else None,
            )
            for kind, team_id, prospect_key, extra in orm_models.PennantDraftAction.objects.filter(draft=row)
            .order_by("seq")
            .values_list("kind", "team_id", "prospect_key", "extra_position")
        )
        return DraftRecord(year=row.year, signature=row.signature, slots=slots, actions=actions)

    def last_seq(self, year: int) -> int | None:
        row = drafts_in(self._scope).filter(year=year).annotate(last=Max("actions__seq")).values("last").first()
        if row is None:
            return None
        # 行動の無い会議は `Max` が None
        return row["last"] or 0

    @transaction.atomic
    def start(self, record: DraftRecord) -> None:
        if self._scope.is_real:
            raise InvalidWorld("ドラフト会議はペナントの世界にだけ保存できます。")
        world_id = self._scope.world_id
        assert world_id is not None, "ペナントの範囲は世界の id を持つ"
        known = set(teams_in(self._scope).filter(id__in=record.team_ids).values_list("id", flat=True))
        if missing := sorted(record.team_ids - known):
            raise TeamNotFound(f"球団が見つかりません（id={missing[0]}）。")
        if drafts_in(self._scope).filter(year=record.year).exists():
            raise DraftStarted(f"{record.year}年のドラフト会議は既に始まっています。")
        try:
            with transaction.atomic():
                row = orm_models.PennantDraft.objects.create(
                    world_id=world_id, year=record.year, signature=record.signature
                )
        except IntegrityError:
            # 読み直しの後に別のリクエストが先に始めた（世界 × 年の一意制約）
            raise DraftStarted(f"{record.year}年のドラフト会議は既に始まっています。") from None
        orm_models.PennantDraftSlot.objects.bulk_create(
            [
                orm_models.PennantDraftSlot(
                    draft=row,
                    team_id=slot.team_id,
                    minimum=slot.minimum,
                    maximum=slot.maximum,
                    planned=[position.value for position in slot.planned],
                    base_counts={position.value: count for position, count in slot.base_counts.items()},
                    development_planned=[position.value for position in slot.development_planned],
                    development_max=slot.development_max,
                )
                for slot in record.slots
            ]
        )
        self._write_actions(row, record.actions, first_seq=1)

    @transaction.atomic
    def append(self, year: int, actions: Sequence[DraftAction], *, expected_seq: int) -> None:
        row = drafts_in(self._scope).filter(year=year).first()
        if row is None:
            raise DraftConflict()
        team_ids = set(orm_models.PennantDraftSlot.objects.filter(draft=row).values_list("team_id", flat=True))
        if any(action.team_id not in team_ids for action in actions):
            raise InvalidDraftAction("この会議に参加していない球団の行動は書けません。")
        last = orm_models.PennantDraftAction.objects.filter(draft=row).aggregate(last=Max("seq"))["last"] or 0
        if last != expected_seq:
            raise DraftConflict()
        try:
            with transaction.atomic():
                self._write_actions(row, actions, first_seq=expected_seq + 1)
        except IntegrityError:
            # 読み直しの後に別のリクエストが同じ番号を先に書いた（会議 × 番号の一意制約。
            # 直列にならない設定での最後の砦）
            raise DraftConflict() from None

    def remove(self, year: int) -> None:
        # 行動と人数の幅は外部キーの CASCADE で消える（1会議あたり数百行なので、collector に任せてよい）
        drafts_in(self._scope).filter(year=year).delete()

    @staticmethod
    def _write_actions(row: orm_models.PennantDraft, actions: Sequence[DraftAction], *, first_seq: int) -> None:
        orm_models.PennantDraftAction.objects.bulk_create(
            [
                orm_models.PennantDraftAction(
                    draft=row,
                    seq=seq,
                    team_id=action.team_id,
                    kind=action.kind.value,
                    prospect_key=action.prospect_key,
                    extra_position=action.extra_position.value if action.extra_position else "",
                )
                for seq, action in enumerate(actions, start=first_seq)
            ]
        )


class DjangoDraftLotteryRepository:
    """DraftLotteryRepository の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。

    抽選の記録はペナント専用で、実データの範囲には書けない。1年の抽選は数件〜十数件なので、
    抽選と入札をそれぞれ1回の `bulk_create` で書く。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    @transaction.atomic
    def add_all(self, records: Sequence[DraftLotteryRecord]) -> None:
        if not records:
            return
        if self._scope.is_real:
            raise InvalidWorld("ドラフトの抽選の記録はペナントの世界にだけ保存できます。")
        player_ids = {record.player_id for record in records}
        team_ids = {team_id for record in records for team_id in record.bidder_ids}
        if len(player_ids) != len(records):
            raise InvalidDraftAction("同じ選手の抽選を2回は保存できません。")
        outside_players = player_ids - set(
            players_in(self._scope).filter(id__in=player_ids).values_list("id", flat=True)
        )
        outside_teams = team_ids - set(teams_in(self._scope).filter(id__in=team_ids).values_list("id", flat=True))
        if outside_players or outside_teams:
            raise InvalidDraftAction(
                "この世界に無い選手・球団の抽選は保存できません"
                f"（選手 {sorted(outside_players)}・球団 {sorted(outside_teams)}）。"
            )
        if orm_models.PennantDraftLottery.objects.filter(player_id__in=player_ids).exists():
            raise InvalidDraftAction("既に抽選の記録がある選手です。")
        rows = orm_models.PennantDraftLottery.objects.bulk_create(
            [orm_models.PennantDraftLottery(player_id=record.player_id, attempt=record.attempt) for record in records]
        )
        orm_models.PennantDraftLotteryBid.objects.bulk_create(
            [
                orm_models.PennantDraftLotteryBid(lottery=row, team_id=team_id)
                for row, record in zip(rows, records, strict=True)
                for team_id in record.bidder_ids
            ]
        )


class DjangoWorldRepository:
    """WorldRepository の Django ORM 実装。世界の台帳を、ワークスペース（必須）で絞って読み書きする。

    ほかのワークスペースの世界の id は、読んでも消しても `WorldNotFound`。保存もそのワークスペースの世界にしか
    書かない（`World.scope` のワークスペースは、この台帳が書いた行のものになる）。
    """

    def __init__(self, workspace_id: int) -> None:
        self._workspace_id = workspace_id

    def find_by_id(self, world_id: int) -> World:
        try:
            row = worlds_in(self._workspace_id).get(id=world_id)
        except orm_models.PennantWorld.DoesNotExist:
            raise WorldNotFound(f"世界が見つかりません（id={world_id}）。") from None
        return self._to_domain(row)

    def find_all(self) -> list[World]:
        return [self._to_domain(row) for row in worlds_in(self._workspace_id)]

    def usage(self) -> WorldUsage:
        """このワークスペースの世界ごとの球団の数を1クエリで数え、使用量にする（見込みの式はドメイン）。

        台帳（`worlds_in`）で絞るので、ほかのワークスペースの世界は数えない。作成者は問わない。
        """
        team_counts = (
            worlds_in(self._workspace_id)
            .order_by()
            .values("id")  # 世界ごとに数える（GROUP BY を世界の id だけにする）
            .annotate(team_count=Count("leagues__teams"))
            .values_list("team_count", flat=True)
        )
        return WorldUsage.of(team_counts)

    def save(self, world: World) -> World:
        """このワークスペースに世界を書く。

        - ワークスペースの無い世界・ほかのワークスペースの世界は `InvalidWorld`（何も書かない）。
        - id のある世界は、**このワークスペースの台帳にある行だけ**を更新する。無ければ `WorldNotFound`
          （`update_or_create(id=...)` にすると、ほかのワークスペースの世界の id を渡されたときに書き換えてしまう）。
        """
        if world.workspace_id is None:
            raise InvalidWorld("世界はワークスペースに属している必要があります。")
        if world.workspace_id != self._workspace_id:
            raise InvalidWorld("ほかのワークスペースの世界は保存できません。")
        fields = {
            "name": world.name,
            "owner_id": world.owner_id,
            "seed": world.seed,
            "managed_team_id": world.managed_team_id,
            "start_year": world.start_year,
            "postseason_format": world.postseason_format.value,
            "draft_order_rule": world.draft_order_rule.value,
        }
        if world.id is None:
            row = orm_models.PennantWorld.objects.create(workspace_id=self._workspace_id, **fields)
            world.id = row.id
            return world
        # 絞った台帳の行だけを更新する（1クエリ。他所の世界の id なら0行で、何も変えない）
        if not worlds_in(self._workspace_id).filter(id=world.id).update(**fields):
            raise WorldNotFound(f"世界が見つかりません（id={world.id}）。")
        return world

    @transaction.atomic
    def delete(self, world_id: int) -> None:
        """世界と、属する行をすべて消す。子のテーブルから、範囲で絞って順に消す。

        ほかのワークスペースの世界の id は `WorldNotFound` で、何も消さない。
        """
        if not worlds_in(self._workspace_id).filter(id=world_id).exists():
            raise WorldNotFound(f"世界が見つかりません（id={world_id}）。")
        scope = WorldScope.pennant(self._workspace_id, world_id)

        # 選手は在籍をたどって世界が決まるので、在籍を消す前に控えておく
        player_ids = list(players_in(scope).values_list("id", flat=True))
        staff_ids = _staff_member_ids(scope)

        # 孫から順に消し終えているので、CASCADE や PROTECT の検査に頼らず行だけを消せる
        # （_raw_delete は collector を通さない。Django の非公開 API だが、数十万行を
        # Python に集めずに済ませる手段が他に無い）
        for model, route in _SCOPE_ROWS_CHILD_FIRST:
            manager = model._default_manager
            manager.filter(_scope_rows_condition(model, route, scope))._raw_delete(manager.db)
        # 首脳陣の人は元の選手を指す（PROTECT。#210 M2）ので、選手より先に消す
        _delete_staff_members(staff_ids)
        for start in range(0, len(player_ids), _PLAYER_DELETE_CHUNK):
            chunk = player_ids[start : start + _PLAYER_DELETE_CHUNK]
            orm_models.Player.objects.filter(id__in=chunk)._raw_delete(orm_models.Player.objects.db)

        # 球団・リーグ・世界は数が少ないので、通常の削除でよい（担当者や受け持ちの参照も外れる）
        teams_in(scope).delete()
        leagues_in(scope).delete()
        worlds_in(self._workspace_id).filter(id=world_id).delete()

    @staticmethod
    def _to_domain(row: orm_models.PennantWorld) -> World:
        return World(
            id=row.id,
            name=row.name,
            seed=row.seed,
            start_year=row.start_year,
            owner_id=row.owner_id,
            managed_team_id=row.managed_team_id,
            workspace_id=row.workspace_id,
            postseason_format=PostseasonFormat(row.postseason_format),
            draft_order_rule=DraftOrderRule(row.draft_order_rule),
        )


# --- ワークスペースそのものの台帳（W4。#80）---


def _real_team_ids(workspace_id: int) -> set[int]:
    """そのワークスペースの実データのチームの id（担当を読み書きしてよいチーム）。"""
    return set(teams_in(WorldScope.real(workspace_id)).values_list("id", flat=True))


class DjangoWorkspaceRepository:
    """WorkspaceRepository の Django ORM 実装。範囲を取らない台帳（id・持ち主からワークスペースを引く）。

    メンバーの保存先は既存の表のまま: 編集者は `WorkspaceEditor`、チーム担当は `Team.managers` の中間表。
    **担当の中間表で読み書きするのは、このワークスペースの実データのチーム（`teams_in(WorldScope.real(ws))`）の
    行だけ**（ほかのワークスペースのチームやペナントの世界の球団の担当には触れない）。管理画面で付けた重なった行
    （持ち主に担当の行など）は、読むときに `members_from_rows` が上の役割だけを残し、保存で消える。
    削除（`delete`）だけは中のデータも消すが、そのワークスペースの範囲（`WorldScope.real(ws)`）で絞って消す。
    """

    def find_by_id(self, workspace_id: int) -> Workspace:
        row = orm_models.Workspace.objects.filter(id=workspace_id).values(
            "id", "key", "name", "owner_id", "visibility"
        )
        found = row.first()
        if found is None:
            raise WorkspaceNotFound(f"ワークスペースが見つかりません（id={workspace_id}）。")
        editor_ids = orm_models.WorkspaceEditor.objects.filter(workspace_id=workspace_id).values_list(
            "user_id", flat=True
        )
        manager_rows = (
            orm_models.Team.managers.through.objects.filter(team__in=teams_in(WorldScope.real(workspace_id)))
            .order_by("team_id", "user_id")
            .values_list("team_id", "user_id")
        )
        editors, assignments = members_from_rows(int(found["owner_id"]), editor_ids, manager_rows)
        return Workspace(
            id=int(found["id"]),
            key=found["key"],
            name=found["name"],
            owner_id=int(found["owner_id"]),
            visibility=Visibility(found["visibility"]),
            editor_ids=editors,
            team_assignments=assignments,
        )

    @transaction.atomic
    def add(self, workspace: Workspace) -> Workspace:
        """新しいワークスペースの行と編集者の行を書く。新しいワークスペースにはチームが無いので、担当は持てない。"""
        if workspace.id is not None:
            raise InvalidWorkspace("保存済みのワークスペースは追加できません。")
        workspace.ensure_assignments_within(())
        row = orm_models.Workspace.objects.create(
            key=workspace.key,
            name=workspace.name,
            owner_id=workspace.owner_id,
            visibility=workspace.visibility.value,
        )
        orm_models.WorkspaceEditor.objects.bulk_create(
            orm_models.WorkspaceEditor(workspace_id=row.id, user_id=user_id)
            for user_id in sorted(workspace.editor_ids)
        )
        workspace.id = row.id
        return workspace

    @transaction.atomic
    def save(self, workspace: Workspace) -> None:
        """名前・公開範囲と、編集者・担当の行を集約の状態にする（差分だけを書く）。

        検査（行がある・担当チームが範囲の中）をすべて済ませてから書く（途中で止まって半分だけ書かない）。
        """
        if workspace.id is None or not orm_models.Workspace.objects.filter(id=workspace.id).exists():
            raise WorkspaceNotFound(f"ワークスペースが見つかりません（id={workspace.id}）。")
        workspace_id = workspace.id
        team_ids = _real_team_ids(workspace_id)
        workspace.ensure_assignments_within(team_ids)

        orm_models.Workspace.objects.filter(id=workspace_id).update(
            name=workspace.name, visibility=workspace.visibility.value
        )

        editors = orm_models.WorkspaceEditor.objects.filter(workspace_id=workspace_id)
        current_editors = set(editors.values_list("user_id", flat=True))
        editors.filter(user_id__in=current_editors - workspace.editor_ids).delete()
        orm_models.WorkspaceEditor.objects.bulk_create(
            orm_models.WorkspaceEditor(workspace_id=workspace_id, user_id=user_id)
            for user_id in sorted(workspace.editor_ids - current_editors)
        )

        through = orm_models.Team.managers.through
        managers = through.objects.filter(team_id__in=team_ids)
        current = set(managers.values_list("team_id", "user_id"))
        wanted = {(team_id, user_id) for user_id, teams in workspace.team_assignments.items() for team_id in teams}
        stale = current - wanted
        if stale:
            condition = Q()
            for team_id, user_id in stale:
                condition |= Q(team_id=team_id, user_id=user_id)
            managers.filter(condition).delete()
        through.objects.bulk_create(
            through(team_id=team_id, user_id=user_id) for team_id, user_id in sorted(wanted - current)
        )

    def count_owned_by(self, owner_id: int) -> int:
        return orm_models.Workspace.objects.filter(owner_id=owner_id).count()

    @transaction.atomic
    def delete(self, workspace_id: int) -> None:
        """ワークスペースと、その実データ・メンバー・招待をすべて消す。子の表から、範囲で絞って順に消す。

        検査（行がある・世界が無い・ほかの範囲にも在籍がある選手がいない・ほかのワークスペースの行が消す行を
        空にできない外部キーで指していない）をすべて済ませてから消す。クエリの本数は
        チーム・試合の数によらない（選手だけ500人ずつ）。前例は `DjangoWorldRepository.delete`。
        """
        if not orm_models.Workspace.objects.filter(id=workspace_id).exists():
            raise WorkspaceNotFound(f"ワークスペースが見つかりません（id={workspace_id}）。")
        if (reason := workspace_deletion_blocker(worlds_in(workspace_id).count())) is not None:
            raise NotDeletable(reason)
        scope = WorldScope.real(workspace_id)

        # 選手は在籍をたどって範囲が決まるので、在籍を消す前に控えておく。ほかの範囲（ほかのワークスペース・
        # 世界）にも在籍がある選手を消すと、そちらの在籍・成績まで消える（`_raw_delete` は連鎖も検査もしない）
        player_ids = list(players_in(scope).values_list("id", flat=True))
        staff_ids = _staff_member_ids(scope)
        shared = (
            orm_models.PlayerStint.objects.filter(player__in=players_in(scope))
            .exclude(team__in=teams_in(scope))
            .values_list("player_id", flat=True)
            .first()
        )
        if shared is not None:
            raise InvalidWorkspace(
                f"ほかのワークスペースにも在籍の記録がある選手がいるため削除できません（選手 id={shared}）。"
            )
        # 試合の相手など、空にできない参照がワークスペースをまたいでいれば拒む（管理画面の直書きでしか起きない）
        if (reason := _outside_reference_blocker(workspace_id)) is not None:
            raise InvalidWorkspace(reason)

        for model, column, target in _WORKSPACE_DETACHED_REFERENCES:
            model._default_manager.filter(**{target: workspace_id}).update(**{column: None})
        # 孫から順に消すので、CASCADE や PROTECT の検査に頼らず行だけを消せる（`DjangoWorldRepository.delete` と同じ）
        for model, route in _SCOPE_ROWS_CHILD_FIRST:
            manager = model._default_manager
            manager.filter(_scope_rows_condition(model, route, scope))._raw_delete(manager.db)
        # 首脳陣の人は元の選手を指す（PROTECT。#210 M2）ので、選手より先に消す
        _delete_staff_members(staff_ids)
        for start in range(0, len(player_ids), _PLAYER_DELETE_CHUNK):
            chunk = player_ids[start : start + _PLAYER_DELETE_CHUNK]
            orm_models.Player.objects.filter(id__in=chunk)._raw_delete(orm_models.Player.objects.db)
        for model, column in _WORKSPACE_ROWS_CHILD_FIRST:
            manager = model._default_manager
            manager.filter(**{column: workspace_id})._raw_delete(manager.db)


class DjangoInvitationRepository:
    """InvitationRepository の Django ORM 実装。範囲を取らない台帳（招待はトークンのダイジェストから引く）。

    担当チームは、招待のワークスペースの実データのチームだけを書ける（ほかのワークスペースのチーム・世界の球団は拒む）。
    """

    @transaction.atomic
    def add(self, invitation: Invitation) -> Invitation:
        if invitation.id is not None:
            raise InvalidInvitation("保存済みの招待は追加できません。")
        invitation.ensure_teams_within(_real_team_ids(invitation.workspace_id))
        row = orm_models.WorkspaceInvitation.objects.create(
            workspace_id=invitation.workspace_id,
            token_digest=invitation.token_digest,
            role=invitation.role.value,
            expires_at=invitation.expires_at,
        )
        row.teams.set(sorted(invitation.team_ids))
        return replace(invitation, id=row.id)

    def find_by_digest(self, token_digest: str) -> Invitation:
        row = (
            orm_models.WorkspaceInvitation.objects.filter(token_digest=token_digest)
            .values("id", "workspace_id", "token_digest", "role", "expires_at")
            .first()
        )
        if row is None:
            raise InvalidInvitation(INVITATION_UNAVAILABLE)
        # 担当チームは招待のワークスペースの実データのチームだけを読む（招待の中身の参照クエリと同じ絞り方。
        # 発行の後に範囲の外へ出たチームは、消えたチームと同じく招待に残っていない扱い）
        team_ids = frozenset(
            orm_models.WorkspaceInvitation.teams.through.objects.filter(
                workspaceinvitation_id=row["id"], team__in=teams_in(WorldScope.real(int(row["workspace_id"])))
            ).values_list("team_id", flat=True)
        )
        try:
            return Invitation(
                id=int(row["id"]),
                workspace_id=int(row["workspace_id"]),
                token_digest=row["token_digest"],
                role=InvitedRole(row["role"]),
                team_ids=team_ids,
                expires_at=row["expires_at"],
            )
        except (InvalidInvitation, ValueError):
            # 担当チームがすべて消された「担当チームを編集」の招待は、もう使えない（無い招待と同じ扱い）
            raise InvalidInvitation(INVITATION_UNAVAILABLE) from None

    def delete(self, workspace_id: int, invitation_id: int) -> None:
        deleted, _ = orm_models.WorkspaceInvitation.objects.filter(
            workspace_id=workspace_id, id=invitation_id
        ).delete()
        if not deleted:
            raise InvalidInvitation(INVITATION_UNAVAILABLE)

    def delete_expired(self, workspace_id: int, now: datetime) -> int:
        _, counts = orm_models.WorkspaceInvitation.objects.filter(
            workspace_id=workspace_id, expires_at__lte=now
        ).delete()
        return counts.get(orm_models.WorkspaceInvitation._meta.label, 0)
