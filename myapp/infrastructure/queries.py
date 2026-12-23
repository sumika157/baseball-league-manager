"""参照専用のクエリ（リードモデル）。

一覧表示のように「集約の不変条件を扱わず、値を読むだけ」の処理は、
集約を組み立てずに直接 DTO を作った方が素直で速い。
更新はリポジトリ経由（集約単位）、参照はこちら、と役割を分ける。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import fields
from datetime import date, datetime, timedelta
from itertools import groupby
from operator import itemgetter
from typing import Any

from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
)

from ..application.dto import (
    ActivePlayerStats,
    AnalysisRosterRow,
    AwardRow,
    ChampionshipRow,
    ClubStint,
    ClubTenure,
    ContractFacts,
    DeclarationFact,
    DevelopmentPlayerFacts,
    DevelopmentRoster,
    DevelopmentSquad,
    DevelopmentSquadPlayer,
    FaSubject,
    FaSubjects,
    FielderUsage,
    FieldingRow,
    GameNote,
    GameRow,
    HomeAttendance,
    HomeStadium,
    InvitationPreview,
    InvitationRow,
    LastStart,
    LeagueOption,
    LeagueSetupRow,
    MemberRow,
    MoveStintRow,
    OffseasonFacts,
    OffseasonPlayerFact,
    OffseasonTeam,
    PayrollMember,
    PeriodBatting,
    PeriodPitching,
    PitcherUsage,
    PitchingOuting,
    PlayerContractStint,
    PlayerFielding,
    PlayerSearchRow,
    PlayerYearSpan,
    PostseasonGameRow,
    RatingsHistoryFacts,
    RelatedStint,
    ServiceHistory,
    SimulationContext,
    SimulationPlayer,
    SimulationTeam,
    StadiumSetupRow,
    StaffTenureRow,
    TeamAnalysisFacts,
    TeamSetupRow,
    TeamSpan,
    TeamSummary,
    WorkspaceContents,
    WorkspaceContext,
    WorkspaceRow,
    WorkspaceWorldRow,
    WorldSummary,
)
from ..domain.entities import Game, jersey_number_in, winning_team_id
from ..domain.exceptions import (
    InvalidInvitation,
    InvalidWorld,
    LeagueNotFound,
    StadiumNotFound,
    TeamNotFound,
    WorkspaceNotFound,
    WorldNotFound,
)
from ..domain.pennant.draft_lottery import DraftLotteryRecord
from ..domain.pennant.manager_market import RetiredCareer
from ..domain.pennant.postseason import PostseasonFormat, PostseasonResult
from ..domain.pennant.reinforcement import RegistrationKind
from ..domain.pennant.retirement import PlayingTime
from ..domain.pennant.staff import StaffDeparture, StaffRole
from ..domain.pennant.world import WorldScope
from ..domain.services.rankings import Title
from ..domain.simulation.fatigue import FATIGUE_WINDOW_DAYS
from ..domain.simulation.ratings import BatterRatings, PitcherRatings
from ..domain.value_objects import (
    AcquisitionRoute,
    BattingLine,
    ContractStatus,
    DepartureRoute,
    FieldingLine,
    FieldingPosition,
    ForeignBackground,
    FreeAgencyKind,
    GameStage,
    Handedness,
    InningsPitched,
    JerseyNumber,
    PitchingLine,
    Position,
    Profile,
    Season,
)
from ..domain.workspace import (
    INVITATION_UNAVAILABLE,
    Invitation,
    InvitedRole,
    Visibility,
    WorkspaceAccess,
    WorkspaceRole,
    invitation_digest,
    members_from_rows,
)
from . import orm_models
from .repositories import (
    FOREIGN_RULE_FIELDS,
    DjangoRatingsRepository,
    batting_totals,
    draft_of,
    foreign_rules_from,
    game_batting_of,
    game_counts,
    game_pitching_of,
    league_usage,
    pitching_totals,
    plate_appearances_and_outs_by_year,
    profile_of,
    stadium_profile_of,
    stadium_usage,
    staff_identity_of,
    staff_style_of,
    team_usage,
)
from .scoping import (
    StageFilter,
    awards_in,
    championships_in,
    declarations_in,
    draft_lotteries_in,
    drafts_in_worlds,
    fixtures_in_worlds,
    game_rows_condition,
    games_in,
    games_in_worlds,
    home_stadium_in,
    leagues_in,
    leagues_in_worlds,
    midseason_registrations_in,
    period_covering,
    players_in,
    ratings_in,
    real_teams_of_outer_workspace,
    salary_contracts_in,
    stadiums_in,
    staff_tenures_in,
    stage_condition,
    stints_in,
    teams_in,
    worlds_in,
)


def recorded_games_filter() -> Q:
    """記録済みの試合の条件。`Game.is_recorded`（domain/entities.py）を SQL で書いたもの。

    打席も打撃・投球の明細も無い試合が「未記録」。その否定がこの条件。意味の出典は
    `Game.is_recorded` で、ここは SQL 側の写し（食い違わないことを
    `tests/integration/test_unrecorded_games.py` が突き合わせる）。
    """
    return (
        Q(Exists(orm_models.GameBattingLine.objects.filter(game_id=OuterRef("pk"))))
        | Q(Exists(orm_models.GamePitchingLine.objects.filter(game_id=OuterRef("pk"))))
        | Q(Exists(orm_models.GamePlateAppearance.objects.filter(game_id=OuterRef("pk"))))
    )


def _with_recorded(rows: QuerySet[orm_models.Game]) -> QuerySet[orm_models.Game]:
    """各試合に、記録済みかどうか（`recorded`）を付ける。"""
    return rows.annotate(
        recorded=Case(
            When(recorded_games_filter(), then=Value(True)), default=Value(False), output_field=BooleanField()
        )
    )


class DjangoPlayerFieldingQuery:
    """PlayerFieldingQuery の Django ORM 実装。守備成績を SQL の集計で読む。

    選手ページが要るのは通算と年度別の合計だけなので、試合（集約）も打席も組み立てない。
    守備率は合計した実数から `FieldingLine` に計算させる（式の出典を1つに保つ）。
    """

    # 項目は値オブジェクトから引く。ここに並べると、項目を足したときに集計だけが古くなる
    _SUMS = {f.name: Sum(f.name) for f in fields(FieldingLine)}

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def for_player(self, player_id: int, team_id: int) -> PlayerFielding | None:
        # 選手ごとに行が別なので範囲外の行は混ざらないが、他のクエリと同じく範囲で絞る
        rows = orm_models.GameFieldingLine.objects.filter(
            game_rows_condition("game", self._scope, stages=StageFilter.REGULAR_ONLY), player_id=player_id
        )
        total = rows.aggregate(games=Count("id"), **self._SUMS)
        if not total["games"]:
            return None

        # 年度別はこのチームでの成績（打撃・投球の年度別と同じ。明細のチームで引く。#396）。通算は移籍前も含む
        yearly = (
            rows.filter(team_id=team_id)
            .values("game__year")
            .annotate(games=Count("id"), **self._SUMS)
            .order_by("game__year")
        )
        return PlayerFielding(
            career=self._row("通算", total),
            years=[self._row(f"{entry['game__year']}年", entry) for entry in yearly],
        )

    @staticmethod
    def _row(label: str, sums: Mapping[str, Any]) -> FieldingRow:
        line = FieldingLine(**{f.name: sums[f.name] or 0 for f in fields(FieldingLine)})
        return FieldingRow(
            label=label,
            games=sums["games"],
            total_chances=line.total_chances,
            **{f.name: getattr(line, f.name) for f in fields(FieldingLine)},
            fielding_percentage=line.fielding_percentage,
        )


class DjangoFieldingTotalsQuery:
    """FieldingTotalsQuery の Django ORM 実装。選手ごとの通算守備成績を、1回の SQL の集計で読む。"""

    _SUMS = DjangoPlayerFieldingQuery._SUMS

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def totals_for(self, player_ids: Sequence[int]) -> dict[int, FieldingLine]:
        if not player_ids:
            return {}
        # 範囲だけで絞って選手ごとに集計し、欲しい選手は集計後に選ぶ。選手の id の一覧（1,600人）を
        # SQL に渡して範囲の JOIN と併せると、実行計画が崩れて 0.05 秒が 0.8 秒になった（実測）。
        # 集計後の行は選手1人につき1行なので、Python で選んでも組み立てる量は変わらない
        wanted = set(player_ids)
        rows = (
            orm_models.GameFieldingLine.objects.filter(
                game_rows_condition("game", self._scope, stages=StageFilter.REGULAR_ONLY)
            )
            .values("player_id")
            .annotate(**self._SUMS)
        )
        totals: dict[int, FieldingLine] = {}
        for row in rows:
            # values() の行から可変のキーで取り出すため、TypedDict の字面キー検査は効かない
            sums: Mapping[str, Any] = row
            if sums["player_id"] in wanted:
                totals[sums["player_id"]] = FieldingLine(**{f.name: sums[f.name] or 0 for f in fields(FieldingLine)})
        return totals


class DjangoSimulationContextQuery:
    """SimulationContextQuery の Django ORM 実装。球団・選手・直近の登板を、集約を組み立てずに読む。

    読むのは**範囲の現在の状態だけ**で、クエリは5本（球団・選手・最後の試合日・直近の先発・直近の登板）。
    打席や明細の全件は読まない。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def last_played_on(self) -> date | None:
        # 世界の今日はポストシーズンの試合も含めて決まる
        return games_in(self._scope, stages=StageFilter.ALL_STAGES).aggregate(last=Max("played_on"))["last"]

    def load(self, *, before: date) -> SimulationContext:
        # 直近の先発・登板（疲労）は区分を問わない。ポストシーズンで投げた疲れも次の試合に残る
        lines = orm_models.GamePitchingLine.objects.filter(
            game_rows_condition("game", self._scope, stages=StageFilter.ALL_STAGES), game__played_on__lt=before
        )
        last_starts = tuple(
            LastStart(pitcher_id=pitcher_id, played_on=last)
            for pitcher_id, last in lines.filter(appearance_order__lte=1)
            .values_list("player_id")
            .annotate(last=Max("game__played_on"))
            .order_by("player_id")
        )

        recent = lines.filter(game__played_on__gte=before - timedelta(days=FATIGUE_WINDOW_DAYS)).order_by(
            "game_id", "appearance_order", "player_id"
        )
        recent_outings = tuple(
            PitchingOuting(played_on=rows[0][1], pitcher_ids=tuple(row[2] for row in rows))
            for _, group in groupby(recent.values_list("game_id", "game__played_on", "player_id"), key=itemgetter(0))
            for rows in [list(group)]
        )
        return SimulationContext(teams=self.teams(), last_starts=last_starts, recent_outings=recent_outings)

    def teams(self) -> tuple[SimulationTeam, ...]:
        players: dict[int, list[SimulationPlayer]] = {}
        # 育成選手は試合に出られない（実データのスコアブックと同じ不変条件）ので、候補に入れない。
        # 今の区分が育成＝育成で加入して昇格していない。判定の出典は domain の `ContractStatus.now` で、
        # ここは母集団を SQL で絞るための写し（`_contract_at` は domain を呼ぶ）
        stints = (
            stints_in(self._scope)
            .filter(to_year__isnull=True)
            .exclude(signed_as=ContractStatus.DEVELOPMENTAL.value, promoted_year__isnull=True)
            .values_list(
                "team_id",
                "number",
                "player_id",
                "player__name",
                "player__position",
                "player__is_foreign_player",
                "player__throws",
            )
        )
        # 背番号は文字列の列なので SQL では背番号順に並べられない。Python で `JerseyNumber.sort_key` の順にする
        ordered = sorted(stints, key=lambda row: (row[0], JerseyNumber(row[1]).sort_key, row[2]))
        for team_id, _, player_id, name, position, is_foreign, throws in ordered:
            players.setdefault(team_id, []).append(
                SimulationPlayer(
                    player_id=player_id,
                    name=name,
                    position=Position.from_label(position),
                    is_foreign=is_foreign,
                    throws=Handedness.from_label(throws),
                )
            )

        return tuple(
            SimulationTeam(
                team_id=team_id,
                name=name,
                foreign_rules=foreign_rules_from(active, pitchers, batters),
                players=tuple(players.get(team_id, ())),
                stadium_capacity=capacity,
            )
            for team_id, name, active, pitchers, batters, capacity in teams_in(self._scope)
            .annotate(stadium=home_stadium_in(self._scope))
            .order_by("id")
            .values_list(
                "id",
                "name",
                *(f"league__{field}" for field in FOREIGN_RULE_FIELDS),
                "stadium__capacity",
            )
        )


class DjangoPlayerStatsQuery:
    """PlayerStatsQuery の Django ORM 実装。

    ランキング・タイトル・選手の一覧に要るのは、選手の名前・守備位置・所属と成績だけ。
    チーム集約を全部組み立てると経歴・主将歴・プロフィールまで作ることになり、
    その Python 側の時間が応答の大半を占めていた。成績は SQL で集計し、選手ごとに1つの
    DTO にする（集計の式は `repositories.batting_totals` / `pitching_totals` が出典）。

    **在籍は年と期間で引く**（`from_year <= Y かつ (to_year が空 または Y <= to_year)`）。`to_year` が空の
    在籍だけを引くと、引退した選手が過去の年のタイトルや成績から消える。成績もその年の試合だけを数え、
    リーグをまたぐ交流戦も含める。一覧は選手の通算を全シーズンぶん積み直さず、必要な年だけ読む。

    在籍も成績も世界の範囲（`WorldScope`）で絞る。選手は世界ごとに別の行なので、範囲の外の
    明細は数えても結果は変わらないが、集計する行を範囲の中に限って読む量を抑える。
    成績は公式戦だけを数える（ポストシーズンの試合は数えない。NPB と同じ）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def list_season(self, league_id: int, year: int) -> list[ActivePlayerStats]:
        return self.list_roster(year=year, league_id=league_id)

    def list_season_by_league(self, year: int) -> dict[int, list[ActivePlayerStats]]:
        """プロトコルの `list_season_by_league`。在籍と成績を範囲の中から1回ずつ読み、リーグで分ける。

        リーグごとに `list_season` を呼ぶと、リーグの数×3回のクエリになる。成績は選手ごとにその年の
        全試合（交流戦を含む）を数えるので、リーグで分けて集計する必要はない。年の途中でリーグを
        移った選手は、`list_season` と同じく両方のリーグに出る（同じ年の在籍を1つにするのはリーグの中で）。
        """
        by_league: dict[int, list[orm_models.PlayerStint]] = {}
        for row in self._ordered(self._stints(year)):
            by_league.setdefault(row.team.league_id, []).append(row)
        # 成績は公式戦だけ（ポストシーズンは数えない）
        games = Q(game__year=year)
        batting = batting_totals(self._scope, stages=StageFilter.REGULAR_ONLY, games=games)
        pitching = pitching_totals(self._scope, stages=StageFilter.REGULAR_ONLY, games=games)
        return {
            league_id: self._to_stats(self._one_per_player(members), year, batting, pitching)
            for league_id, members in by_league.items()
        }

    def list_roster(
        self,
        *,
        year: int | None,
        team_id: int | None = None,
        league_id: int | None = None,
        with_profile: bool = False,
        with_games: bool = False,
    ) -> list[ActivePlayerStats]:
        """プロトコルの `list_roster`。`with_profile` を立てると年齢などの材料も、`with_games` を立てると
        出場試合数と登板数も読む（どちらもタイトルには要らない）。"""
        stints = self._stints(year)
        if team_id is not None:
            stints = stints.filter(team_id=team_id)
        if league_id is not None:
            stints = stints.filter(team__league_id=league_id)
        rows = self._ordered(stints)
        if year is not None:
            rows = self._one_per_player(rows)

        # 成績は公式戦だけ（ポストシーズンは数えない）
        regular = StageFilter.REGULAR_ONLY
        games = Q() if year is None else Q(game__year=year)
        if team_id is not None and year is not None:
            # 球団のその年の成績は、明細のチームがその球団の試合だけ。年の途中で移った選手は、
            # 移る前の球団の分を移った先に数えない（#396）。年を省いた通算は移籍前も含む
            games &= Q(team_id=team_id)
        if team_id is None and league_id is None:
            # 世界の全選手。IN 句に何千件も並べず、範囲の試合で絞る
            batting = batting_totals(self._scope, stages=regular, games=games)
            pitching = pitching_totals(self._scope, stages=regular, games=games)
            counts = game_counts(self._scope, stages=regular, games=games) if with_games else None
        else:
            # 選手の行は世界ごとに別なので、選手の id で絞れば範囲の外は混ざらない
            player_ids = [row.player_id for row in rows]
            batting = batting_totals(player_ids, stages=regular, games=games)
            pitching = pitching_totals(player_ids, stages=regular, games=games)
            counts = game_counts(player_ids, stages=regular, games=games) if with_games else None

        captains = self._captains(team_id, year) if team_id is not None else frozenset()
        return self._to_stats(rows, year, batting, pitching, counts, captains=captains, with_profile=with_profile)

    @staticmethod
    def _ordered(stints: QuerySet[orm_models.PlayerStint]) -> list[orm_models.PlayerStint]:
        """球団の表示順、背番号順に並べた在籍（ランキングの同値の並びに効く）。

        背番号は文字列の列なので SQL では背番号順に並べられない（「10」が「2」より前に来る）。
        球団までを SQL で並べ、背番号順（`JerseyNumber.sort_key`）は Python で並べ直す。
        """
        return sorted(
            stints.select_related("player", "team").order_by("team__display_order", "team__name", "id"),
            key=lambda s: (s.team.display_order, s.team.name, JerseyNumber(s.number).sort_key, s.id),
        )

    @staticmethod
    def _to_stats(
        rows: list[orm_models.PlayerStint],
        year: int | None,
        batting: dict[int, BattingLine],
        pitching: dict[int, PitchingLine],
        counts: tuple[dict[int, int], dict[int, int]] | None = None,
        *,
        captains: frozenset[int] = frozenset(),
        with_profile: bool = False,
    ) -> list[ActivePlayerStats]:
        """在籍の行と集計した成績を、選手ごとの DTO にする。

        `counts` は `game_counts` の (出場試合数, 登板数)。数えていなければ None で、DTO の数も None にする。
        """
        played, pitched = counts if counts is not None else (None, None)
        return [
            ActivePlayerStats(
                player_id=row.player_id,
                name=row.player.name,
                number=_number_at(row, year),
                position=Position.from_label(row.player.position),
                team_id=row.team_id,
                team_name=row.team.name,
                league_id=row.team.league_id,
                batting=batting.get(row.player_id, BattingLine()),
                pitching=pitching.get(row.player_id, PitchingLine()),
                games=played.get(row.player_id, 0) if played is not None else None,
                appearances=pitched.get(row.player_id, 0) if pitched is not None else None,
                profile=profile_of(row.player) if with_profile else Profile(),
                is_captain=row.player_id in captains,
                is_developmental=_contract_at(row, year) is ContractStatus.DEVELOPMENTAL,
            )
            for row in rows
        ]

    def _stints(self, year: int | None) -> QuerySet[orm_models.PlayerStint]:
        """範囲の中の在籍。`year` が None なら在籍中（退団年が空）、年を渡せばその年に在籍していた期間。"""
        return stints_in(self._scope).filter(period_covering(year))

    @staticmethod
    def _one_per_player(rows: list[orm_models.PlayerStint]) -> list[orm_models.PlayerStint]:
        """同じ年に在籍が2つある選手（年の途中で移った選手）は、その年の終わりにいた方の1行にする。

        成績は選手ごとにその年の全試合を数えるので、2行のまま返すと同じ成績が2度並ぶ。
        退団していない在籍（`to_year` が空）、次に新しい在籍の順に選ぶ。
        """
        best: dict[int, orm_models.PlayerStint] = {}
        for row in rows:
            current = best.get(row.player_id)
            if current is None or _recency(row) > _recency(current):
                best[row.player_id] = row
        return [row for row in rows if best[row.player_id] is row]

    def _captains(self, team_id: int, year: int | None) -> frozenset[int]:
        """その球団でその範囲に主将だった選手の id。"""
        rows = orm_models.Captaincy.objects.filter(period_covering(year), team_id=team_id)
        return frozenset(rows.values_list("player_id", flat=True))


def _contract_at(stint: orm_models.PlayerStint, year: int | None) -> ContractStatus:
    """在籍のその年の契約区分。`year` が None なら今（在籍の最後の時点）。

    導出は domain が出典（今は `ContractStatus.now`、年ごとは `ContractStatus.in_year`）。
    """
    signed_as = ContractStatus.from_label(stint.signed_as)
    if year is None:
        return ContractStatus.now(signed_as, stint.promoted_year)
    return ContractStatus.in_year(signed_as, stint.promoted_year, year)


def _number_at(stint: orm_models.PlayerStint, year: int | None) -> str:
    """在籍のその年の背番号（表記）。`year` が None なら今の番号。昇格の前の年は昇格前の番号（出典は domain）。"""
    if year is None:
        return stint.number
    before = stint.number_before_promotion
    return jersey_number_in(
        JerseyNumber(stint.number),
        stint.promoted_year,
        JerseyNumber(before) if before is not None else None,
        year,
    ).value


def _recency(stint: orm_models.PlayerStint) -> tuple[bool, int, int]:
    """同じ年の在籍のうち、どちらが新しいか（退団していない、開始年、id の順に新しい方が大きい）。"""
    return (stint.to_year is None, stint.from_year, stint.id)


class DjangoPlayerSearchQuery:
    """選手を名前で探す。

    チーム数が増えると、所属を知らないと選手にたどり着けないため。
    集約を組み立てず、一覧に必要な値だけを読む。
    """

    LIMIT = 50

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def search(self, keyword: str) -> list[PlayerSearchRow]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []

        # 世界ごとに選手の行が別で、複製した選手は元の選手と同じ名前を持つ。
        # 名前だけで引くと2人ずつ出るので、範囲の選手に絞る
        rows = (
            players_in(self._scope)
            .filter(name__icontains=keyword)
            .prefetch_related("stints__team__league")
            .order_by("name")[: self.LIMIT]
        )

        results = []
        for row in rows:
            stints = list(row.stints.all())
            current = next((s for s in stints if s.to_year is None), None)
            latest = current or (max(stints, key=lambda s: s.from_year) if stints else None)
            results.append(
                PlayerSearchRow(
                    id=row.id,
                    name=row.name,
                    position=row.position,
                    team_id=latest.team_id if latest else None,
                    team_name=latest.team.name if latest else "",
                    league_name=latest.team.league.name if latest else "",
                    number=latest.number if latest else None,
                    is_active=current is not None,
                )
            )
        return results


class DjangoWorkspaceAccessQuery:
    """WorkspaceAccessQuery の Django ORM 実装。key と利用者から、ワークスペースと権限の事実を読む台帳。

    範囲を取らない（key から引くワークスペースそのものの台帳で、その中のデータは読まない）。クエリ数:

    - 1本目: ワークスペースの行（id・key・名前・持ち主・公開範囲）。ログインしていれば、編集者の行の有無を
      同じ問い合わせの `Exists` の注釈で読む。未ログイン・持ち主・編集者はここで終わる（**1クエリ**）。
    - 2本目: それ以外のログインした人だけ、担当チームの id を、そのワークスペースの実データのチーム
      （`teams_in(WorldScope.real(ws))`）から読む（**2クエリ**）。ほかのワークスペースのチームやペナントの
      球団の担当は混ざらない。

    判定（役割の優先・公開範囲）は domain の `WorkspaceAccess.of` に任せる。`is_staff` は読まない。
    """

    def resolve(self, key: str, user_id: int | None) -> WorkspaceContext:
        rows = orm_models.Workspace.objects.filter(key=key)
        columns = ["id", "key", "name", "owner_id", "visibility"]
        if user_id is not None:
            rows = rows.annotate(
                is_editor=Exists(orm_models.WorkspaceEditor.objects.filter(workspace=OuterRef("pk"), user_id=user_id))
            )
            columns.append("is_editor")
        row = rows.values(*columns).first()
        if row is None:
            raise WorkspaceNotFound(f"ワークスペースが見つかりません（key={key}）。")

        workspace_id = int(row["id"])
        is_editor = bool(row.get("is_editor", False))
        managed_team_ids: list[int] = []
        if user_id is not None and user_id != row["owner_id"] and not is_editor:
            managed_team_ids = list(
                teams_in(WorldScope.real(workspace_id)).filter(managers__id=user_id).values_list("id", flat=True)
            )
        access = WorkspaceAccess.of(
            owner_id=int(row["owner_id"]),
            visibility=Visibility(row["visibility"]),
            user_id=user_id,
            is_editor=is_editor,
            managed_team_ids=managed_team_ids,
        )
        return WorkspaceContext(workspace_id=workspace_id, key=row["key"], name=row["name"], access=access)


class DjangoWorkspaceListQuery:
    """WorkspaceListQuery の Django ORM 実装。自分が入っているワークスペースを**1クエリ**で読む台帳。

    編集者かどうか・担当のチームがあるかを `Exists` の注釈（相関副問い合わせ）で読み、役割は domain の
    `WorkspaceRole.of` で決める。担当として数えるのは、そのワークスペースの実データのチームの担当だけ
    （ペナントの球団の担当では入らない）。メンバーでないワークスペースは公開でも出さない。
    """

    def list_for(self, user_id: int) -> list[WorkspaceRow]:
        rows = (
            orm_models.Workspace.objects.annotate(
                is_editor=Exists(orm_models.WorkspaceEditor.objects.filter(workspace=OuterRef("pk"), user_id=user_id)),
                manages_a_team=Exists(real_teams_of_outer_workspace().filter(managers__id=user_id)),
            )
            .filter(Q(owner_id=user_id) | Q(is_editor=True) | Q(manages_a_team=True))
            .order_by("name", "id")
            .values("key", "name", "owner_id", "visibility", "is_editor", "manages_a_team")
        )
        result = []
        for row in rows:
            visibility = Visibility(row["visibility"])
            role = WorkspaceRole.of(
                owner_id=int(row["owner_id"]),
                visibility=visibility,
                user_id=user_id,
                is_editor=bool(row["is_editor"]),
                manages_a_team=bool(row["manages_a_team"]),
            )
            result.append(WorkspaceRow(key=row["key"], name=row["name"], visibility=visibility, role=role))
        return result


class DjangoWorkspaceManagementQuery:
    """WorkspaceManagementQuery の Django ORM 実装。ワークスペースの id（必須）のメンバーと招待、削除の確認の件数だけを
    読む（W4。#80）。

    クエリの本数は人数・招待・件数によらない（メンバーは3本、招待は2本、件数は5本。多段の prefetch は使わない）。
    担当として読むのは、このワークスペースの実データのチーム（`teams_in(WorldScope.real(ws))`）の担当だけ。
    """

    def __init__(self, workspace_id: int) -> None:
        self._workspace_id = workspace_id

    def members(self) -> list[MemberRow]:
        workspace = (
            orm_models.Workspace.objects.filter(id=self._workspace_id).values("owner_id", "owner__username").first()
        )
        if workspace is None:
            raise WorkspaceNotFound(f"ワークスペースが見つかりません（id={self._workspace_id}）。")
        owner_id = int(workspace["owner_id"])
        editor_rows = list(
            orm_models.WorkspaceEditor.objects.filter(workspace_id=self._workspace_id).values_list(
                "user_id", "user__username"
            )
        )
        # 担当の中間表の行（チームの表示順）。担当チームの並びはこの順になる
        manager_rows = list(
            orm_models.Team.managers.through.objects.filter(team__in=teams_in(WorldScope.real(self._workspace_id)))
            .order_by("team__display_order", "team__name", "team_id", "user_id")
            .values_list("team_id", "team__name", "user_id", "user__username")
        )
        names: dict[int, str] = {owner_id: workspace["owner__username"]}
        names.update(editor_rows)
        names.update((user_id, username) for _, _, user_id, username in manager_rows)
        team_names = {team_id: team_name for team_id, team_name, _, _ in manager_rows}
        team_order = {team_id: index for index, team_id in enumerate(dict.fromkeys(row[0] for row in manager_rows))}
        editors, assignments = members_from_rows(
            owner_id,
            (user_id for user_id, _ in editor_rows),
            ((team_id, user_id) for team_id, _, user_id, _ in manager_rows),
        )

        def by_name(row: MemberRow) -> tuple[str, int]:
            return (row.username, row.user_id)

        managers = []
        for user_id, teams in assignments.items():
            ordered = sorted(teams, key=team_order.__getitem__)
            managers.append(
                MemberRow(
                    user_id=user_id,
                    username=names[user_id],
                    role=WorkspaceRole.TEAM_MANAGER,
                    team_ids=tuple(ordered),
                    team_names=tuple(team_names[team_id] for team_id in ordered),
                )
            )
        return [
            MemberRow(user_id=owner_id, username=names[owner_id], role=WorkspaceRole.OWNER),
            *sorted(
                (
                    MemberRow(user_id=user_id, username=names[user_id], role=WorkspaceRole.EDITOR)
                    for user_id in editors
                ),
                key=by_name,
            ),
            *sorted(managers, key=by_name),
        ]

    def invitations(self, now: datetime) -> list[InvitationRow]:
        invitations = orm_models.WorkspaceInvitation.objects.filter(
            workspace_id=self._workspace_id, expires_at__gt=now
        )
        rows = list(invitations.order_by("-created_at", "-id").values("id", "role", "expires_at", "created_at"))
        team_rows = (
            orm_models.WorkspaceInvitation.teams.through.objects.filter(
                workspaceinvitation__in=invitations, team__in=teams_in(WorldScope.real(self._workspace_id))
            )
            .order_by("team__display_order", "team__name", "team_id")
            .values_list("workspaceinvitation_id", "team__name")
        )
        teams_of: dict[int, list[str]] = {}
        for invitation_id, team_name in team_rows:
            teams_of.setdefault(invitation_id, []).append(team_name)
        return [
            InvitationRow(
                invitation_id=int(row["id"]),
                role=InvitedRole(row["role"]),
                team_names=tuple(teams_of.get(row["id"], ())),
                expires_at=row["expires_at"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def contents(self) -> WorkspaceContents:
        """5本（リーグ・チーム・選手・試合の数と世界の台帳）。件数によらない。"""
        scope = WorldScope.real(self._workspace_id)
        worlds = worlds_in(self._workspace_id).values_list("id", "name", "owner__username")
        return WorkspaceContents(
            league_count=leagues_in(scope).count(),
            team_count=teams_in(scope).count(),
            player_count=players_in(scope).count(),
            game_count=games_in(scope, stages=StageFilter.ALL_STAGES).count(),
            worlds=tuple(
                WorkspaceWorldRow(world_id=world_id, name=name, owner_name=owner_name)
                for world_id, name, owner_name in worlds
            ),
        )


class DjangoInvitationPreviewQuery:
    """InvitationPreviewQuery の Django ORM 実装。トークンから招待とそのワークスペースを引く台帳（W4。#80）。

    範囲を取らない（ワークスペースが決まる前に、トークンだけから引く）。読むのは招待・そのワークスペースの名前と key・
    担当チームの名前・開いた人がメンバーかどうかだけで、中のデータ（リーグ・試合など）は読まない。
    使えるかの判定（期限・担当チームの有無）は domain の `Invitation` に任せる（受諾と同じ規則）。
    """

    def preview(self, token: str, user_id: int | None, now: datetime) -> InvitationPreview:
        row = (
            orm_models.WorkspaceInvitation.objects.filter(token_digest=invitation_digest(token))
            .values(
                "id",
                "workspace_id",
                "token_digest",
                "role",
                "expires_at",
                "workspace__key",
                "workspace__name",
                "workspace__owner_id",
                "workspace__visibility",
            )
            .first()
        )
        if row is None:
            raise InvalidInvitation(INVITATION_UNAVAILABLE)
        workspace_id = int(row["workspace_id"])
        real_teams = teams_in(WorldScope.real(workspace_id))
        teams = list(
            orm_models.WorkspaceInvitation.teams.through.objects.filter(
                workspaceinvitation_id=row["id"], team__in=real_teams
            )
            .order_by("team__display_order", "team__name", "team_id")
            .values_list("team_id", "team__name")
        )
        try:
            invitation = Invitation(
                id=int(row["id"]),
                workspace_id=workspace_id,
                token_digest=row["token_digest"],
                role=InvitedRole(row["role"]),
                team_ids=frozenset(team_id for team_id, _ in teams),
                expires_at=row["expires_at"],
            )
        except (InvalidInvitation, ValueError):
            # 担当チームがすべて消された「担当チームを編集」の招待は、もう使えない（無い招待と同じ扱い）
            raise InvalidInvitation(INVITATION_UNAVAILABLE) from None
        if invitation.is_expired(now):
            raise InvalidInvitation(INVITATION_UNAVAILABLE)
        return InvitationPreview(
            workspace_key=row["workspace__key"],
            workspace_name=row["workspace__name"],
            role=invitation.role,
            team_names=tuple(name for _, name in teams),
            expires_at=invitation.expires_at,
            is_member=self._is_member(
                workspace_id=workspace_id,
                owner_id=int(row["workspace__owner_id"]),
                visibility=Visibility(row["workspace__visibility"]),
                real_teams=real_teams,
                user_id=user_id,
            ),
        )

    @staticmethod
    def _is_member(
        *,
        workspace_id: int,
        owner_id: int,
        visibility: Visibility,
        real_teams: QuerySet[orm_models.Team],
        user_id: int | None,
    ) -> bool:
        """開いた人が既にメンバーか（役割の決め方は `WorkspaceRole.of`）。未ログイン・持ち主はクエリを読まない。"""
        if user_id is None:
            return False
        is_editor = (
            user_id != owner_id
            and orm_models.WorkspaceEditor.objects.filter(workspace_id=workspace_id, user_id=user_id).exists()
        )
        manages_a_team = user_id != owner_id and not is_editor and real_teams.filter(managers__id=user_id).exists()
        return WorkspaceRole.of(
            owner_id=owner_id,
            visibility=visibility,
            user_id=user_id,
            is_editor=is_editor,
            manages_a_team=manages_a_team,
        ).is_member


class DjangoGameListQuery:
    """GameListQuery の Django ORM 実装。試合一覧に必要な値だけを取得する。

    一覧に要るのは日付・チーム名・スコアだけなので、集約（Game）を組み立てない。
    集約経由だと1試合ごとに打撃・投球・イニングスコアの明細まで読むため、
    件数が増えると一覧が開かなくなる。

    範囲（`WorldScope`）を必須で受け取り、読み出しはすべて SQL でその世界の試合に絞る。
    **読むのは公式戦だけ**（一覧・順位・規定の試合数・年の選択肢。ポストシーズンの試合は勝ち上がりの表から開く）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def _rows(
        self,
        *,
        year: int | None = None,
        team_id: int | None = None,
        month: int | None = None,
        league_id: int | None = None,
        after: date | None = None,
        through: date | None = None,
    ) -> QuerySet[orm_models.Game]:
        """絞り込みは SQL 側で行う。取得後に Python で捨てると件数ぶん無駄になる。"""
        rows = games_in(self._scope, stages=StageFilter.REGULAR_ONLY).select_related("home_team", "away_team")
        if year is not None:
            rows = rows.filter(year=year)
        if league_id is not None:
            # どちらかのチームが所属していれば、そのリーグの日程に含める
            # （リーグをまたぐ対戦も、両リーグの日程に現れる）
            rows = rows.filter(Q(home_team__league_id=league_id) | Q(away_team__league_id=league_id))
        if team_id is not None:
            rows = rows.filter(Q(home_team_id=team_id) | Q(away_team_id=team_id))
        if month is not None:
            rows = rows.filter(played_on__month=month)
        if after is not None:
            rows = rows.filter(played_on__gt=after)
        if through is not None:
            rows = rows.filter(played_on__lte=through)
        return rows

    def list_rows(
        self,
        *,
        year: int | None = None,
        team_id: int | None = None,
        month: int | None = None,
        league_id: int | None = None,
        after: date | None = None,
        through: date | None = None,
    ) -> list[GameRow]:
        rows = _with_recorded(
            self._rows(
                year=year, team_id=team_id, month=month, league_id=league_id, after=after, through=through
            ).order_by("-played_on", "-id")
        )
        return [
            GameRow(
                id=row.id,
                year=row.year,
                played_on=row.played_on,
                home_team_id=row.home_team_id,
                home_team_name=row.home_team.name,
                away_team_id=row.away_team_id,
                away_team_name=row.away_team.name,
                home_score=row.home_score,
                away_score=row.away_score,
                # 勝敗の判定はドメインの関数が唯一の出典。結果の文言は GameRow が持つ。
                # 未記録の試合は 0-0 でも引分ではないので、勝者も付けない
                winner_team_id=(
                    winning_team_id(row.home_team_id, row.away_team_id, row.home_score, row.away_score)
                    if row.recorded  # type: ignore[attr-defined]  # annotate(recorded) で足した属性
                    else None
                ),
                is_recorded=row.recorded,  # type: ignore[attr-defined]  # annotate(recorded) で足した属性
            )
            for row in rows
        ]

    def list_for_standings(self, *, year: int | None = None) -> list[Game]:
        """順位表の計算に渡す試合。**明細は読まない**。

        順位は得点と対戦カードだけで決まるので、打撃・投球・イニングスコアは
        要らない。リポジトリの find_all() は集約として明細まで揃えるため、
        順位表のためだけに呼ぶと件数ぶん無駄になる（3480試合で3.5秒かかった）。
        戻り値は成績を持たない Game なので、順位・勝敗の集計にだけ使う。

        **未記録の試合も返す**（直近の試合の表示に要る）。ただし明細を読まないので
        `Game.is_recorded` は自力で判定できない。記録済みかどうかは SQL で調べて
        `recorded_hint` に持たせる。順位・勝敗の集計はドメインサービスが未記録を数えない。
        """
        rows = _with_recorded(games_in(self._scope, stages=StageFilter.REGULAR_ONLY))
        if year is not None:
            rows = rows.filter(year=year)
        return [
            Game(
                recorded_hint=row.recorded,  # type: ignore[attr-defined]  # annotate(recorded) で足した属性
                read_only=True,
                id=row.id,
                season=Season(row.year),
                played_on=row.played_on,
                home_team_id=row.home_team_id,
                away_team_id=row.away_team_id,
                stage=GameStage.from_label(row.stage),
                home_score=row.home_score,
                away_score=row.away_score,
            )
            for row in rows
        ]

    def list_for_player(self, team_id: int, player_id: int) -> list[Game]:
        """選手がそのチームで出場した試合（そのチームの打撃か投球の明細がある試合）。試合日の古い順。

        **その選手の打撃・投球の明細だけ**を持つ（相手や他の選手の明細・イニングスコアは読まない）。
        選手ページの年度別・月別の成績と試合ごとの記録はこの選手の明細だけで足りる。チームの試合を
        明細ごと全シーズンぶん組み立てると、シーズンが増えるほど遅くなる。参照専用で、保存しない。
        チームは明細のチームで引く（試合のホームかビジターで引くと、年の途中で移った選手の、移る前の球団と
        移った先の球団の対戦が両方に入る。#396）。
        """
        in_team = Q(team_id=team_id)
        in_scope = game_rows_condition("game", self._scope, stages=StageFilter.REGULAR_ONLY)
        batting = orm_models.GameBattingLine.objects.filter(in_scope, in_team, player_id=player_id).select_related(
            "game"
        )
        pitching = orm_models.GamePitchingLine.objects.filter(in_scope, in_team, player_id=player_id).select_related(
            "game"
        )

        games: dict[int, Game] = {}

        def game_of(row: orm_models.Game) -> Game:
            if row.id not in games:
                games[row.id] = Game(
                    recorded_hint=True,  # 明細がある試合は記録済み
                    read_only=True,
                    id=row.id,
                    season=Season(row.year),
                    played_on=row.played_on,
                    home_team_id=row.home_team_id,
                    away_team_id=row.away_team_id,
                    stage=GameStage.from_label(row.stage),
                    home_score=row.home_score,
                    away_score=row.away_score,
                )
            return games[row.id]

        for batting_row in batting:
            game_of(batting_row.game).batting.append(game_batting_of(batting_row))
        for pitching_row in pitching:
            game_of(pitching_row.game).pitching.append(game_pitching_of(pitching_row))
        return sorted(games.values(), key=lambda game: (game.played_on, game.id or 0))

    def list_seasons(self, *, league_id: int | None = None, recorded_only: bool = False) -> list[int]:
        """試合のある年を新しい順に。"""
        rows = games_in(self._scope, stages=StageFilter.REGULAR_ONLY)
        if league_id is not None:
            rows = rows.filter(Q(home_team__league_id=league_id) | Q(away_team__league_id=league_id))
        if recorded_only:
            rows = rows.filter(recorded_games_filter())
        # order_by() で既定の並び（試合日・id）を外す。外さないと、並びの列まで DISTINCT の対象になり、
        # 試合の数だけ同じ年が返る
        return sorted(rows.order_by().values_list("year", flat=True).distinct(), reverse=True)

    def count_by_team(self, *, year: int | None = None) -> dict[int, int]:
        """チームid → 試合数。規定打席・規定投球回の基準になる。

        数えるだけなので試合を1件も組み立てない。ホームとビジターで別に数えて
        足す（1試合は両チームの1試合として数える）。未記録の試合は数えない
        （規定打席・規定投球回は、実際に行われた試合の数で決まる）。
        """
        rows = games_in(self._scope, stages=StageFilter.REGULAR_ONLY).filter(recorded_games_filter())
        if year is not None:
            rows = rows.filter(year=year)

        counts: dict[int, int] = {}
        for field in ("home_team_id", "away_team_id"):
            for entry in rows.values(field).annotate(played=Count("id")):
                counts[entry[field]] = counts.get(entry[field], 0) + entry["played"]
        return counts

    def list_months(
        self, *, year: int | None = None, team_id: int | None = None, league_id: int | None = None
    ) -> list[int]:
        """その絞り込みで試合がある月を昇順に。

        月の切り出しは SQL 側で行う。1シーズンで千件を超えるため、
        全部の試合日を持ってきて Python で数えると月を割る意味が薄れる。
        """
        rows = self._rows(year=year, team_id=team_id, league_id=league_id)
        # dates() は月ごとに1つの日付を SQL 側で重複なく返す（返るのは最大12件）
        return sorted({date.month for date in rows.dates("played_on", "month")})

    def latest_year(self) -> int | None:
        """最新シーズン。一覧の既定に使う。"""
        seasons = self.list_seasons()
        return seasons[0] if seasons else None


class DjangoPennantActivityQuery:
    """PennantActivityQuery の Django ORM 実装。期間の見どころを、明細の SQL 集計で読む。

    読む行は範囲（`WorldScope`）の中の、対象の試合・球団・期間に絞る。集約は組み立てない。
    期間の集計は公式戦だけ（試合の見どころは渡された試合の id で決まるので区分を問わない）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def game_notes(self, game_ids: Sequence[int]) -> dict[int, GameNote]:
        ids = list(game_ids)
        if not ids:
            return {}
        # 渡された試合の id で決まるので、区分では絞らない（ポストシーズンの試合にも同じ見どころが付けられる）
        in_scope = game_rows_condition("game", self._scope, stages=StageFilter.ALL_STAGES)
        decided: dict[int, dict[str, str]] = {}
        pitching = (
            orm_models.GamePitchingLine.objects.filter(in_scope, game_id__in=ids)
            .filter(Q(wins__gt=0) | Q(losses__gt=0) | Q(saves__gt=0))
            .order_by("game_id", "appearance_order")
            .values_list("game_id", "player__name", "wins", "losses", "saves")
        )
        for game_id, name, wins, losses, saves in pitching:
            entry = decided.setdefault(game_id, {})
            if wins:
                entry["win"] = name
            if losses:
                entry["loss"] = name
            if saves:
                entry["save"] = name

        hitters: dict[int, list[str]] = {}
        batting = (
            orm_models.GameBattingLine.objects.filter(in_scope, game_id__in=ids, home_runs__gt=0)
            .order_by("game_id", "team_id", "batting_order", "slot_sequence")
            .values_list("game_id", "player__name", "home_runs")
        )
        for game_id, name, home_runs in batting:
            hitters.setdefault(game_id, []).append(name if home_runs == 1 else f"{name}（{home_runs}本）")

        return {
            game_id: GameNote(
                game_id=game_id,
                winning_pitcher=decided.get(game_id, {}).get("win", ""),
                losing_pitcher=decided.get(game_id, {}).get("loss", ""),
                save_pitcher=decided.get(game_id, {}).get("save", ""),
                home_runs=tuple(hitters.get(game_id, ())),
            )
            for game_id in sorted(decided.keys() | hitters.keys())
        }

    def batting_between(self, team_id: int, *, after: date, through: date) -> list[PeriodBatting]:
        # 合計と率は BattingLine が出典。ここは内訳（打数・単打・二塁打…）を選手ごとに足すだけ
        games = Q(team_id=team_id) & Q(game__played_on__gt=after, game__played_on__lte=through)
        totals = batting_totals(self._scope, stages=StageFilter.REGULAR_ONLY, games=games)
        names = dict(orm_models.Player.objects.filter(id__in=list(totals)).values_list("id", "name"))
        return [
            PeriodBatting(player_id=player_id, name=names[player_id], batting=line)
            for player_id, line in sorted(totals.items())
        ]

    def pitching_between(self, team_id: int, *, after: date, through: date) -> list[PeriodPitching]:
        rows = (
            orm_models.GamePitchingLine.objects.filter(
                game_rows_condition("game", self._scope, stages=StageFilter.REGULAR_ONLY),
                game__played_on__gt=after,
                game__played_on__lte=through,
                # 明細のチームで引く（今の在籍で引くと、期間の途中で移った投手の移る前の登板まで入る。#396）
                team_id=team_id,
            )
            .values("player_id", "player__name")
            .annotate(wins=Sum("wins"), losses=Sum("losses"), saves=Sum("saves"))
            .order_by("player_id")
        )
        return [
            PeriodPitching(
                player_id=row["player_id"],
                name=row["player__name"],
                wins=row["wins"] or 0,
                losses=row["losses"] or 0,
                saves=row["saves"] or 0,
            )
            for row in rows
        ]


class DjangoTeamListQuery:
    """TeamListQuery の Django ORM 実装。チーム一覧に必要な値だけを取得する。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def list_summaries(self) -> list[TeamSummary]:
        rows = (
            teams_in(self._scope)
            # 本拠地は範囲の球場だけを結合する（範囲の外の球場は本拠地なしとして読む）
            .annotate(
                stadium=home_stadium_in(self._scope),
                # 在籍中＝退団年が空の在籍
                active_player_count=Count("stints", filter=Q(stints__to_year__isnull=True)),
            )
            # 管理画面で手動設定した表示順を既定にする
            .order_by("display_order", "name")
            .values("id", "name", "league_id", "league__name", "active_player_count", "stadium__name", "stadium__city")
        )
        return [
            TeamSummary(
                id=row["id"],
                name=row["name"],
                league_id=row["league_id"],
                league_name=row["league__name"],
                player_count=row["active_player_count"],
                stadium_name=row["stadium__name"] or "",
                # 所在地は球場から取る。チーム側には持たせない
                city=row["stadium__city"] or "",
            )
            for row in rows
        ]


class DjangoHomeStadiumQuery:
    """HomeStadiumQuery の Django ORM 実装。範囲（`WorldScope`）の中の球団と、範囲の球場だけを引く。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def home_stadium_of(self, team_id: int) -> HomeStadium | None:
        row = (
            teams_in(self._scope)
            .filter(id=team_id)
            .annotate(stadium=home_stadium_in(self._scope))
            .values("stadium__name", "stadium__capacity")
            .first()
        )
        if row is None or row["stadium__name"] is None:
            return None
        return HomeStadium(name=row["stadium__name"], capacity=row["stadium__capacity"])


class DjangoWorldSummaryQuery:
    """WorldSummaryQuery の Django ORM 実装。世界の台帳を、ワークスペース（必須）で絞って読む。

    世界の数にかかわらず、一定のクエリ数（世界・最後の試合日・次の対戦の日・リーグの4本。一覧は球団ごとの残り試合の2本と
    ほかのワークスペースの世界の id は `WorldNotFound`、一覧にも出ない。
    ドラフト会議の記録の1本が加わる）で読む。
    """

    def __init__(self, workspace_id: int) -> None:
        self._workspace_id = workspace_id

    def get(self, world_id: int) -> WorldSummary:
        rows = self._read(world_id=world_id)
        if not rows:
            raise WorldNotFound(f"世界が見つかりません（id={world_id}）。")
        return rows[0]

    def list_all(self) -> list[WorldSummary]:
        return self._read(with_remaining=True)

    def _read(self, *, world_id: int | None = None, with_remaining: bool = False) -> list[WorldSummary]:
        """このワークスペースの世界（`world_id` を渡せばその1つだけ）の見出しを読む。

        世界の行は**ここで必ず** `worlds_in(このワークスペース)` から引く（呼ぶ側に QuerySet を渡させない）。
        `*_in_worlds` はワークスペースを見ないので、渡す id がこの行から来ることを形で守る。
        """
        worlds = worlds_in(self._workspace_id)
        if world_id is not None:
            worlds = worlds.filter(id=world_id)
        rows = list(worlds.select_related("managed_team"))
        ids = [row.id for row in rows]
        # order_by() で既定の並びを外す（外さないと、並びの列が GROUP BY に入って世界ごとにまとまらない）
        # 最後の試合日（世界の今日）はポストシーズンの試合も含めて決まる。同じ集計で、ポストシーズンの試合が
        # あるか（世界バーの「ポストシーズン」の出し分け）も読む（クエリを足さない）
        last_played: dict[int, date] = {}
        played_postseason: set[int] = set()
        for world_id, last, last_postseason in (
            games_in_worlds(ids, stages=StageFilter.ALL_STAGES)
            .order_by()
            .values_list("home_team__league__world_id")
            .annotate(
                last=Max("played_on"),
                last_postseason=Max("played_on", filter=Q(stage=GameStage.POSTSEASON.value)),
            )
        ):
            last_played[world_id] = last
            if last_postseason is not None:
                played_postseason.add(world_id)
        next_fixture = dict(
            fixtures_in_worlds(ids).order_by().values_list("home_team__league__world_id").annotate(first=Min("date"))
        )
        # 球団ごとの未消化の試合数（優勝争いの残り試合）。ホームとビジターを別々に数えて足す。
        # 世界の一覧だけが使うので、1つの世界を読む `get` では読まない
        remaining: dict[int, dict[int, int]] = {}
        if with_remaining:
            fixtures = fixtures_in_worlds(ids).order_by()
            for side in ("home_team", "visitor_team"):
                counted = fixtures.values_list("home_team__league__world_id", side).annotate(count=Count("id"))
                for world_id, team_id, count in counted:
                    teams = remaining.setdefault(world_id, {})
                    teams[team_id] = teams.get(team_id, 0) + count
        # ドラフト会議の記録がある年（始めてから締めるまで。世界の一覧の「ドラフト会議中」。#298 D4）。
        # 会議は再生しない（世界ごとに数百ミリ秒かかる）。一覧だけが使う
        draft_year: dict[int, int] = {}
        if with_remaining:
            draft_year = dict(drafts_in_worlds(ids).values_list("world_id", "year"))
        first_league: dict[int, int] = {}
        leagues = leagues_in_worlds(ids).order_by("display_order", "name").values_list("world_id", "id")
        for world_id, league_id in leagues:
            first_league.setdefault(world_id, league_id)
        return [
            WorldSummary(
                world_id=row.id,
                name=row.name,
                start_year=row.start_year,
                managed_team_id=row.managed_team_id,
                managed_team_name=row.managed_team.name if row.managed_team is not None else "",
                default_league_id=(
                    row.managed_team.league_id if row.managed_team is not None else first_league.get(row.id)
                ),
                last_played_on=last_played.get(row.id),
                next_fixture_on=next_fixture.get(row.id),
                owner_id=row.owner_id,
                remaining_by_team=remaining.get(row.id, {}),
                postseason_format=PostseasonFormat(row.postseason_format),
                played_postseason=row.id in played_postseason,
                draft_year=draft_year.get(row.id),
            )
            for row in rows
        ]


class DjangoSeasonPlayingTimeQuery:
    """SeasonPlayingTimeQuery の Django ORM 実装。範囲（`WorldScope`）の中の、その年の公式戦だけを数える。

    打席数は打撃の合計の `BattingLine.plate_appearances`（打撃妨害・走塁妨害は含まない）、アウト数は
    投球回の合計（5.2 = 17アウトの換算は `InningsPitched` が出典）。どちらも
    `plate_appearances_and_outs_by_year` が年をまとめて1回ずつ集計する。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def for_year(self, year: int) -> dict[int, PlayingTime]:
        return self.for_years([year])[year]

    def for_years(self, years: Collection[int]) -> dict[int, dict[int, PlayingTime]]:
        found = plate_appearances_and_outs_by_year(self._scope, stages=StageFilter.REGULAR_ONLY, years=years)
        return {
            year: {
                player_id: PlayingTime(plate_appearances=appearances, outs=outs)
                for player_id, (appearances, outs) in players.items()
            }
            for year, players in found.items()
        }


class DjangoPostseasonQuery:
    """PostseasonQuery の Django ORM 実装。範囲（`WorldScope`）の中の試合を、区分を分けて読む。

    結果はポストシーズンの試合だけ、最後の公式戦の日は公式戦だけから取る。集約は組み立てず、
    日付・2球団・得点だけを `values_list` で読む（勝ち負けの出典は `winning_team_id`）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def results(self, year: int) -> list[PostseasonResult]:
        # 結果への写し方（勝者の導き方）は `PostseasonGameRow.result` の1か所
        return [game.result for game in self.games(year)]

    def games(self, year: int) -> list[PostseasonGameRow]:
        return [row for _, row in self._rows(year=year)]

    def results_by_year(self, years: Collection[int]) -> dict[int, list[PostseasonResult]]:
        wanted = sorted(set(years))
        by_year: dict[int, list[PostseasonResult]] = {}
        if not wanted:
            return by_year
        for year, row in self._rows(year__in=wanted):
            by_year.setdefault(year, []).append(row.result)
        return by_year

    def _rows(self, **years: object) -> list[tuple[int, PostseasonGameRow]]:
        """ポストシーズンの試合（年と行。日付の順）。`years` は年の条件（`year=` か `year__in=`）。"""
        rows = (
            games_in(self._scope, stages=StageFilter.POSTSEASON_ONLY)
            .filter(**years)
            .order_by("played_on", "id")
            .values_list("year", "id", "played_on", "home_team_id", "away_team_id", "home_score", "away_score")
        )
        return [
            (
                year,
                PostseasonGameRow(
                    game_id=game_id,
                    played_on=played_on,
                    home_team_id=home,
                    away_team_id=away,
                    home_score=home_score,
                    away_score=away_score,
                ),
            )
            for year, game_id, played_on, home, away, home_score, away_score in rows
        ]

    def years(self) -> list[int]:
        return list(
            games_in(self._scope, stages=StageFilter.POSTSEASON_ONLY)
            .order_by("-year")
            .values_list("year", flat=True)
            .distinct()
        )

    def last_regular_date(self, year: int) -> date | None:
        last: date | None = (
            games_in(self._scope, stages=StageFilter.REGULAR_ONLY)
            .filter(year=year)
            .aggregate(last=Max("played_on"))["last"]
        )
        return last


class DjangoPostseasonStatsQuery:
    """PostseasonStatsQuery の Django ORM 実装。範囲（`WorldScope`）の中の、その年のポストシーズンの試合だけを数える。

    集計の式は公式戦の成績と同じ（`batting_totals`・`pitching_totals`・`game_counts` に区分 `POSTSEASON_ONLY`）。
    在籍の行から DTO への写し方（背番号・契約区分の年ごとの導出）は `DjangoPlayerStatsQuery` と共有する。
    在籍は出場した選手の分だけ読む（世界の全選手の在籍を組み立てない）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def list_players(self, year: int) -> list[ActivePlayerStats]:
        stages = StageFilter.POSTSEASON_ONLY
        games = Q(game__year=year)
        counts = game_counts(self._scope, stages=stages, games=games)
        played, pitched = counts
        appeared = sorted(played.keys() | pitched.keys())
        if not appeared:
            return []
        batting = batting_totals(self._scope, stages=stages, games=games)
        pitching = pitching_totals(self._scope, stages=stages, games=games)
        stints = stints_in(self._scope).filter(period_covering(year), player_id__in=appeared)
        rows = DjangoPlayerStatsQuery._one_per_player(DjangoPlayerStatsQuery._ordered(stints))
        return DjangoPlayerStatsQuery._to_stats(rows, year, batting, pitching, counts)


_OFFSEASON_STINT_FIELDS = (
    "player_id",
    "player__name",
    "player__position",
    "player__birth_date",
    "player__is_foreign_player",
    "player__foreign_background",
    "player__high_school",
    "player__university",
    "player__corporate_team",
    "player__draft_year",
    "player__draft_round",
    "player__is_development_draft",
    "team_id",
    "team__name",
    "team__league_id",
    "number",
    "left_via",
    "signed_as",
    "promoted_year",
    "number_before_promotion",
)


class DjangoOffseasonQuery:
    """OffseasonQuery の Django ORM 実装。範囲（`WorldScope`）の在籍と能力を `values()` で読む（集約は組み立てない）。

    能力の行は `DjangoRatingsRepository`（能力の行 ↔ 値オブジェクトの変換の出典）で読む。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def has_ratings(self, year: int) -> bool:
        return ratings_in(self._scope).filter(year=year).exists()

    def facts(self, year: int) -> OffseasonFacts:
        ratings = DjangoRatingsRepository(self._scope)
        before = {item.player_id: item.ratings for item in ratings.find_by_year(year)}
        after = {item.player_id: item.ratings for item in ratings.find_by_year(year + 1)}

        def players(rows: Iterable[dict[str, Any]]) -> tuple[OffseasonPlayerFact, ...]:
            # 球団ごとに背番号順。背番号は文字列の列なので SQL では並べられず、`JerseyNumber.sort_key` で並べる
            ordered = sorted(
                rows, key=lambda row: (row["team_id"], JerseyNumber(row["number"]).sort_key, row["player_id"])
            )
            return tuple(self._fact(row, before, after, year=year) for row in ordered)

        stints = stints_in(self._scope)

        def midseason(kind: RegistrationKind) -> Exists:
            # 翌年の期中の登録（登録日のある在籍。昇格は #170 P3a、獲得は #169 F3）
            return Exists(
                midseason_registrations_in(self._scope).filter(
                    team_id=OuterRef("team_id"),
                    player_id=OuterRef("player_id"),
                    registered_on__year=year + 1,
                    kind=kind.value,
                )
            )

        retired = stints.filter(to_year=year).values(*_OFFSEASON_STINT_FIELDS)
        # オフに加わった選手（新人と獲得した外国人）。翌年の期中に獲得した外国人は、加入年が同じでもオフの獲得ではない
        rookies = stints.filter(from_year=year + 1).exclude(midseason(RegistrationKind.SIGNING))
        rookies = rookies.values(*_OFFSEASON_STINT_FIELDS)
        # 翌年も在籍し、前の年から居た選手（新人を除く）。両方の能力がある選手だけが能力の変化を持つ
        staying = stints.filter(period_covering(year + 1), from_year__lte=year).values(*_OFFSEASON_STINT_FIELDS)
        # オフの昇格（#170）: 締める年より前から在籍し、翌年の年で育成から支配下に上がった在籍
        # 翌年の期中に支配下に登録した在籍は、昇格の年が同じでもオフの昇格ではない
        promoted = (
            stints.filter(promoted_year=year + 1, from_year__lte=year)
            .exclude(midseason(RegistrationKind.PROMOTION))
            .values(*_OFFSEASON_STINT_FIELDS)
        )
        leagues = leagues_in(self._scope).order_by("id").values_list("id", "name")
        teams = teams_in(self._scope).order_by("id").values_list("id", "name", "league_id")
        return OffseasonFacts(
            leagues=tuple(LeagueOption(id=league_id, name=name) for league_id, name in leagues),
            retired=players(retired),
            rookies=players(rookies),
            retained=tuple(fact for fact in players(staying) if fact.before and fact.after),
            promoted=players(promoted),
            teams=tuple(OffseasonTeam(id=team_id, name=name, league_id=league) for team_id, name, league in teams),
            lotteries=self._lotteries(year),
        )

    def _lotteries(self, year: int) -> tuple[DraftLotteryRecord, ...]:
        """その年の指名の抽選（抽選1本・入札1本）。年は指名された選手の指名の年（記録は年を持たない）。"""
        lotteries = list(
            draft_lotteries_in(self._scope)
            .filter(player__draft_year=year)
            .order_by("player_id")
            .values_list("id", "player_id", "attempt")
        )
        bidders: dict[int, list[int]] = {}
        for lottery_id, team_id in orm_models.PennantDraftLotteryBid.objects.filter(
            lottery_id__in=[lottery_id for lottery_id, _, _ in lotteries]
        ).values_list("lottery_id", "team_id"):
            bidders.setdefault(lottery_id, []).append(team_id)
        return tuple(
            DraftLotteryRecord(player_id=player_id, attempt=attempt, bidder_ids=tuple(bidders.get(lottery_id, ())))
            for lottery_id, player_id, attempt in lotteries
        )

    @staticmethod
    def _fact(
        row: dict[str, Any],
        before: Mapping[int, BatterRatings | PitcherRatings],
        after: Mapping[int, BatterRatings | PitcherRatings],
        *,
        year: int,
    ) -> OffseasonPlayerFact:
        player_id = row["player_id"]
        # 締める年の契約区分（判定の出典は domain の `ContractStatus.in_year`）。昇格した選手は締める年は育成
        signed_as = ContractStatus.from_label(row["signed_as"])
        return OffseasonPlayerFact(
            player_id=player_id,
            name=row["player__name"],
            position=Position.from_label(row["player__position"]),
            team_id=row["team_id"],
            team_name=row["team__name"],
            league_id=row["team__league_id"],
            number=row["number"],
            profile=Profile(
                birth_date=row["player__birth_date"],
                high_school=row["player__high_school"],
                university=row["player__university"],
                corporate_team=row["player__corporate_team"],
                is_foreign_player=row["player__is_foreign_player"],
                foreign_background=ForeignBackground.from_label(row["player__foreign_background"]),
                draft=draft_of(
                    row["player__draft_year"],
                    row["player__draft_round"],
                    is_development=row["player__is_development_draft"],
                ),
            ),
            before=before.get(player_id),
            after=after.get(player_id),
            # 空（None・空文字）は不明（経路を記録する前に締めた年・実データ）
            left_via=DepartureRoute.from_label(row["left_via"]) if row["left_via"] else None,
            was_development=ContractStatus.in_year(signed_as, row["promoted_year"], year)
            is ContractStatus.DEVELOPMENTAL,
            number_before_promotion=row["number_before_promotion"] or "",
        )


class DjangoAwardQuery:
    """AwardQuery の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。選手名・球団名は1本の JOIN で読む。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def list_awards(
        self, *, league_id: int | None = None, team_id: int | None = None, player_id: int | None = None
    ) -> list[AwardRow]:
        rows = awards_in(self._scope)
        if league_id is not None:
            rows = rows.filter(league_id=league_id)
        if team_id is not None:
            rows = rows.filter(team_id=team_id)
        if player_id is not None:
            rows = rows.filter(player_id=player_id)
        awards = [
            AwardRow(
                year=row["year"],
                league_id=row["league_id"],
                title=Title(row["title"]),
                player_id=row["player_id"],
                player_name=row["player__name"],
                team_id=row["team_id"],
                team_name=row["team__name"],
                value=row["value"],
            )
            for row in rows.values(
                "year", "league_id", "title", "player_id", "player__name", "team_id", "team__name", "value"
            )
        ]
        return sorted(awards, key=lambda award: award.sort_key)


class DjangoChampionshipQuery:
    """ChampionshipQuery の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。球団名は1本の JOIN で読む。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def list_championships(self) -> list[ChampionshipRow]:
        return [
            ChampionshipRow(year=year, team_id=team_id, team_name=team_name)
            for year, team_id, team_name in championships_in(self._scope)
            .order_by("year", "id")
            .values_list("year", "team_id", "team__name")
        ]


class DjangoAttendanceQuery:
    """AttendanceQuery の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る。1本の GROUP BY で読む（#208 E1）。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def home_totals(self, *, stage: GameStage, year: int | None, team_id: int | None) -> list[HomeAttendance]:
        stages = StageFilter.POSTSEASON_ONLY if stage is GameStage.POSTSEASON else StageFilter.REGULAR_ONLY
        rows = games_in(self._scope, stages=stages).filter(attendance__isnull=False)
        if year is not None:
            rows = rows.filter(year=year)
        if team_id is not None:
            rows = rows.filter(home_team_id=team_id)
        return [
            HomeAttendance(team_id=row["home_team_id"], year=row["year"], games=row["games"], total=row["total"])
            for row in rows.values("home_team_id", "year")
            .annotate(games=Count("id"), total=Sum("attendance"))
            .order_by("year", "home_team_id")
        ]


class DjangoPayrollQuery:
    """PayrollQuery の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る（#40 K1a）。

    在籍（選手の名前・位置・外国人・ドラフトの年を JOIN）と、その年を期間に含む契約の2本で読み、Python で突き合わせる
    （年ごとの在籍は期間の重なりで決まるので、1本の GROUP BY では「契約の無い選手」を数えられない。8リーグの1年で
    約4,000行）。prefetch は使わない。
    """

    _STINT_COLUMNS = (
        "team_id",
        "team__name",
        "player_id",
        "from_year",
        "to_year",
        "signed_as",
        "promoted_year",
        "player__name",
        "player__position",
        "player__is_foreign_player",
        "player__draft_year",
    )

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def members(self, *, years: Collection[int], team_ids: Collection[int]) -> list[PayrollMember]:
        wanted_years, wanted_teams = sorted(set(years)), sorted(set(team_ids))
        if not wanted_years or not wanted_teams:
            return []
        stints = (
            stints_in(self._scope)
            .filter(team_id__in=wanted_teams, from_year__lte=wanted_years[-1])
            .filter(Q(to_year__isnull=True) | Q(to_year__gte=wanted_years[0]))
        )
        return self._members(stints, wanted_years)

    def for_player(self, player_id: int, *, through_year: int) -> list[PayrollMember]:
        stints = stints_in(self._scope).filter(player_id=player_id, from_year__lte=through_year)
        spans = list(stints.values_list("from_year", "to_year"))
        if not spans:
            return []
        first = min(from_year for from_year, _ in spans)
        return self._members(stints, list(range(first, through_year + 1)))

    def _members(self, stints: QuerySet[orm_models.PlayerStint], years: list[int]) -> list[PayrollMember]:
        rows = list(stints.order_by("from_year", "id").values_list(*self._STINT_COLUMNS))
        salaries = self._salaries(stints, years) if rows else {}
        # (年, 球団, 選手) → 行（同じ球団に同じ年に2回在籍しても1人。後の在籍の区分で上書きする）
        found: dict[tuple[int, int, int], PayrollMember] = {}
        for (
            team_id,
            team_name,
            player_id,
            from_year,
            to_year,
            signed_as,
            promoted_year,
            name,
            position,
            is_foreign,
            draft_year,
        ) in rows:
            status = ContractStatus(signed_as)
            for year in years:
                if from_year <= year and (to_year is None or year <= to_year):
                    found[(year, team_id, player_id)] = PayrollMember(
                        team_id=team_id,
                        team_name=team_name,
                        year=year,
                        player_id=player_id,
                        name=name,
                        position=Position.from_label(position),
                        contract=ContractStatus.in_year(status, promoted_year, year),
                        is_foreign=is_foreign,
                        draft_year=draft_year,
                        joined_year=from_year,
                        salary=salaries[(player_id, year)][0] if (player_id, year) in salaries else None,
                        holdout=(player_id, year) in salaries and salaries[(player_id, year)][1],
                    )
        return [found[key] for key in sorted(found)]

    def _salaries(
        self, stints: QuerySet[orm_models.PlayerStint], years: list[int]
    ) -> dict[tuple[int, int], tuple[int, bool]]:
        """(選手, 年) → その年を期間に含む契約の年俸（円）と保留の印（#40 K1c）。選手は在籍の副問い合わせで絞る
        （id を並べない）。"""
        rows = (
            salary_contracts_in(self._scope)
            .filter(player_id__in=stints.values("player_id"), first_year__lte=years[-1], last_year__gte=years[0])
            .values_list("player_id", "first_year", "last_year", "salary", "holdout")
        )
        wanted = set(years)
        return {
            (player_id, year): (salary, holdout)
            for player_id, first_year, last_year, salary, holdout in rows
            for year in range(first_year, last_year + 1)
            if year in wanted
        }


class DjangoClubFinanceQuery:
    """ClubFinanceQuery の Django ORM 実装。範囲（`WorldScope`）を必須で受け取る（#208 E2）。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def stadium_capacities(self, team_ids: Collection[int]) -> dict[int, int | None]:
        # 本拠地は範囲の球場だけを結合する（範囲の外の球場を指す球団は本拠地なし＝None。`home_stadium_in`）
        return dict(
            teams_in(self._scope)
            .filter(id__in=set(team_ids))
            .annotate(stadium=home_stadium_in(self._scope))
            .values_list("id", "stadium__capacity")
        )


class DjangoRatingsHistoryQuery:
    """RatingsHistoryQuery の Django ORM 実装。選手・在籍・能力の3本のクエリだけで読む。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def for_player(self, player_id: int) -> RatingsHistoryFacts | None:
        player = players_in(self._scope).filter(id=player_id).values("birth_date", "is_foreign_player").first()
        if player is None:
            return None
        spans = (
            stints_in(self._scope)
            .filter(player_id=player_id)
            .order_by("from_year")
            .values_list("team_id", "team__name", "from_year", "to_year")
        )
        return RatingsHistoryFacts(
            profile=Profile(
                birth_date=player["birth_date"],
                is_foreign_player=player["is_foreign_player"],
            ),
            spans=tuple(TeamSpan(team_id, name, from_year, to_year) for team_id, name, from_year, to_year in spans),
            ratings=tuple(DjangoRatingsRepository(self._scope).find_by_player(player_id)),
        )


class DjangoClubTenureQuery:
    """ClubTenureQuery の Django ORM 実装。球団の在籍と選手を1本のクエリで読む（選手の人数によらない）。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def for_players(self, team_id: int, player_ids: Sequence[int]) -> dict[int, ClubTenure]:
        if not player_ids:
            return {}
        rows = (
            stints_in(self._scope)
            .filter(team_id=team_id, player_id__in=list(player_ids))
            .select_related("player")
            .order_by("player_id", "from_year")
        )
        result: dict[int, ClubTenure] = {}
        for player_id, group in groupby(rows, key=lambda stint: stint.player_id):
            stints = list(group)
            player = stints[0].player
            result[player_id] = ClubTenure(
                position=Position.from_label(player.position),
                profile=profile_of(player),
                stints=tuple(ClubStint(team_id, stint.from_year, stint.to_year) for stint in stints),
            )
        return result


class DjangoDevelopmentRosterQuery:
    """DevelopmentRosterQuery の Django ORM 実装。球団（リーグの上限）を1本、その年の在籍と選手を1本、
    育成の選手のその球団での在籍を1本で読む（選手の人数によらない）。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def for_team(self, team_id: int, year: int) -> DevelopmentRoster:
        team = teams_in(self._scope).select_related("league").filter(id=team_id).first()
        if team is None:
            raise TeamNotFound(f"球団が見つかりません（id={team_id}）。")
        stints = list(stints_in(self._scope).filter(period_covering(year), team_id=team_id).select_related("player"))
        # その年の区分（判定の出典は domain の `ContractStatus.in_year`。集約の支配下の数え方と同じ）
        development = []
        registered = 0
        for stint in stints:
            status = ContractStatus.in_year(ContractStatus.from_label(stint.signed_as), stint.promoted_year, year)
            if status is ContractStatus.REGISTERED:
                registered += 1
            else:
                development.append(stint)
        development.sort(key=lambda stint: (JerseyNumber(stint.number).sort_key, stint.player_id))
        tenures = DjangoClubTenureQuery(self._scope).for_players(team_id, [stint.player_id for stint in development])
        return DevelopmentRoster(
            team_name=team.name,
            registered_count=registered,
            registered_limit=team.league.registered_player_limit if team.league is not None else None,
            players=tuple(
                DevelopmentPlayerFacts(
                    player_id=stint.player_id,
                    name=stint.player.name,
                    number=stint.number,
                    joined_year=stint.from_year,
                    tenure=tenures[stint.player_id],
                )
                for stint in development
            ),
        )

    def squads(self, year: int) -> tuple[DevelopmentSquad, ...]:
        # 球団（リーグの上限）を1本、その年の在籍と選手の登録位置を1本（球団・選手の人数によらない）
        teams = list(teams_in(self._scope).order_by("id").values_list("id", "league__registered_player_limit"))
        rows = (
            stints_in(self._scope)
            .filter(period_covering(year))
            .order_by("team_id", "player_id")
            .values_list(
                "team_id",
                "player_id",
                "number",
                "signed_as",
                "promoted_year",
                "player__position",
                "player__is_foreign_player",
            )
        )
        registered: dict[int, int] = {}
        foreign: dict[int, int] = {}
        numbers: dict[int, set[str]] = {}
        players: dict[int, list[DevelopmentSquadPlayer]] = {}
        for team_id, player_id, number, signed_as, promoted_year, position, is_foreign in rows:
            numbers.setdefault(team_id, set()).add(number)
            if is_foreign:
                foreign[team_id] = foreign.get(team_id, 0) + 1
            # その年の区分（判定の出典は domain の `ContractStatus.in_year`。`for_team` と同じ）
            status = ContractStatus.in_year(ContractStatus.from_label(signed_as), promoted_year, year)
            if status is ContractStatus.REGISTERED:
                registered[team_id] = registered.get(team_id, 0) + 1
            else:
                players.setdefault(team_id, []).append(
                    DevelopmentSquadPlayer(
                        player_id=player_id, position=Position.from_label(position), is_foreign=is_foreign
                    )
                )
        return tuple(
            DevelopmentSquad(
                team_id=team_id,
                registered_count=registered.get(team_id, 0),
                registered_limit=limit,
                numbers=frozenset(numbers.get(team_id, ())),
                foreign_count=foreign.get(team_id, 0),
                players=tuple(players.get(team_id, ())),
            )
            for team_id, limit in teams
        )


def _contract_facts(stint: orm_models.PlayerStint) -> ContractFacts:
    """在籍の契約の事実（加入時の区分・昇格した年・昇格前の番号）。年ごとの導出はドメインが行う。"""
    return ContractFacts(
        number=stint.number,
        signed_as=ContractStatus.from_label(stint.signed_as),
        promoted_year=stint.promoted_year,
        number_before_promotion=stint.number_before_promotion,
    )


class DjangoTeamAnalysisQuery:
    """TeamAnalysisQuery の Django ORM 実装。戦力分析の材料を固定本数のクエリで集める。

    クエリは在籍・野手の出場・投手の登板・入退団の在籍2本の5本（年の一覧は別に1本）で、選手の数に
    比例しない。集約を組み立てず、数えるだけなので明細の行も Python に持ち込まない。
    在籍と試合は範囲（`WorldScope`）の中だけを読む（明細はその球団・その選手で絞るので範囲の外に出ない）。
    試合は公式戦だけ（起用も FA の日数もポストシーズンを数えない。日数は公式戦の期間で数える）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def list_years(self, team_id: int) -> list[int]:
        # 試合数の数え方（count_by_team）と同じく、記録済みの試合だけ。登録しただけの試合は編成に効かない
        rows = (
            games_in(self._scope, stages=StageFilter.REGULAR_ONLY)
            .filter(recorded_games_filter())
            .filter(Q(home_team_id=team_id) | Q(away_team_id=team_id))
        )
        # 既定の並び（試合日）が DISTINCT に混ざらないよう order_by() で外す
        return sorted(set(rows.order_by().values_list("year", flat=True)), reverse=True)

    def _moves(self, team_id: int, year: int) -> tuple[list[MoveStintRow], list[RelatedStint], list[DeclarationFact]]:
        """入退団の材料。そのチームで加入年か退団年が year の在籍と、その選手の全在籍（他のチームを含む）、FA 宣言。

        3本のクエリで済み、選手の数に比例しない。
        """
        own = sorted(
            stints_in(self._scope)
            .filter(team_id=team_id)
            .filter(Q(from_year=year) | Q(to_year=year))
            .select_related("player")
            .order_by("id"),
            key=lambda s: (JerseyNumber(s.number).sort_key, s.id),
        )
        if not own:
            return [], [], []
        moves = [
            MoveStintRow(
                stint_id=stint.id,
                team_id=stint.team_id,
                player_id=stint.player_id,
                name=stint.player.name,
                contract=_contract_facts(stint),
                position=Position.from_label(stint.player.position),
                from_year=stint.from_year,
                to_year=stint.to_year,
                throws=Handedness.from_label(stint.player.throws),
                bats=Handedness.from_label(stint.player.bats),
                acquired_via=AcquisitionRoute.from_label(stint.acquired_via) if stint.acquired_via else None,
            )
            for stint in own
        ]
        player_ids = {s.player_id for s in own}
        related = [
            RelatedStint(
                stint_id=stint.id,
                player_id=stint.player_id,
                team_id=stint.team_id,
                team_name=stint.team.name,
                from_year=stint.from_year,
                to_year=stint.to_year,
                acquired_via=AcquisitionRoute.from_label(stint.acquired_via) if stint.acquired_via else None,
            )
            for stint in stints_in(self._scope)
            .filter(player_id__in=player_ids)
            .select_related("team")
            .order_by("from_year", "id")
        ]
        declarations = [
            DeclarationFact(player_id=row.player_id, year=row.year, kind=FreeAgencyKind.from_label(row.kind))
            for row in declarations_in(self._scope).filter(player_id__in=player_ids).order_by("year", "id")
        ]
        return moves, related, declarations

    def load(self, team_id: int, year: int) -> TeamAnalysisFacts:
        # 在籍の期間の意味は Stint.covers と同じ（`period_covering` がその SQL 側の写し）
        # 同じ選手の在籍が複数ある年は背番号の小さい方（`JerseyNumber.sort_key`）を採る。背番号は文字列の列で、
        # SQL では背番号順に並べられないので Python で並べる
        stints = sorted(
            stints_in(self._scope)
            .filter(period_covering(year), team_id=team_id)
            .select_related("player", "team__league")
            .order_by("id"),
            key=lambda s: (JerseyNumber(s.number).sort_key, s.id),
        )
        roster: list[AnalysisRosterRow] = []
        registered_limit: int | None = None
        seen: set[int] = set()
        for stint in stints:
            if stint.player_id in seen:
                continue
            seen.add(stint.player_id)
            player = stint.player
            registered_limit = stint.team.league.registered_player_limit
            roster.append(
                AnalysisRosterRow(
                    player_id=player.id,
                    name=player.name,
                    contract=_contract_facts(stint),
                    position=Position.from_label(player.position),
                    birth_date=player.birth_date,
                    throws=Handedness.from_label(player.throws),
                    bats=Handedness.from_label(player.bats),
                    is_foreign_player=player.is_foreign_player,
                    draft=draft_of(player.draft_year, player.draft_round, is_development=player.is_development_draft),
                    high_school=player.high_school,
                    university=player.university,
                    corporate_team=player.corporate_team,
                )
            )
        player_ids = list(seen)
        if not player_ids:
            return TeamAnalysisFacts(roster=[], fielder_usage=[], pitcher_usage=[], moves=[], related_stints=[])

        # 起用は公式戦だけを数える（ポストシーズンは数えない）。明細はその球団・その選手で絞るので区分だけ足す
        regular = stage_condition("game", StageFilter.REGULAR_ONLY)
        # 野手: 明細の行がチームを持つので、そのチームの出場だけを数える。
        # スタメンの意味は GameBatting.is_starter（交代の順が0）と同じ
        fielder_rows = (
            orm_models.GameBattingLine.objects.filter(
                regular, team_id=team_id, game__year=year, player_id__in=player_ids
            )
            .values("player_id", "fielding_position")
            .annotate(games=Count("id"), starts=Count("id", filter=Q(slot_sequence=0)))
            .order_by()
        )
        # 投手: 野手と同じく、明細のチームがそのチームの登板だけを数える（#396）。
        # 先発の意味は pitching_totals と同じ（登板順が1以下）
        pitcher_rows = (
            orm_models.GamePitchingLine.objects.filter(
                regular, team_id=team_id, game__year=year, player_id__in=player_ids
            )
            .values("player_id")
            .annotate(games=Count("id"), starts=Count("id", filter=Q(appearance_order__lte=1)))
            .order_by()
        )
        moves, related, declarations = self._moves(team_id, year)
        return TeamAnalysisFacts(
            roster=roster,
            fielder_usage=[
                FielderUsage(
                    player_id=row["player_id"],
                    position=FieldingPosition.from_label(row["fielding_position"]),
                    games=row["games"],
                    starts=row["starts"],
                )
                for row in fielder_rows
            ],
            pitcher_usage=[
                PitcherUsage(player_id=row["player_id"], games=row["games"], starts=row["starts"])
                for row in pitcher_rows
            ],
            moves=moves,
            related_stints=related,
            declarations=declarations,
            registered_limit=registered_limit,
        )


class DjangoServiceHistoryQuery:
    """ServiceHistoryQuery の Django ORM 実装。選手の年ごとの出場・在籍の契約・FA 宣言を固定本数のクエリで読む。

    試合・在籍・選手・FA 宣言は範囲（`WorldScope`）の中だけを読む（FA 宣言は `declarations_in` で範囲の選手に絞る）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def load_service_history(self, player_ids: list[int], year: int) -> ServiceHistory:
        """FA の推定の材料。打撃・投球の明細で、選手×年の試合日の最小・最大を集める（2本）。

        チームは問わない（FA 権は選手のキャリア通算）。在籍の契約は1本、記録のある最初の年は1本で、
        選手の数に比例しない。
        """
        spans: dict[tuple[int, int], tuple[date, date]] = {}
        for lines in (orm_models.GameBattingLine.objects, orm_models.GamePitchingLine.objects):
            rows = (
                lines.filter(
                    game_rows_condition("game", self._scope, stages=StageFilter.REGULAR_ONLY),
                    player_id__in=player_ids,
                    game__year__lte=year,
                )
                .values("player_id", "game__year")
                .annotate(first=Min("game__played_on"), last=Max("game__played_on"))
                .order_by()
            )
            for row in rows:
                key = (row["player_id"], row["game__year"])
                known = spans.get(key)
                spans[key] = (
                    min(row["first"], known[0]) if known else row["first"],
                    max(row["last"], known[1]) if known else row["last"],
                )
        stints = [
            PlayerContractStint(
                player_id=stint.player_id,
                from_year=stint.from_year,
                to_year=stint.to_year,
                contract=_contract_facts(stint),
            )
            for stint in stints_in(self._scope).filter(player_id__in=player_ids, from_year__lte=year)
        ]
        return ServiceHistory(
            spans=[
                PlayerYearSpan(player_id=player_id, year=span_year, first_on=first, last_on=last)
                for (player_id, span_year), (first, last) in spans.items()
            ],
            stints=stints,
            declarations=self._declarations(player_ids, year),
            records_from_year=self._records_from_year(),
        )

    def load_fa_subjects(self, player_ids: list[int], through_year: int) -> FaSubjects:
        """選手の属性と最初の在籍の加入年・FA 宣言・記録のある最初の年（4本。選手の数に比例しない）。

        選手と在籍は範囲の中だけを読む（範囲の外の選手は載らない）。
        """
        first_stint_year = {
            row["player_id"]: row["first"]
            for row in stints_in(self._scope)
            .filter(player_id__in=player_ids, from_year__lte=through_year)
            .values("player_id")
            .annotate(first=Min("from_year"))
            .order_by()
        }
        players = (
            players_in(self._scope)
            .filter(id__in=player_ids)
            .only(
                "id",
                "draft_year",
                "draft_round",
                "is_development_draft",
                "is_foreign_player",
                "high_school",
                "university",
                "corporate_team",
            )
        )
        return FaSubjects(
            subjects=[
                FaSubject(
                    player_id=player.id,
                    draft=draft_of(player.draft_year, player.draft_round, is_development=player.is_development_draft),
                    is_foreign_player=player.is_foreign_player,
                    high_school=player.high_school,
                    university=player.university,
                    corporate_team=player.corporate_team,
                    first_stint_year=first_stint_year.get(player.id),
                )
                for player in players
            ],
            declarations=self._declarations(player_ids, through_year),
            records_from_year=self._records_from_year(),
        )

    def _declarations(self, player_ids: list[int], year: int) -> list[DeclarationFact]:
        """範囲の選手の、year 年までの FA 宣言（範囲の外の選手の id を渡されても読まない）。"""
        return [
            DeclarationFact(player_id=row.player_id, year=row.year, kind=FreeAgencyKind.from_label(row.kind))
            for row in declarations_in(self._scope)
            .filter(player_id__in=player_ids, year__lte=year)
            .order_by("player_id", "year")
        ]

    def _records_from_year(self) -> int | None:
        """範囲の中で試合の記録がある最初の年。記録が無ければ None。"""
        recorded = (
            games_in(self._scope, stages=StageFilter.REGULAR_ONLY)
            .filter(recorded_games_filter())
            .order_by()
            .aggregate(first=Min("year"))
        )
        first: int | None = recorded["first"]
        return first


class DjangoSetupQuery:
    """SetupQuery の Django ORM 実装。**実データの範囲だけ**で組み立てる（ペナントの範囲なら `InvalidWorld`）。

    一覧はどれもクエリ1本（行数によらない）。消してよいかの材料の数は、リポジトリの削除と同じ注釈
    （`league_usage`・`team_usage`・`stadium_usage`）で、相関した副問い合わせとして数える
    （多段の prefetch を使わない）。
    チームの本拠地は範囲の球場だけを結合する（`home_stadium_in`。範囲の外の球場を指す行は本拠地なし）。
    """

    def __init__(self, scope: WorldScope) -> None:
        if scope.is_pennant:
            raise InvalidWorld("登録画面は実データの範囲で読みます。ペナントの世界の範囲は渡せません。")
        self._scope = scope

    # --- リーグ ---

    def leagues(self) -> list[LeagueSetupRow]:
        return [self._league_row(row) for row in self._league_rows().order_by("display_order", "name")]

    def league(self, league_id: int) -> LeagueSetupRow:
        row = self._league_rows().filter(id=league_id).first()
        if row is None:
            raise LeagueNotFound(f"リーグが見つかりません（id={league_id}）。")
        return self._league_row(row)

    def _league_rows(self) -> QuerySet[orm_models.League]:
        return leagues_in(self._scope).annotate(**league_usage())

    @staticmethod
    def _league_row(row: orm_models.League) -> LeagueSetupRow:
        return LeagueSetupRow(
            league_id=row.id,
            name=row.name,
            display_order=row.display_order,
            foreign_rules=foreign_rules_from(
                row.foreign_active_limit, row.foreign_active_pitcher_limit, row.foreign_active_batter_limit
            ),
            registered_player_limit=row.registered_player_limit,
            team_count=row.team_count,  # type: ignore[attr-defined]  # 注釈の列は型スタブが知らない
        )

    # --- チーム ---

    _TEAM_COLUMNS = (
        "id",
        "name",
        "league_id",
        "league__name",
        "display_order",
        "stadium__id",
        "stadium__name",
        "stint_count",
        "captaincy_count",
        "game_count",
        "manager_count",
    )

    def teams(self) -> list[TeamSetupRow]:
        rows = self._team_rows().order_by("league__display_order", "league__name", "display_order", "name")
        return [self._team_row(row) for row in rows]

    def team(self, team_id: int) -> TeamSetupRow:
        row = self._team_rows().filter(id=team_id).first()
        if row is None:
            raise TeamNotFound(f"チームが見つかりません（id={team_id}）。")
        return self._team_row(row)

    def _team_rows(self) -> QuerySet[orm_models.Team, dict[str, Any]]:
        return (
            teams_in(self._scope)
            .annotate(stadium=home_stadium_in(self._scope), **team_usage())
            .values(*self._TEAM_COLUMNS)
        )

    @staticmethod
    def _team_row(row: dict[str, Any]) -> TeamSetupRow:
        return TeamSetupRow(
            team_id=row["id"],
            name=row["name"],
            league_id=row["league_id"],
            league_name=row["league__name"],
            display_order=row["display_order"],
            home_stadium_id=row["stadium__id"],
            home_stadium_name=row["stadium__name"],
            stint_count=row["stint_count"],
            captaincy_count=row["captaincy_count"],
            game_count=row["game_count"],
            manager_count=row["manager_count"],
        )

    # --- 球場 ---

    def stadiums(self) -> list[StadiumSetupRow]:
        return [self._stadium_row(row) for row in self._stadium_rows().order_by("name")]

    def stadium(self, stadium_id: int) -> StadiumSetupRow:
        row = self._stadium_rows().filter(id=stadium_id).first()
        if row is None:
            raise StadiumNotFound(f"球場が見つかりません（id={stadium_id}）。")
        return self._stadium_row(row)

    def _stadium_rows(self) -> QuerySet[orm_models.Stadium]:
        return stadiums_in(self._scope).annotate(**stadium_usage(self._scope))

    @staticmethod
    def _stadium_row(row: orm_models.Stadium) -> StadiumSetupRow:
        return StadiumSetupRow(
            stadium_id=row.id,
            name=row.name,
            profile=stadium_profile_of(row),
            real_home_team_count=row.real_home_team_count,  # type: ignore[attr-defined]
            world_home_team_count=row.world_home_team_count,  # type: ignore[attr-defined]
        )


class DjangoPlayerNameQuery:
    """PlayerNameQuery の Django ORM 実装。範囲（`WorldScope`）の選手の名前を1本のクエリで読む。"""

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def names(self) -> frozenset[str]:
        return frozenset(players_in(self._scope).values_list("name", flat=True))


class DjangoStaffQuery:
    """StaffQuery の Django ORM 実装（#210 M1）。範囲（`WorldScope`）を必須で受け取る。1回のクエリで読む。

    元選手から就いた人（#210 M2）の名前・よみ・生年月日は選手から読む（`staff_identity_of`）。後任の出どころの
    材料（同じ人の前の就任の球団・元選手の最後の球団）は副問い合わせで同じクエリに添える。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def for_team(self, team_id: int) -> list[StaffTenureRow]:
        return self._rows(staff_tenures_in(self._scope).filter(team_id=team_id))

    def changed_at(self, year: int) -> list[StaffTenureRow]:
        return self._rows(staff_tenures_in(self._scope).filter(Q(last_year=year) | Q(first_year=year + 1)))

    @staticmethod
    def _rows(rows: QuerySet[orm_models.PennantStaffTenure]) -> list[StaffTenureRow]:
        # 同じ人の、この就任より前の最後の就任の球団（前監督から就いた人の「前○○監督」）
        previous = orm_models.PennantStaffTenure.objects.filter(
            member_id=OuterRef("member_id"), first_year__lt=OuterRef("first_year")
        ).order_by("-first_year")
        # 元選手の最後に在籍した球団（「元○○」）。人は世界の選手だけを指すので、在籍も世界の中
        last_stint = orm_models.PlayerStint.objects.filter(player_id=OuterRef("member__player_id")).order_by(
            "-from_year", "-id"
        )
        annotated = rows.annotate(
            previous_team_name=Subquery(previous.values("team__name")[:1]),
            player_team_name=Subquery(last_stint.values("team__name")[:1]),
        )
        result: list[StaffTenureRow] = []
        for row in annotated.select_related("member__player", "team").order_by("team_id", "first_year", "id"):
            name, name_kana, birth_date = staff_identity_of(row.member)
            result.append(
                StaffTenureRow(
                    member_id=row.member_id,
                    name=name,
                    name_kana=name_kana,
                    birth_date=birth_date,
                    style=staff_style_of(row.member),
                    team_id=row.team_id,
                    team_name=row.team.name,
                    role=StaffRole(row.role),
                    first_year=row.first_year,
                    last_year=row.last_year,
                    left_via=StaffDeparture(row.left_via) if row.left_via else None,
                    player_id=row.member.player_id,
                    previous_team_name=row.previous_team_name or "",
                    player_team_name=row.player_team_name or "",
                )
            )
        return result


class DjangoManagerCandidateQuery:
    """ManagerCandidateQuery の Django ORM 実装（#210 M2）。範囲（`WorldScope`）を必須で受け取る。

    引退した選手（その年までに引退で在籍を閉じた・生年月日が候補の幅の中）を1本で引き、成績は打撃・投球・表彰を
    選手ごとに GROUP BY で1本ずつ集計する。選手は副問い合わせで絞り、大きな IN を作らない（`prefetch_related` なし）。
    """

    def __init__(self, scope: WorldScope) -> None:
        self._scope = scope

    def careers(self, through_year: int, *, born_from: date, born_to: date) -> list[RetiredCareer]:
        retired = (
            stints_in(self._scope)
            .filter(
                left_via=DepartureRoute.RETIRED.value,
                to_year__lte=through_year,
                player__birth_date__gte=born_from,
                player__birth_date__lte=born_to,
            )
            .order_by("player_id")
        )
        rows = list(
            retired.values(
                "player_id",
                "to_year",
                "team_id",
                "player__name",
                "player__name_kana",
                "player__birth_date",
                "player__is_foreign_player",
            )
        )
        if not rows:
            return []
        within = retired.values("player_id")
        regular = stage_condition("game", StageFilter.REGULAR_ONLY)
        # 打席・安打などは成績の値オブジェクト（`BattingLine`）が出典。出場と代打の試合は明細の行数から数える
        batting = batting_totals(self._scope, stages=StageFilter.REGULAR_ONLY, games=Q(player_id__in=within))
        appearances = {
            r["player_id"]: (r["games"], r["pinch"])
            for r in orm_models.GameBattingLine.objects.filter(regular, player_id__in=within)
            .values("player_id")
            .annotate(
                games=Count("id"),
                pinch=Count("id", filter=Q(fielding_position=FieldingPosition.PINCH_HITTER.value)),
            )
            .order_by()
        }
        # 投球回は表記（5.2 = 5回2/3）ごとに集計してから InningsPitched で足す（`pitching_totals` と同じ）
        pitching: dict[int, dict[str, int]] = {}
        for p in (
            orm_models.GamePitchingLine.objects.filter(regular, player_id__in=within)
            .values("player_id", "innings_pitched")
            .annotate(
                lines=Count("id"),
                starts=Count("id", filter=Q(appearance_order__lte=1)),
                wins_sum=Sum("wins"),
                saves_sum=Sum("saves"),
                holds_sum=Sum("holds"),
            )
            .order_by()
        ):
            entry = pitching.setdefault(p["player_id"], dict.fromkeys(("starts", "outs", "relief", "w", "s", "h"), 0))
            entry["starts"] += p["starts"]
            entry["outs"] += InningsPitched.from_notation(p["innings_pitched"]).times(p["starts"]).outs
            entry["relief"] += p["lines"] - p["starts"]
            entry["w"] += p["wins_sum"] or 0
            entry["s"] += p["saves_sum"] or 0
            entry["h"] += p["holds_sum"] or 0
        titles = dict(
            awards_in(self._scope)
            .filter(player_id__in=within)
            .values("player_id")
            .annotate(n=Count("id"))
            .order_by()
            .values_list("player_id", "n")
        )
        # 引退は選手1人に1回（最後の在籍）。念のため同じ選手は最後の在籍だけを使う
        latest = {row["player_id"]: row for row in sorted(rows, key=lambda row: row["to_year"] or 0)}
        careers: list[RetiredCareer] = []
        for player_id, row in sorted(latest.items()):
            bat = batting.get(player_id, BattingLine())
            games_batted, pinch_hit_games = appearances.get(player_id, (0, 0))
            pitch = pitching.get(player_id, {})
            careers.append(
                RetiredCareer(
                    player_id=player_id,
                    name=row["player__name"],
                    name_kana=row["player__name_kana"],
                    birth_date=row["player__birth_date"],
                    is_foreign=row["player__is_foreign_player"],
                    team_id=row["team_id"],
                    retired_year=row["to_year"] or through_year,
                    plate_appearances=bat.plate_appearances,
                    games_batted=games_batted,
                    pinch_hit_games=pinch_hit_games,
                    hits=bat.hits,
                    home_runs=bat.home_runs,
                    stolen_bases=bat.stolen_bases,
                    sacrifice_bunts=bat.sacrifice_bunts,
                    starts=pitch.get("starts", 0),
                    start_outs=pitch.get("outs", 0),
                    relief_appearances=pitch.get("relief", 0),
                    wins=pitch.get("w", 0),
                    saves=pitch.get("s", 0),
                    holds=pitch.get("h", 0),
                    titles=titles.get(player_id, 0),
                )
            )
        return careers
