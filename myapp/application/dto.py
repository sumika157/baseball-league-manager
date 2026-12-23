"""プレゼンテーション層へ渡す読み取り専用のデータ構造。

ドメインオブジェクトをテンプレートへ直接渡すと、画面側からドメインの状態を
変更できてしまう。表示に必要な値だけを持つ DTO に詰め替えて渡す。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from ..domain.entities import jersey_number_in, winning_team_id
from ..domain.pennant.awards import Award
from ..domain.pennant.club_plan import PlanSection
from ..domain.pennant.contract import MAN, Salary, salary_change_label, salary_label
from ..domain.pennant.development import DevelopmentDecision
from ..domain.pennant.draft import DraftRoute
from ..domain.pennant.draft_lottery import DraftLotteryRecord, contest_label
from ..domain.pennant.draft_meeting import DraftActionKind
from ..domain.pennant.draft_order import DraftOrderRule
from ..domain.pennant.draft_record import DraftMeetingStatus
from ..domain.pennant.finance import money_label
from ..domain.pennant.payroll_cap import PAYROLL_CAP_RATE
from ..domain.pennant.postseason import PostseasonFormat, PostseasonResult, PostseasonStatus
from ..domain.pennant.ratings import PlayerRatings
from ..domain.pennant.season import SeasonPhase
from ..domain.pennant.staff import ManagerStyle, StaffDeparture, StaffRole, StaffTenure
from ..domain.pennant.ticket_price import TicketPrice
from ..domain.services.free_agency import SERVICE_DAYS_PER_SEASON
from ..domain.services.rankings import Title
from ..domain.services.roster_analysis import NEUTRAL_CATEGORY, ColorCategory
from ..domain.setup import (
    league_change_blocker,
    league_deletion_blocker,
    stadium_deletion_blocker,
    team_deletion_blocker,
)
from ..domain.simulation.fatigue import FatigueLevel
from ..domain.simulation.ratings import BatterRatings, PitcherRatings, RatingEmphasis, RatingGrade
from ..domain.value_objects import (
    AcquisitionRoute,
    BattingLine,
    ContractStatus,
    DepartureRoute,
    DraftPick,
    FieldingPosition,
    ForeignBackground,
    ForeignPlayerRules,
    FreeAgencyKind,
    GameStage,
    Handedness,
    JerseyNumber,
    PitchingLine,
    Position,
    Profile,
    StadiumProfile,
    attendance_label,
)
from ..domain.workspace import (
    InvitedRole,
    Visibility,
    WorkspaceAccess,
    WorkspaceRole,
    workspace_deletion_blocker,
)


@dataclass(frozen=True)
class ActivePlayerStats:
    """球団に在籍する選手1人と、その成績。ランキング・タイトル・選手の一覧の材料。

    チーム（集約）を組み立てずに、順位づけと一覧に要る値だけを読み出す。
    在籍の範囲（いま在籍中か、ある年に在籍していたか）と、成績が通算かその年かは、
    読んだ参照クエリの側で決まる（`PlayerStatsQuery`）。
    """

    player_id: int
    name: str
    number: str
    position: Position
    team_id: int
    team_name: str
    # 球団のリーグ（リーグの基準値を引くのに使う）
    league_id: int
    batting: BattingLine
    pitching: PitchingLine
    # 出場試合数（打撃か投球に明細がある試合。打席の無い途中出場も含む。定義は `appeared_in`）と登板数。
    # 成績と同じ範囲で数えた値で、成績の値オブジェクトには持たせない
    # （明細の行数から数える値。守備成績の試合数と同じ扱い）。
    # 一覧の列にだけ使うので、`list_roster(with_games=True)` で読んだときだけ入る（読んでいなければ None）
    games: int | None = None
    appearances: int | None = None
    # 一覧の年齢・身長などの材料と、外国人かどうか（順位づけには使わない）
    profile: Profile = field(default_factory=Profile)
    # その範囲で主将だったか（球団の一覧のときだけ読む。それ以外は False）
    is_captain: bool = False
    # その範囲（在籍中なら今、年を渡せばその年）で育成契約だったか。一覧の「育成」の印の出典
    is_developmental: bool = False


@dataclass(frozen=True)
class TeamSummary:
    """チーム一覧の1行。集約を組み立てず、表示に必要な値だけを読み出す。"""

    id: int
    name: str
    league_id: int
    league_name: str
    player_count: int
    # 本拠地球場。所在地は球場が持つので、チーム側に地名は持たない
    stadium_name: str = ""
    city: str = ""


@dataclass(frozen=True)
class GameRow:
    """試合一覧の1行。"""

    id: int
    year: int
    played_on: object
    home_team_id: int
    home_team_name: str
    away_team_id: int
    away_team_name: str
    home_score: int
    away_score: int
    winner_team_id: int | None
    # 未記録（打席も明細も無い）の試合は 0-0 でも引分ではない。判定の出典は `Game.is_recorded`
    is_recorded: bool = True

    @property
    def result(self) -> str:
        """'未記録'・'引分'・'<チーム名> の勝ち' のいずれか。

        持っている値から決まるので、作る側ごとに組み立てない
        （勝者そのものはドメインの winning_team_id が唯一の出典）。
        """
        if not self.is_recorded:
            return "未記録"
        if self.winner_team_id is None:
            return "引分"
        name = self.home_team_name if self.winner_team_id == self.home_team_id else self.away_team_name
        return f"{name} の勝ち"


@dataclass(frozen=True)
class PlayerIndexEntry:
    """試合詳細の組み立てで、選手 id から引く1人ぶんの情報。

    ボックススコアに並べる参考値として、1試合の率は読めないため通算の率を持つ。
    """

    name: str
    number: str
    team_id: int
    career_batting_average: float
    career_earned_run_average: float


@dataclass(frozen=True)
class GameEditPlayer:
    """試合の編集画面に並べる、ロスターの1選手。"""

    id: int
    name: str
    number: str
    position: str
    is_pitcher: bool


@dataclass(frozen=True)
class GameEditLineupSlot:
    """試合の編集画面に並べる、打順の1行。

    出場時点は「何回・表裏・その半回の何人目」で持つ（保存済みの値を入力と同じ形に戻したもの）。
    代打・代走・投手は出場時点を打席から導くので、ここは None・False・1 の既定にしてある。
    """

    player_id: int
    batting_order: int
    slot_sequence: int
    fielding_position: str  # 守備位置の表記。無ければ空
    entered_inning: int | None
    entered_is_bottom: bool
    entered_batter: int


@dataclass(frozen=True)
class GameEditRoster:
    """試合の編集画面に並べる、1チームぶんのロスターと、その試合の打順。"""

    team_id: int
    team_name: str
    is_home: bool
    players: list[GameEditPlayer]
    lineup: list[GameEditLineupSlot]


@dataclass(frozen=True)
class GameEditHeader:
    """試合の編集画面に出す試合の基本項目。得点は打席から導いた値で読み取り専用。"""

    id: int
    year: int
    played_on: date
    home_team_id: int
    away_team_id: int
    home_score: int
    away_score: int
    # 開始・終了は時:分の形（未記録は空文字）。画面の入力欄にそのまま入る
    start_time: str = ""
    end_time: str = ""
    ends_next_day: bool = False
    interruption_minutes: int | None = None
    attendance: int | None = None


@dataclass(frozen=True)
class ScorebookSaved:
    """スコアブックを保存した結果。保存は済んでいて、`warnings` は見直してほしい内容（保存は止めない）。"""

    game_id: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class HomeStadium:
    """球団の本拠地の球場。観客数が収容人数を超えていないかの照合に使う。"""

    name: str
    capacity: int | None


@dataclass(frozen=True)
class GameEditRunnerAdvance:
    """編集画面の打席に付く、走者の進塁1つ。"""

    runner_id: int
    from_base: int
    to_base: int
    reason: str
    error_index: int | None


@dataclass(frozen=True)
class GameEditError:
    """編集画面の打席に付く、失策1つ。"""

    player_id: int
    position: str
    kind: str


@dataclass(frozen=True)
class GameEditPlateAppearance:
    """編集画面に並べる打席1つ。保存 API に送り返す形と同じ粒度。"""

    sequence: int
    inning: int
    is_bottom: bool
    batter_id: int
    pitcher_id: int
    batting_order: int
    slot_sequence: int
    result: str
    fielded_by: tuple[str, ...]  # 守備位置の表記を、打球を処理した順に
    advances: list[GameEditRunnerAdvance]
    errors: list[GameEditError]


@dataclass(frozen=True)
class GameEditData:
    """試合の編集画面に必要な材料。打順と打席は、表示用の値に詰め替えて持つ（集約は持たない）。"""

    header: GameEditHeader
    rosters: list[GameEditRoster]
    plate_appearances: list[GameEditPlateAppearance]


@dataclass(frozen=True)
class GameTeamIds:
    """試合の両チームの id。権限の確認のように、ロスターまでは要らない用途に使う。"""

    home_team_id: int
    away_team_id: int


@dataclass(frozen=True)
class GamePlayerRow:
    """試合詳細に並べる、1選手ぶんの成績。"""

    player_id: int
    player_name: str
    number: str
    team_id: int
    team_name: str
    # 打撃
    at_bats: int = 0
    hits: int = 0
    home_runs: int = 0
    runs_batted_in: int = 0
    walks: int = 0
    batting_average: float = 0.0
    # 投球
    innings_pitched: str = "0.0"
    earned_runs: int = 0
    strikeouts: int = 0
    hits_allowed: int = 0
    earned_run_average: float = 0.0
    # 打線での位置づけ。ボックススコアの並びと表示に使う
    batting_order: int | None = None
    slot_sequence: int = 0
    position_label: str = ""
    # 投手の登板順と、その試合で付いた記録
    appearance_order: int = 1
    walks_allowed: int = 0
    hit_by_pitch_allowed: int = 0
    home_runs_allowed: int = 0
    decision: str = ""  # '勝' / '敗' / 'Ｓ' / 'Ｈ'。付かなければ空
    # その試合ぶんの内訳
    doubles: int = 0
    triples: int = 0
    hit_by_pitch: int = 0
    sacrifice_flies: int = 0
    runs: int = 0
    sacrifice_bunts: int = 0
    stolen_bases: int = 0
    double_plays: int = 0
    # 打者の三振。投手の `strikeouts`（奪三振）とは別の事実なので名前を分ける
    # （1つの DTO を打撃行と投球行の両方に使っているため）
    strikeouts_batting: int = 0
    runs_allowed: int = 0
    # 通算の率。ボックススコアの「打率」「防御率」は、その試合の率ではなく
    # 積み上がった率を参考として並べる（1試合の率は標本が小さすぎて読めない）
    career_batting_average: float = 0.0
    career_earned_run_average: float = 0.0

    @property
    def is_starter(self) -> bool:
        """スタメンか。打順の先頭に入っていればスタメン。"""
        return self.slot_sequence == 0

    @property
    def order_label(self) -> str:
        """打順の表示。交代で入った選手は打順を繰り返さず空にする。"""
        if self.batting_order is None or not self.is_starter:
            return ""
        return str(self.batting_order)


@dataclass(frozen=True)
class InningScoreColumn:
    """イニングスコアの1列。"""

    inning: int
    away: str  # 得点。ホームが攻めていない回は 'X'
    home: str


@dataclass(frozen=True)
class GameLineScore:
    """イニングスコア（スコアボード）。

    ビジターが表、ホームが裏。回数は延長も含めて記録されているぶんだけ出す。
    """

    columns: list[InningScoreColumn]
    away_total: int
    home_total: int
    away_hits: int
    home_hits: int
    # 失策は打席の記録から数える。打席の無い試合は数えられないので None（画面は「—」）
    away_errors: int | None = None
    home_errors: int | None = None

    @property
    def has_columns(self) -> bool:
        return bool(self.columns)


@dataclass(frozen=True)
class GameFieldingRow:
    """試合詳細に並べる、1選手ぶんの守備成績。守備に就いた選手は機会が無くても載る。"""

    player_id: int
    player_name: str
    number: str
    team_id: int
    position_label: str
    putouts: int = 0
    assists: int = 0
    errors: int = 0


@dataclass(frozen=True)
class ScorebookMark:
    """スコアブックのマスに書く1打席。"""

    result: str  # 結果の表記（`PlateAppearanceResult.label`）
    batter_name: str


@dataclass(frozen=True)
class ScorebookRow:
    """スコアブックの1行（打順1人ぶん）。cells は回の列と同じ順で、打席が無い回は空。

    同じ打順が同じ回に2打席立つ（打者一巡）と、1つのマスに複数入る。
    """

    batting_order: int
    cells: list[list[ScorebookMark]]


@dataclass(frozen=True)
class ScorebookGrid:
    """1チームぶんのスコアブック（打順 × 回）。読み取り専用の表示用。"""

    team_name: str
    innings: list[int]
    rows: list[ScorebookRow]


@dataclass(frozen=True)
class GameTeamBox:
    """1チームぶんのボックススコア。"""

    team_id: int
    team_name: str
    score: int
    batting: list[GamePlayerRow]
    pitching: list[GamePlayerRow]
    # 守備成績は打席から導く値なので、打席の記録が無い試合では空
    fielding: list[GameFieldingRow] = field(default_factory=list)


@dataclass(frozen=True)
class GameDetail:
    """試合詳細。

    打撃・投球はチームごとに分けて持つ。ボックススコアはチーム単位で
    読むものなので、両チームを1つの表に混ぜると打順が追えない。
    """

    game: GameRow
    batting: list[GamePlayerRow]
    pitching: list[GamePlayerRow]
    line_score: GameLineScore | None = None
    away_box: GameTeamBox | None = None
    home_box: GameTeamBox | None = None
    # ビジター → ホームの順。打席の記録が無い試合は空
    scorebook: list[ScorebookGrid] = field(default_factory=list)
    # 見出しの下に出す値。未記録の項目は空文字（出さない）。表示の形は `GameTimes` が出典
    start_label: str = ""
    end_label: str = ""
    duration_label: str = ""
    interruption_label: str = ""
    attendance_label: str = ""
    # 試合の区分（公式戦・ポストシーズン）
    stage: GameStage = GameStage.REGULAR

    @property
    def is_postseason(self) -> bool:
        """ポストシーズンの試合か（見出しの印と、勝ち上がりの表へのリンクを出す）。"""
        return self.stage is GameStage.POSTSEASON

    @property
    def header_items(self) -> list[str]:
        """見出しの下に並べる項目（例 `開始 18:19`）。記録されている項目だけ。"""
        pairs = (
            ("開始", self.start_label),
            ("終了", self.end_label),
            ("試合時間", self.duration_label),
            ("中断", self.interruption_label),
            ("観客", self.attendance_label),
        )
        return [f"{name} {value}" for name, value in pairs if value]

    @property
    def boxes(self) -> list[GameTeamBox]:
        """ビジター → ホームの順。スコアボードと同じ並びにする。"""
        return [box for box in (self.away_box, self.home_box) if box is not None]


@dataclass(frozen=True)
class PlayerGameRow:
    """選手個人ページの、試合ごとの成績1行。

    チームの勝敗は持たない。個人ページはその選手の働きを見る場所なので、
    投手には本人に付いた記録（勝・敗・Ｓ・Ｈ）を出し、野手には出さない。
    """

    game_id: int
    played_on: object
    opponent_name: str
    # 打撃
    at_bats: int = 0
    hits: int = 0
    home_runs: int = 0
    runs_batted_in: int = 0
    runs: int = 0
    stolen_bases: int = 0
    caught_stealing: int = 0
    sacrifice_bunts: int = 0
    intentional_walks: int = 0
    strikeouts_batting: int = 0
    double_plays: int = 0
    # 投球
    innings_pitched: str = "0.0"
    runs_allowed: int = 0
    earned_runs: int = 0
    strikeouts: int = 0
    decision: str = ""  # 本人に付いた記録。ボックススコアと同じ印


@dataclass(frozen=True)
class YearlyRow:
    """選手の年度別成績1行。

    キャリア通算（`PlayerDetail`）が積み上げ全体を表すのに対し、こちらは
    シーズンごとの働きを表す。率は年ごとに合算した実数から計算し直した値。
    """

    label: str  # '2026年'
    appearances: int
    # シーズンの年（ラベルから年を切り出さない。選手ページの「獲得タイトル」が出場した年に使う）
    year: int = 0
    # 打撃
    plate_appearances: int = 0
    at_bats: int = 0
    hits: int = 0
    doubles: int = 0
    triples: int = 0
    home_runs: int = 0
    runs_batted_in: int = 0
    walks: int = 0
    hit_by_pitch: int = 0
    sacrifice_flies: int = 0
    runs: int = 0
    stolen_bases: int = 0
    caught_stealing: int = 0
    sacrifice_bunts: int = 0
    intentional_walks: int = 0
    strikeouts_batting: int = 0
    double_plays: int = 0
    batting_average: float = 0.0
    on_base_percentage: float = 0.0
    slugging_percentage: float = 0.0
    ops: float = 0.0
    # 投球
    starts: int = 0
    innings_pitched: str = "0.0"
    wins: int = 0
    losses: int = 0
    saves: int = 0
    holds: int = 0
    hold_points: int = 0
    hits_allowed: int = 0
    home_runs_allowed: int = 0
    walks_allowed: int = 0
    hit_by_pitch_allowed: int = 0
    strikeouts: int = 0
    runs_allowed: int = 0
    earned_runs: int = 0
    earned_run_average: float = 0.0
    whip: float = 0.0
    strikeouts_per_nine: float = 0.0


@dataclass(frozen=True)
class MonthlyRow:
    """選手の月別成績1行。

    率は月ごとに合算した実数から計算し直したもの（月々の率を平均しても
    正しい率にはならない）。
    """

    label: str  # '2026年4月'
    appearances: int
    # 月のタブ（試合ごとの成績の絞り込み）に使う。ラベルから月を切り出さない
    year: int = 0
    month: int = 0
    # 打撃
    at_bats: int = 0
    hits: int = 0
    home_runs: int = 0
    runs_batted_in: int = 0
    runs: int = 0
    stolen_bases: int = 0
    caught_stealing: int = 0
    sacrifice_bunts: int = 0
    intentional_walks: int = 0
    strikeouts_batting: int = 0
    double_plays: int = 0
    batting_average: float = 0.0
    ops: float = 0.0
    # 投球
    innings_pitched: str = "0.0"
    runs_allowed: int = 0
    earned_runs: int = 0
    strikeouts: int = 0
    earned_run_average: float = 0.0
    whip: float = 0.0

    @property
    def key(self) -> str:
        """月のタブの値。'2026-04' のように年と月を1つの値にまとめたもの。

        年と月を別の引数にすると、片方だけ指定された組み合わせを画面側で
        繕うことになる。選べるのは「出場した月」だけなので1つの値で表す。
        """
        return f"{self.year}-{self.month:02d}"


@dataclass(frozen=True)
class TeamMonthlyRow:
    """チームの月別成績1行。

    選手の MonthlyRow と対になるが、束ねる対象がチームなので勝敗を持ち、
    打撃と投球を同時に並べる（チームは常に攻守どちらも行う）。
    """

    label: str  # '2026年4月'
    games_played: int
    record_label: str  # '8-4-1'（勝-敗-分）
    winning_percentage: str
    # 打撃
    batting_average: float = 0.0
    ops: float = 0.0
    home_runs: int = 0
    # 投球
    earned_run_average: float = 0.0
    whip: float = 0.0
    strikeouts: int = 0


@dataclass(frozen=True)
class FieldingRow:
    """選手の守備成績1行（通算または1年度）。守備率は足した実数から計算し直した値。"""

    label: str  # '通算' / '2026年'
    games: int  # 守備に就いた試合数
    total_chances: int
    putouts: int
    assists: int
    errors: int
    double_plays_turned: int
    fielding_percentage: float


@dataclass(frozen=True)
class PlayerFielding:
    """選手個人ページの守備成績。通算と年度別。"""

    career: FieldingRow
    years: list[FieldingRow]


@dataclass(frozen=True)
class CareerRow:
    """経歴の1行。どのチームにいつ在籍したか。"""

    team_id: int
    team_name: str
    number: str
    from_year: int
    to_year: int | None
    is_current: bool
    # 入団の経路。不明は空文字
    acquired_via_label: str = ""

    @property
    def period(self) -> str:
        return f"{self.from_year}〜{self.to_year or '現在'}"


@dataclass(frozen=True)
class PlayerProfile:
    """選手個人ページ。プロフィール・経歴・通算成績・試合ごとの記録。"""

    detail: PlayerDetail
    # 試合ごとの成績。**選択された月のぶんだけ**が入る（全期間を並べると
    # 1シーズンで140行を超え、読む場所ではなくなる）。全期間の出場試合数は
    # appearances、月の一覧は months が持つ。
    games: list[PlayerGameRow]
    career: list[CareerRow] | None = None
    # 年度別成績。キャリア通算（detail）とシーズンごとの働きを分けて見るため
    years: list[YearlyRow] | None = None
    # 月別成績。調子の波は通算値では見えないため、期間で区切って並べる
    months: list[MonthlyRow] | None = None
    # 守備成績。守備に就いた試合が1つも無ければ None（画面に出さない）
    fielding: PlayerFielding | None = None
    # 選択されている月（MonthlyRow.key と同じ形式）と、その表示名
    selected_month: str = ""
    selected_month_label: str = ""
    # 全期間の出場試合数。games は月で絞られるため、数はここから出す
    appearances: int = 0
    # プロフィール
    age: int | None = None
    name_kana: str = ""  # 氏名のよみがな。名前に添えて出す
    back_name: str = ""  # ユニフォーム背面の表記（例: T.YAMADA）
    throws_bats: str = ""
    height_cm: int | None = None
    weight_kg: int | None = None
    birthplace: str = ""
    nationality: str = ""
    # 外国人枠の対象か。国籍（事実）とは別の概念なので独立して持つ
    is_foreign_player: bool = False
    # 前所属の区分（`ForeignBackground.label`。#169）。無ければ空
    foreign_background: str = ""
    # ドラフトの表記（「2019年ドラフト1位」。`DraftPick.label`）。ドラフトを経ていない選手は空
    draft_label: str = ""
    # プロ入り前の経歴。(区分, 名称) を通った順に並べたもの
    amateur_career: list | None = None
    has_profile: bool = False


@dataclass(frozen=True)
class Listing:
    """並べ替えた一覧と、実際に採用された並び順。

    URL の指定が不正だった場合は既定に落とすため、要求された値ではなく
    採用された値を返す。画面の見出しの矢印をこれに合わせる。
    """

    rows: list
    sort: str
    descending: bool


@dataclass(frozen=True)
class StandingRow:
    """順位表の1行。順位と勝率は勝敗から算出した結果。"""

    rank: int
    team_id: int
    team_name: str
    wins: int
    losses: int
    ties: int
    games_played: int
    winning_percentage: str
    games_behind: str


@dataclass(frozen=True)
class PlayerSearchRow:
    """選手検索の1行。所属が分からなくても名前でたどり着けるようにする。

    検索は範囲の選手（範囲のリーグの球団に在籍の行がある選手）だけを引く。在籍の無い選手はサイトには出ない
    （管理画面だけに出る。`infrastructure/scoping.py` の `players_in`）。退団した選手は在籍の行があるので出る。
    """

    id: int
    name: str
    position: str
    team_id: int | None
    team_name: str
    league_name: str
    number: str | None
    is_active: bool


@dataclass(frozen=True)
class TeamTotals:
    """チームの合計成績と、そこから求めた指標。

    率は選手ごとの率を平均せず、合算した実数から計算し直したもの。
    """

    games: int
    # 打撃
    batting_average: float
    on_base_percentage: float
    slugging_percentage: float
    ops: float
    home_runs: int
    runs_batted_in: int
    # 投球
    earned_run_average: float
    whip: float
    strikeouts: int
    innings_pitched: str
    # タイトルの対象になる目安
    required_plate_appearances: int
    required_innings: str
    # 守備に左右されない投球内容。チーム防御率との差が守備・運の寄与を示す
    fip: float = 0.0


@dataclass(frozen=True)
class LeagueOption:
    """絞り込みの選択肢としてのリーグ。表示に要る最小限だけ持つ。"""

    id: int
    name: str


@dataclass(frozen=True)
class LeagueTeams:
    """1リーグぶんの所属チーム。"""

    league_id: int
    league_name: str
    teams: list[TeamSummary]


@dataclass(frozen=True)
class LeagueStandings:
    """1リーグぶんの順位表。"""

    league_id: int
    league_name: str
    rows: list[StandingRow]


@dataclass(frozen=True)
class Standings:
    """指定シーズンの順位表。

    順位はリーグの中で決まるので、リーグごとに分けて持つ。
    リーグをまたいで1つの表にすると、別々に戦っているチームが
    同じ土俵で並んでしまう。
    """

    year: int
    leagues: list[LeagueStandings]
    available_years: list[int]
    sort: str = "rank"
    descending: bool = False

    @property
    def rows(self) -> list[StandingRow]:
        """全リーグを平坦に並べたもの。件数の判定などに使う。"""
        return [row for league in self.leagues for row in league.rows]


@dataclass(frozen=True)
class MatchupColumn:
    """対戦成績表の列見出し。"""

    team_id: int
    team_name: str

    @property
    def short_name(self) -> str:
        """列幅を抑えるための略称。先頭2文字。

        チーム名をそのまま並べると、チーム数ぶんの列で表が横に伸びる。
        行の見出しには正式名を出すので、対応は付く。
        """
        return self.team_name[:2]


@dataclass(frozen=True)
class MatchupCell:
    """対戦成績表の1マス。行のチームから見た、列のチームとの成績。"""

    opponent_id: int | None
    label: str  # '3-1-1'（勝-敗-分）。自分自身の列は '—'
    is_self: bool = False
    is_winning: bool = False  # 勝ち越している
    is_losing: bool = False  # 負けている


@dataclass(frozen=True)
class MatchupRow:
    """対戦成績表の1行。"""

    team_id: int
    team_name: str
    cells: list[MatchupCell]
    total_label: str


@dataclass(frozen=True)
class MatchupTable:
    """チーム間の対戦成績表。

    列の並びは行と同じ（順位表の順）。行と列で同じ順に並べることで、
    対角線が自分自身になり、表として読めるようになる。
    """

    columns: list[MatchupColumn]
    rows: list[MatchupRow]

    @property
    def has_rows(self) -> bool:
        return bool(self.rows)


@dataclass(frozen=True)
class TitleDepartment:
    """タイトル1部門。打率・本塁打などの部門ごとの上位者。"""

    key: str
    label: str
    note: str = ""  # '規定打席以上' など。率の部門だけ付く
    entries: list[RankingEntry] | None = None
    is_pitching: bool = False  # 投手の部門。画面で打撃と投手を分けて並べるため

    @property
    def leader(self) -> RankingEntry | None:
        """首位者。同率なら先頭の1人（順位そのものは entry.rank が持つ）。"""
        return self.entries[0] if self.entries else None


@dataclass(frozen=True)
class LeagueTitles:
    """リーグのタイトル一覧。

    1リーグ×1シーズンの部門別の上位者。ダッシュボードは同じ集計から主な部門の
    首位だけを出し、上位3人・全部門・過去の年はここが受け持つ。
    """

    league_id: int
    league_name: str
    year: int | None
    available_years: list[int]
    departments: list[TitleDepartment]

    @property
    def has_any(self) -> bool:
        return any(d.entries for d in self.departments)

    @property
    def batting_departments(self) -> list[TitleDepartment]:
        return [d for d in self.departments if not d.is_pitching]

    @property
    def pitching_departments(self) -> list[TitleDepartment]:
        return [d for d in self.departments if d.is_pitching]


@dataclass(frozen=True)
class LeaguePlayerRow:
    """リーグの成績一覧の1行。チームをまたいで並べるため所属を添える。"""

    team_id: int
    team_name: str
    player: BatterRow | PitcherRow


@dataclass(frozen=True)
class LeagueStats:
    """リーグの成績一覧。所属する全選手の通算成績を1つの表で見る。

    全員を並べる場所。シーズンで区切った部門別の上位者はタイトル一覧が担い、
    ダッシュボードはその首位だけを出す。
    """

    league_id: int
    league_name: str
    listing: Listing
    # 規定（規定打席・規定投球回）に到達した選手だけに絞っているか。
    # 到達した人数と全体の人数を添えて、切り替えの前に規模が分かるようにする
    qualified: bool = False
    qualified_count: int = 0
    total_count: int = 0


@dataclass(frozen=True)
class LeagueDetail:
    """リーグ画面。"""

    id: int
    name: str
    year: int | None
    available_years: list[int]
    teams: list[TeamSummary]
    standings: list[StandingRow]
    recent_games: list[GameRow]
    # チーム間の相性。順位表の背景として同じ画面に置く
    matchups: MatchupTable | None = None


@dataclass(frozen=True)
class RankingEntry:
    """ランキングの1行。"""

    rank: int
    player_id: int
    player_name: str
    team_id: int
    team_name: str
    value: str


@dataclass(frozen=True)
class DashboardLeague:
    """ダッシュボードの1リーグぶんのカード。最新シーズンの要約。

    順位表と主な部門の首位だけを持つ。1リーグを掘り下げるのはリーグ画面、
    部門の上位3人と過去の年はタイトル画面が受け持つ。
    """

    league_id: int
    league_name: str
    standings: list[StandingRow]
    standings_year: int | None
    # 順位表と同じチームの並びなので画面には並べない。1試合も行われておらず
    # 順位表を作れないリーグで、順位表の代わりに出すためだけに持つ
    teams: list[TeamSummary]
    # 主な部門の首位（順位表と同じシーズン）。出典はタイトル画面と同じ集計で、
    # 各部門の entries は1位の選手だけ（同率なら全員）
    leaders: list[TitleDepartment]

    @property
    def has_leaders(self) -> bool:
        return any(d.entries for d in self.leaders)


@dataclass(frozen=True)
class Dashboard:
    """ホーム画面（ダッシュボード）に表示する内容。全リーグを1画面に並べる。"""

    # タイトルも順位もリーグの中で争われるので、内容はリーグごとに持つ
    leagues: list[DashboardLeague]
    # 全リーグの、最新の試合日の結果。リーグの並び順。「いま何が起きているか」を示す
    latest_results: list[GameRow]

    @property
    def teams(self) -> list[TeamSummary]:
        """全リーグを平坦に並べたもの。件数の判定などに使う。"""
        return [team for league in self.leagues for team in league.teams]


@dataclass(frozen=True)
class BatterRow:
    """野手成績の1行。"""

    id: int
    name: str
    number: str
    position: str
    at_bats: int
    hits: int
    doubles: int
    triples: int
    home_runs: int
    runs_batted_in: int
    batting_average: float
    on_base_percentage: float
    ops: float
    # 出場試合数（`ActivePlayerStats.games`）
    games: int = 0
    isolated_power: float = 0.0
    walks: int = 0
    sacrifice_flies: int = 0
    slugging_percentage: float = 0.0
    # リーグ平均を100とした指数。得点環境の違うリーグ・シーズンでも比べられる
    ops_plus: float = 0.0
    is_captain: bool = False
    # 今の契約区分が育成か。選手名の横の印に使う
    is_developmental: bool = False
    is_foreign_player: bool = False
    throws_bats: str = ""
    height_cm: int | None = None
    weight_kg: int | None = None
    age: int | None = None
    # 戦力分析の成績一覧だけが付ける、色分けの区分（選手一覧では None で色を付けない）
    tone: ColorCategory | None = None


@dataclass(frozen=True)
class PitcherRow:
    """投手成績の1行。"""

    id: int
    name: str
    number: str
    position: str
    innings_pitched: str
    wins: int
    losses: int
    strikeouts: int
    earned_run_average: float
    whip: float
    strikeouts_per_nine: float
    # 登板数（`ActivePlayerStats.appearances`）
    appearances: int = 0
    walks_per_nine: float = 0.0
    # FIP はリーグの定数を足して仕上げるため、リーグを知る側で計算して渡す
    fip: float = 0.0
    # リーグ平均防御率を100とした指数。FIP と逆で、大きいほど良い
    era_plus: float = 0.0
    saves: int = 0
    # 救援投手の指標。HP（ホールドポイント）はホールド＋救援勝利
    holds: int = 0
    hold_points: int = 0
    starts: int = 0
    home_runs_allowed: int = 0
    hit_by_pitch_allowed: int = 0
    is_captain: bool = False
    # 今の契約区分が育成か。選手名の横の印に使う
    is_developmental: bool = False
    is_foreign_player: bool = False
    throws_bats: str = ""
    height_cm: int | None = None
    weight_kg: int | None = None
    age: int | None = None
    # 戦力分析の成績一覧だけが付ける、色分けの区分（選手一覧では None で色を付けない）
    tone: ColorCategory | None = None


@dataclass(frozen=True)
class FreeAgentDeclarationRow:
    """FA 宣言の1行。結果（残留・移籍）は在籍から導いた値で、保存したものではない。"""

    year: int
    kind_label: str
    outcome_label: str
    is_moved: bool


@dataclass(frozen=True)
class ProfileInput:
    """選手のプロフィールの入力（15項目。ドラフトは年・順位・育成の3欄）。

    選手の編集画面のフォームが作って `RosterService.update_player` に渡し、編集画面の初期値として
    `PlayerDetail.profile` でも返す。値の検査（身長の上限・ドラフトの年など）は application が
    domain の `Profile`・`DraftPick` を組み立てるときに行う（`application/player_profile.py`）。
    投打と前所属は表記（「右」「マイナー」など）で、空は未設定。
    """

    name_kana: str = ""
    back_name: str = ""
    birth_date: date | None = None
    throws: str = ""
    bats: str = ""
    height_cm: int | None = None
    weight_kg: int | None = None
    birthplace: str = ""
    draft_year: int | None = None
    draft_round: int | None = None
    is_development_draft: bool = False
    high_school: str = ""
    university: str = ""
    corporate_team: str = ""
    nationality: str = ""
    is_foreign_player: bool = False
    foreign_background: str = ""


@dataclass(frozen=True)
class PlayerDetail:
    """選手編集画面で使う詳細。"""

    id: int
    team_id: int
    name: str
    number: str
    position: str
    is_pitcher: bool
    # 打撃
    at_bats: int
    singles: int
    # 打席と安打は単打などから導ける値だが、導出の出典は BattingLine 側にあり、
    # 画面ごとに足し算を書き直さないためここに持たせる
    plate_appearances: int
    hits: int
    doubles: int
    triples: int
    home_runs: int
    runs_batted_in: int
    walks: int
    hit_by_pitch: int
    sacrifice_flies: int
    # 投球
    innings_pitched: str
    wins: int
    losses: int
    saves: int
    earned_runs: int
    strikeouts: int
    hits_allowed: int
    walks_allowed: int
    # 算出済みの指標（編集中の入力がどう効くかを画面で確認できるように）
    batting_average: float
    on_base_percentage: float
    slugging_percentage: float
    ops: float
    earned_run_average: float
    whip: float
    strikeouts_per_nine: float
    home_runs_allowed: int = 0
    hit_by_pitch_allowed: int = 0
    isolated_power: float = 0.0
    walks_per_nine: float = 0.0
    fip: float = 0.0
    ops_plus: float = 0.0
    era_plus: float = 0.0
    holds: int = 0
    hold_points: int = 0
    starts: int = 0
    is_captain: bool = False
    # 今の契約区分が育成か。選手名の横の印に使う
    is_developmental: bool = False
    # 打席の記録から導く項目。打者の三振は投手の strikeouts（奪三振）と別の事実なので名前を分ける
    runs: int = 0
    stolen_bases: int = 0
    caught_stealing: int = 0
    sacrifice_bunts: int = 0
    intentional_walks: int = 0
    strikeouts_batting: int = 0
    double_plays: int = 0
    runs_allowed: int = 0
    # FA 宣言（新しい年が先）。編集画面の追加・削除と個人ページの表示に使う
    fa_declarations: list[FreeAgentDeclarationRow] = field(default_factory=list)
    # プロフィール（編集画面の初期値）
    profile: ProfileInput = field(default_factory=ProfileInput)


@dataclass(frozen=True)
class LineupSlot:
    """打順の1枠。誰が何番でどこを守ったか。

    スコアブックの保存でプレゼンテーション層から受け取る。成績は含めない
    （打席から導くため）。同じ打順に複数の選手が並ぶ場合は slot_sequence で区別する。
    """

    team_id: int
    player_id: int
    batting_order: int
    slot_sequence: int
    fielding_position: FieldingPosition | None
    # 途中出場の行だけ。守備固めなど打席から導けない出場を、入った半回で指す
    # （回と、その回の表か裏か）。応用層が半回の最初の打席の番号に読み替える。
    entered_inning: int | None = None
    entered_is_bottom: bool = False
    # その半回で何人目の打者から（1始まり）。守備固めが半回の途中で入る場合に指す
    entered_batter: int = 1


@dataclass(frozen=True)
class PennantWorldRow:
    """ペナントの世界ひとつ。一覧や詳細に出す、作ったときに決まった事実と設定。"""

    id: int
    name: str
    seed: int
    start_year: int
    owner_id: int | None
    managed_team_id: int | None
    # ポストシーズンの方式（オーナーが変えられる設定）
    postseason_format: PostseasonFormat
    # ドラフトの指名順の規則（オーナーが変えられる設定）
    draft_order_rule: DraftOrderRule


@dataclass(frozen=True)
class PennantWorldCreated:
    """世界を作った結果。分岐で写した件数を添える。"""

    world: PennantWorldRow
    league_count: int
    team_count: int
    player_count: int
    # 初期能力を保存した選手の数（分岐した選手全員ぶん）
    rating_count: int


@dataclass(frozen=True)
class SimulationPlayer:
    """シミュレーションに出る候補の選手1人（球団に現在在籍している選手）。能力は含まない。"""

    player_id: int
    name: str
    position: Position
    is_foreign: bool
    # 投げる手。AI の守備位置の割り振りが見る（未設定は None）
    throws: Handedness | None


@dataclass(frozen=True)
class SimulationTeam:
    """シミュレーションに出る球団ひとつ。外国人枠は所属リーグの規則。"""

    team_id: int
    name: str
    foreign_rules: ForeignPlayerRules
    players: tuple[SimulationPlayer, ...]
    # 本拠地の収容人数。本拠地が無い・未設定なら None（進める処理が標準の収容人数で補う。#208 E1）
    stadium_capacity: int | None


@dataclass(frozen=True)
class LastStart:
    """投手の、直近の先発の日。先発の間隔（中5日）を導く材料。"""

    pitcher_id: int
    played_on: date


@dataclass(frozen=True)
class PitchingOuting:
    """1試合の登板の記録。投げた投手を登板順に並べる（先頭が先発）。連投を導く材料。"""

    played_on: date
    pitcher_ids: tuple[int, ...]


@dataclass(frozen=True)
class SimulationContext:
    """日を進めるのに要る、世界の今の状態（集約を組み立てずに読んだもの）。

    疲労は保存しない。直近の登板（`last_starts`・`recent_outings`）から導く。
    """

    teams: tuple[SimulationTeam, ...]
    last_starts: tuple[LastStart, ...]
    recent_outings: tuple[PitchingOuting, ...]


@dataclass(frozen=True)
class PlanNotice:
    """編成の上書きが使えず、その区画を自動で進めたことの知らせ（ホームで出す）。"""

    team_id: int
    team_name: str
    # 自動に落ちた最初の日（この「進める」の中では、その球団の最初の試合日）
    on: date
    section: PlanSection
    reason: str
    # False なら区画は自動に落とさず、効かない理由を知らせるだけ
    falls_back: bool = True


@dataclass(frozen=True)
class AdvanceReport:
    """世界を進めた結果。"""

    # 今回の「進める」で試合をした日（日付順）
    played_dates: tuple[date, ...]
    games: int
    # 進めた後の「今日」（消化した最後の試合日）。まだ1試合もしていなければ None
    today: date | None
    # 進めた後に残っている未消化の対戦の数
    remaining_fixtures: int
    # この呼び出しで、その年の日程を初めて作ったか
    schedule_created: bool
    # 編成の上書きが使えず自動で進めた区画（球団ごと・区画ごとに1つ。空なら上書きはすべて効いた）
    plan_notices: tuple[PlanNotice, ...] = ()

    @property
    def season_finished(self) -> bool:
        """日程をすべて消化したか。日程を作った直後（試合のない開幕前）は終わっていない。"""
        return self.remaining_fixtures == 0 and self.today is not None


@dataclass(frozen=True)
class PostseasonAdvanceReport:
    """ポストシーズンを進めた結果。"""

    # 今回の「進める」で試合をした日（日付順）。進める試合が無ければ空
    played_dates: tuple[date, ...]
    games: int
    # 進めた後の「今日」（消化した最後の試合日。ポストシーズンの試合を含む）
    today: date | None
    # 進めた後のポストシーズンの状況
    status: PostseasonStatus
    # 優勝（日本一。1リーグは CS の勝者）が決まっていれば、その球団
    champion_team_id: int | None = None
    champion_name: str = ""
    # 編成の上書きが使えず自動で進めた区画（`AdvanceReport.plan_notices` と同じ）
    plan_notices: tuple[PlanNotice, ...] = ()

    @property
    def finished(self) -> bool:
        """ポストシーズンが終わったか（優勝が決まった）。"""
        return self.status is PostseasonStatus.FINISHED


@dataclass(frozen=True)
class PostseasonGameRow:
    """ポストシーズンの試合1つ（id・日付・2球団・得点）。勝ち上がりの導出と、表の試合の行の両方に使う。"""

    game_id: int
    played_on: date
    home_team_id: int
    away_team_id: int
    home_score: int
    away_score: int

    @property
    def result(self) -> PostseasonResult:
        """勝ち上がりの導出に渡す結果（勝者の出典は domain の `winning_team_id`）。"""
        return PostseasonResult(
            played_on=self.played_on,
            home_team_id=self.home_team_id,
            away_team_id=self.away_team_id,
            winner_team_id=winning_team_id(self.home_team_id, self.away_team_id, self.home_score, self.away_score),
        )


@dataclass(frozen=True)
class SeriesGameView:
    """勝ち上がりの表の、シリーズの試合1つ。"""

    number: int  # 第何戦か
    game_id: int
    played_on: date
    home_team_name: str
    away_team_name: str
    home_score: int
    away_score: int
    # 勝った球団の名前。引分は空
    winner_name: str


@dataclass(frozen=True)
class SeriesView:
    """勝ち上がりの表の、シリーズ1つ。上位はアドバンテージ・第1戦の本拠地の側。"""

    name: str
    # CS のリーグの名前。日本シリーズは空
    league_name: str
    upper_team_id: int
    upper_team_name: str
    lower_team_id: int
    lower_team_name: str
    # 上位の勝利数はアドバンテージ込み
    upper_wins: int
    lower_wins: int
    ties: int
    advantage: int
    # 規則の1行（例「先に4勝（上位はアドバンテージの1勝を含む）・6試合まで」）
    rules_label: str
    winner_team_id: int | None
    winner_name: str
    games: tuple[SeriesGameView, ...]

    @property
    def is_decided(self) -> bool:
        return self.winner_team_id is not None


@dataclass(frozen=True)
class PostseasonRound:
    """勝ち上がりの表の回1つ（同じ日に始まるシリーズの並び）。"""

    name: str
    series: tuple[SeriesView, ...]


@dataclass(frozen=True)
class PostseasonMatchup:
    """次に試合をする日の対戦1つ。"""

    series_name: str
    number: int  # 第何戦か
    home_team_name: str
    away_team_name: str


@dataclass(frozen=True)
class PostseasonView:
    """Y年の勝ち上がりの表。保存せず、順位と試合の結果から導いた値。"""

    year: int
    status: PostseasonStatus
    format_label: str
    # 優勝の呼び名（「日本一」・「CS 優勝」）と球団。決まっていなければ球団は None
    champion_label: str
    champion_team_id: int | None
    champion_name: str
    rounds: tuple[PostseasonRound, ...]
    # まだ組めていない先の回の名前
    pending_stage_names: tuple[str, ...]
    # 次に試合をする日とその日の対戦（終わっていれば None と空）
    next_day: date | None
    next_games: tuple[PostseasonMatchup, ...]
    # 自軍の結果（「日本一」・「◯◯敗退」・「出場なし」・「勝ち残り」）。受け持つ球団が無ければ空
    own_outcome: str
    # 表を開ける年（年の切り替え。新しい順）
    years: tuple[int, ...]


@dataclass(frozen=True)
class PostseasonStats:
    """Y年のポストシーズンの個人成績の表。保存せず、その年のポストシーズンの試合から集計した値。

    `listing.rows` は `LeaguePlayerRow`（全リーグの出場した選手。所属はその年の終わりの球団）。
    リーグの基準値が要る指標（OPS+・ERA+・FIP）は、リーグをまたぐ表なので作らない。
    """

    year: int
    pitchers: bool
    listing: Listing
    # 表を開ける年（勝ち上がりの表と同じ。新しい順）
    years: tuple[int, ...]


@dataclass(frozen=True)
class PennantSettingsView:
    """世界の設定の画面（ポストシーズンの方式・ドラフトの指名順の規則）。"""

    postseason_format: PostseasonFormat
    # 方式を変えられない理由（domain の `postseason_format_change_blocker`）。変えられるなら空
    blocker: str
    draft_order_rule: DraftOrderRule
    # 指名順の規則を変えられない理由（domain の `draft_order_rule_change_blocker`）。変えられるなら空
    draft_order_blocker: str

    @property
    def can_change(self) -> bool:
        return not self.blocker

    @property
    def can_change_draft_order(self) -> bool:
        return not self.draft_order_blocker


@dataclass(frozen=True)
class PostseasonCard:
    """GM ホームの「ポストシーズン」のカード（公式戦を終え、ポストシーズンのある年だけ）。"""

    year: int
    status: PostseasonStatus
    champion_label: str
    # 優勝球団（まだ決まっていなければ None）。世界の終了の日本一にも同じ値を使う（GM ホームで2回導かない）
    champion_team_id: int | None
    champion_name: str
    own_outcome: str
    # 自軍の最後のシリーズ（出場していなければ None）
    own_series: SeriesView | None
    next_day: date | None
    next_games: tuple[PostseasonMatchup, ...]
    # 進めるボタン（オーナーにだけ作る。終わっていれば空）
    advance_options: tuple[AdvanceOption, ...]
    # 二重送信の検出に使う「いまの今日」
    expected_today: str

    @property
    def finished(self) -> bool:
        return self.status is PostseasonStatus.FINISHED


@dataclass(frozen=True)
class WorldContext:
    """世界ひとつの「いま」。世界バーの表示と、共有テンプレートの URL の引き方（`scoped_url`）に使う。

    今日・局面は保存した値ではなく、試合と日程から導いた値（`domain/pennant/season.py`）。
    """

    world_id: int
    name: str
    phase: SeasonPhase
    # いまの年度（次の対戦の年、無ければ最後に試合をした年、どちらも無ければ開幕年。domain の `season_year`）。
    # 締めた直後は、まだ試合の無い翌年（today は前年の最終日のまま）
    season_year: int
    # 最後に試合をした日。まだ試合が無ければ None
    today: date | None
    # 受け持つ球団（まだ決めていなければ None と空の名前）
    managed_team_id: int | None
    managed_team_name: str
    # 世界バーの「成績」「タイトル」の行き先のリーグ。受け持つ球団のリーグ、無ければ先頭のリーグ
    default_league_id: int | None
    # 世界のオーナー（書き込みを許す人）。画面には名前を出さず、操作の権限の判定だけに使う
    owner_id: int | None = None
    # 最終シーズン（`MAX_SEASONS_PER_WORLD` 番目）か。最後まで終えた世界に「終了」の印を出す（#104）
    is_final_season: bool = False
    # ポストシーズンのいまの方式（作るときに選び、設定の画面で変えられる。過去の年の方式はその年の試合から導く）
    postseason_format: PostseasonFormat = PostseasonFormat.NONE
    # 最終シーズンのポストシーズンが終わった（または無い）か。世界の終了の判定にだけ使い、要る画面（GM ホーム・
    # 世界の一覧）だけが導いて入れる（`pennant_view.settled_context`）。None は導いていない
    postseason_settled: bool | None = None
    # ポストシーズンの試合が1つでもあるか（いまの方式が「なし」でも、過去の年の表は開ける）
    played_postseason: bool = False

    @property
    def has_postseason(self) -> bool:
        """いまの方式でポストシーズンを行う世界か（GM ホームのカード・世界の終了の判定）。"""
        return self.postseason_format is not PostseasonFormat.NONE

    @property
    def shows_postseason(self) -> bool:
        """世界バーに「ポストシーズン」を出すか。いまの方式でポストシーズンを行うか、過去の年の表があるとき。"""
        return self.has_postseason or self.played_postseason

    @property
    def needs_postseason_status(self) -> bool:
        """世界の終了を決めるのに、その年のポストシーズンの状況が要るか（最終シーズンのシーズン終了で、方式が「なし」でない）。"""
        return self.is_final_season and self.phase is SeasonPhase.FINISHED and self.has_postseason

    @property
    def is_over(self) -> bool:
        """最終シーズンを終えた世界か（これ以上は締められず、進めるものも無い）。

        最終シーズンのポストシーズンが終わるまでは終了にしない（ポストシーズンを進められる）。状況を導いていない
        見出しで聞くのは誤り（黙って「終了」「未終了」のどちらかにしない）。
        """
        if not (self.is_final_season and self.phase is SeasonPhase.FINISHED):
            return False
        if not self.has_postseason:
            return True
        if self.postseason_settled is None:
            # 最適化モード（-O）でも消えないよう、assert ではなく例外にする
            raise RuntimeError("世界の終了には、ポストシーズンの状況を導いた見出しが要る（settled_context・settle）")
        return self.postseason_settled


@dataclass(frozen=True)
class WorldSummary:
    """世界ひとつの見出しの材料。世界の台帳・試合・日程から、まとめて読んだ値（集約は組み立てない）。"""

    world_id: int
    name: str
    start_year: int
    managed_team_id: int | None
    managed_team_name: str
    # 受け持つ球団のリーグ、無ければ世界の先頭のリーグ（リーグが無ければ None）
    default_league_id: int | None
    # 最後に試合をした日。まだ無ければ None
    last_played_on: date | None
    # 次の対戦の日（未消化の対戦の最小の日）。残っていなければ None
    next_fixture_on: date | None
    owner_id: int | None = None
    # 球団ごとの未消化の試合数（優勝争いの残り試合。日程の残っていない球団は載らない）
    remaining_by_team: Mapping[int, int] = field(default_factory=dict)
    # ポストシーズンの方式
    postseason_format: PostseasonFormat = PostseasonFormat.NONE
    # ポストシーズンの試合が1つでもあるか（方式を「なし」に変えた世界の、過去の年の表へのリンク）
    played_postseason: bool = False
    # ドラフト会議の記録がある年（会議を始めてから締めるまで。締めると記録は消える）。世界の一覧だけが読む（#298 D4）
    draft_year: int | None = None


@dataclass(frozen=True)
class OwnStanding:
    """受け持つ球団の、いまの順位と成績（世界の一覧の1行に出す）。"""

    rank: int
    wins: int
    losses: int
    ties: int
    games_behind: str


@dataclass(frozen=True)
class PennantWorldListRow:
    """世界の一覧の1行。オーナーは載せない（一覧は誰にでも見せるため）。"""

    context: WorldContext
    # 受け持つ球団が決まっていて、順位表に載っているときだけ
    own_standing: OwnStanding | None
    # 優勝の確定・マジック（#104）。確定でもマジック点灯でもなければ None
    race: OwnRace | None = None
    # いまの年度のドラフト会議を始めていて、まだ締めていない（指名を終えて締める前も含む。#298 D4）
    draft_in_progress: bool = False


@dataclass(frozen=True)
class ClubPlayerRow:
    """編成の画面に並べる、球団の選手1人（能力のある選手だけ）。"""

    player_id: int
    name: str
    position: Position
    # 外国人選手フラグ（「外国人」の印に使う事実）
    is_foreign: bool
    is_active: bool
    # 外国人選手のうち、FA 資格の取得でこの年の外国人枠の対象外（協約 第82条 (4)。枠の人数で数えない）
    quota_exempt: bool = False


@dataclass(frozen=True)
class ClubLineupRow:
    """オーダーの1枠。"""

    batting_order: int
    player_id: int
    name: str
    position: FieldingPosition


@dataclass(frozen=True)
class ClubPlanView:
    """球団の編成。**いま進めたときに使われる形**（手動が有効なら手動、無効なら自動）と、区画ごとの手動かどうか。

    `*_is_manual` が False の区画は、AI 監督の自動編成（提案）をそのまま映している。手動の区画で
    使えなくなっているものは区画が手動のまま（GM が自動に戻すまで）で、`notices` に理由が入り、
    中身はその日に使われる自動に落ちた形になる（Wiki「ペナントモードの仕組み」の「編成」）。
    自動のスタメンは先発の外国人を外国人枠に数えない目安で、外国人の投手が先発する日は実際の試合と違いうる
    （先発は日ごとの疲労で決まるため、画面では決めない）。試合の外国人枠は世界のリーグで最も厳しい規則で数えるので、
    自リーグの枠が緩い世界では、自リーグの試合の実際のスタメンと外国人の人数が違いうる。
    """

    team_id: int
    team_name: str
    year: int
    players: tuple[ClubPlayerRow, ...]
    active_ids: tuple[int, ...]
    lineup: tuple[ClubLineupRow, ...]
    rotation_ids: tuple[int, ...]
    closer_id: int | None
    # 抑えとローテーションを除く救援陣（セットアップ、中継ぎの順）
    bullpen_ids: tuple[int, ...]
    limits: ClubLimitsView
    counts: ClubRosterCounts
    # 保存済みの上書き（None は自動）。上の欄は「いま進めたときに使われる形」で、使えない上書きは自動に落ちた値になる。
    # 手動の区画の編集欄の初期値は、こちらから作る
    # （解決後の値から作ると、保存したときに GM の上書きが AI の形で置き換わる）
    saved_active_ids: tuple[int, ...] | None
    saved_lineup: tuple[ClubLineupRow, ...] | None
    saved_rotation_ids: tuple[int, ...] | None
    saved_closer_id: int | None
    active_is_manual: bool
    lineup_is_manual: bool
    rotation_is_manual: bool
    closer_is_manual: bool
    notices: tuple[ClubPlanNotice, ...] = ()


@dataclass(frozen=True)
class ClubLimitsView:
    """編成の枠（画面に出す上限と、選択肢。数は domain が出典で、テンプレートには書かない）。None は制限なし。"""

    active_size: int
    # 所属リーグの外国人枠（1軍登録。計・投手・野手）
    foreign: ForeignPlayerRules
    lineup_size: int
    rotation_size: int
    min_rotation_size: int
    min_active_pitchers: int
    # オーダーで選べる守備位置（画面に出す順）
    lineup_positions: tuple[FieldingPosition, ...]


@dataclass(frozen=True)
class ClubRosterCounts:
    """いまの 1軍の内訳（登録の画面の上部に出す）。"""

    total: int
    batters: int
    pitchers: int
    catchers: int
    foreign: int
    # 外国人のうち投手と野手（登録位置で数える）。外国人の人数は、この年の枠で数える人だけ
    foreign_pitchers: int
    foreign_batters: int
    # 1軍の外国人選手のうち、FA 資格の取得で枠の対象外の人数（上の人数に含めない）
    foreign_exempt: int = 0


@dataclass(frozen=True)
class ClubPlanNotice:
    """編成の上書きが使えない理由（`ClubPlanView` に添える。日付は持たない）。"""

    section: PlanSection
    reason: str
    # False なら区画は自動に落とさず、効かない理由を知らせるだけ
    falls_back: bool = True


# --- ペナントの編成画面（P5b） ---


@dataclass(frozen=True)
class ClubPitcherUsage:
    """投手1人の、次の試合日に向けた状態。保存せず、直近の登板から導く。"""

    player_id: int
    name: str
    is_foreign: bool
    # 次の試合日の直近 `FATIGUE_WINDOW_DAYS` 日（5日）に投げたか（古い日から）
    pitched_recently: tuple[bool, ...]
    # 前回の先発から何日経っているか（次の試合日の時点。先発の記録が無ければ None）
    days_since_start: int | None
    # 次の試合日に投げられるか（連投の上限に達していないか。上限はスタミナで決まる）
    can_pitch: bool
    # 次の試合日に投げたときの疲労の区分（ローテーションは先発したら、抑えと救援陣は救援で投げたら）。
    # エンジンが率に効かせる点と同じ式（`fatigue.pregame_fatigue_points`）から引く。次の試合日が無ければ「なし」
    fatigue: FatigueLevel


@dataclass(frozen=True)
class ClubPitchingUsage:
    """投手陣の状態（編成の「投手陣」タブに出す）。次の試合日が無ければ、状態は既定（投げられる・疲労なし）で返す。"""

    # 受け持つ球団の次の試合日（日程が残っていなければ None）
    next_game_on: date | None
    # `pitched_recently` の日付（古い日から）
    recent_days: tuple[date, ...]
    rotation: tuple[ClubPitcherUsage, ...]
    closer: ClubPitcherUsage | None
    bullpen: tuple[ClubPitcherUsage, ...]


# --- ペナントの GM ホーム（P4b） ---


@dataclass(frozen=True)
class PennantWorldList:
    """世界の一覧。ログインしている人の世界と、ほかの人の世界に分ける。オーナーの名前は載せない。"""

    mine: list[PennantWorldListRow]
    others: list[PennantWorldListRow]


@dataclass(frozen=True)
class PennantWorldQuota:
    """世界の一覧に、世界を作れる人（持ち主・編集者）にだけ出す、ワークスペースの使用量と上限（W6 #82）。

    使用量は作成の検査と同じ数え方（`WorldRepository.usage()`。作成者を問わず、このワークスペースの世界だけ）。
    """

    world_count: int
    max_worlds: int
    # 見込みの試合数（10シーズンぶんの公式戦）の合計と上限
    reserved_games: int
    max_games: int
    # 作成フォームの代わりに出す理由（作れるなら None。文言の出典は `WorkspaceQuota`）
    blocker: str | None
    # 分岐元に選べるリーグごとの見込みの試合数（リーグの id → 試合数。フォームのリーグの横に出す）
    league_reserves: Mapping[int, int]

    @property
    def reserved_games_display(self) -> str:
        return f"{self.reserved_games:,}"

    @property
    def max_games_display(self) -> str:
        return f"{self.max_games:,}"


@dataclass(frozen=True)
class OwnTeamSummary:
    """自軍の帯。順位・成績・勢い・残り試合。"""

    team_id: int
    team_name: str
    league_name: str
    phase: SeasonPhase
    # 試合がまだ無ければ順位は付かない
    rank: int | None
    wins: int
    losses: int
    ties: int
    winning_percentage: str
    # 首位は「—」
    games_behind: str
    games_played: int
    remaining_games: int
    # 直近10試合の成績（「6勝4敗」）と連続（「3連勝」）。試合が無ければ空
    last_ten: str
    streak: str
    # 開幕前だけ。日程の最初の日（日程がまだ無ければ既定の開幕日）
    opening_date: date | None
    # 締めた後の開幕前だけ。前年の最終順位と成績（「80勝60敗3分」）。前年の順位が無ければ None と空
    previous_year: int | None = None
    previous_rank: int | None = None
    previous_record: str = ""
    # 優勝争い（#104）。シーズン中・終了で、確定でもマジック点灯でもなければ None
    race: OwnRace | None = None

    @property
    def is_leader(self) -> bool:
        """首位か。domain の `StandingRow.is_leader` と同じ定義（1位）で、表示用の「ゲーム差」の表記には頼らない。"""
        return self.rank == 1

    @property
    def is_before_opening(self) -> bool:
        return self.phase is SeasonPhase.BEFORE_OPENING

    @property
    def is_finished(self) -> bool:
        return self.phase is SeasonPhase.FINISHED


@dataclass(frozen=True)
class UpcomingGame:
    """自軍の未消化の試合。"""

    played_on: date
    opponent_team_id: int
    opponent_name: str
    is_home: bool


@dataclass(frozen=True)
class AdvanceOption:
    """「進める」のボタン1つ。終わる日付と試合数は日程から事前に導く（日程がまだ無ければ None）。"""

    # `AdvanceTarget` の値（フォームで送る文字列）
    target: str
    label: str
    end_date: date | None
    games: int | None


@dataclass(frozen=True)
class GameNote:
    """1試合の見どころ。責任投手と本塁打。"""

    game_id: int
    winning_pitcher: str
    losing_pitcher: str
    save_pitcher: str
    home_runs: tuple[str, ...]


@dataclass(frozen=True)
class PeriodBatting:
    """ある期間の、選手1人の打撃の合計。"""

    player_id: int
    name: str
    # 期間の合計。安打・打率などは BattingLine が出典（内訳から導く）
    batting: BattingLine


@dataclass(frozen=True)
class PeriodPitching:
    """ある期間の、選手1人の投球の合計。"""

    player_id: int
    name: str
    wins: int
    losses: int
    saves: int


@dataclass(frozen=True)
class OwnGameResult:
    """自軍の1試合の結果（自軍から見た表記）。"""

    game_id: int
    played_on: date
    opponent_name: str
    is_home: bool
    # 「○」「●」「△」
    outcome: str
    own_score: int
    opponent_score: int
    winning_pitcher: str = ""
    losing_pitcher: str = ""
    save_pitcher: str = ""
    home_runs: tuple[str, ...] = ()


@dataclass(frozen=True)
class PeriodBatter:
    """期間の活躍（打者）。"""

    player_id: int
    name: str
    batting_average: str
    hits: int
    at_bats: int
    home_runs: int
    runs_batted_in: int


@dataclass(frozen=True)
class AdvanceSummary:
    """「進めた結果」のまとめ。`since` より後から `until` までの試合。"""

    since: date
    until: date
    wins: int
    losses: int
    ties: int
    # 期間の前と後の順位・首位との差。期間の前に試合が無ければ順位は None
    rank_before: int | None
    rank_after: int | None
    games_behind_before: str
    games_behind_after: str
    own_games: list[OwnGameResult]
    # 自軍の試合がちょうど1つのときだけ、そのスコアボード
    line_score_game: GameRow | None
    line_score: GameLineScore | None
    batters: list[PeriodBatter]
    pitchers: list[PeriodPitching]
    # 自軍以外の試合（新しい順。多いときは先頭から `other_games_omitted` を除いた分だけ）
    other_games: list[GameRow]
    other_games_omitted: int


@dataclass(frozen=True)
class KeyBatterRow:
    """主力打者の1行。"""

    player_id: int
    name: str
    batting_average: float
    home_runs: int
    runs_batted_in: int
    ops: float
    # 直近15日の打率。打数が無ければ空
    recent_average: str


@dataclass(frozen=True)
class KeyPitcherRow:
    """投手陣の1行。"""

    player_id: int
    name: str
    wins: int
    losses: int
    saves: int
    innings_pitched: str
    earned_run_average: float
    starts: int


@dataclass(frozen=True)
class TitleRaceRow:
    """タイトル争い。自軍の選手が上位にいる部門。"""

    department: str
    rank: int
    player_id: int
    player_name: str
    value: str
    leader_name: str
    leader_value: str


@dataclass(frozen=True)
class HomeStandings:
    """ホームの順位表。自軍のリーグを最初に出し、ほかのリーグは選んで切り替える。"""

    year: int
    # 切り替えの選択肢（試合のあるリーグ。自軍のリーグが先頭）
    leagues: list[LeagueOption]
    selected: LeagueStandings | None


@dataclass(frozen=True)
class PopularityCard:
    """GM ホームの「人気と観客動員」のカード（自軍。#208 E1）。

    人気はいまの年度の値（この機能より前の世界で行が無ければ初期値の50。進める処理が観客数に使う値と同じ）。
    観客動員はいまの年度の公式戦のホーム試合の合計（観客数のある試合だけ）。
    """

    year: int
    popularity: int
    # 前年の人気と、前年からの変化（「+3」「-2」「+0」）。前年の行が無ければ None と空
    previous: int | None
    change_label: str
    # 自軍のリーグの中での人気の順位（同じ値は同じ順位）とリーグの球団数
    league_rank: int
    league_team_count: int
    home_games: int
    attendance_total: int
    attendance_average: int

    @property
    def attendance_total_label(self) -> str:
        return attendance_label(self.attendance_total)

    @property
    def attendance_average_label(self) -> str:
        return attendance_label(self.attendance_average)


@dataclass(frozen=True)
class Money:
    """金額（円）と、その表記（億円。domain の `finance.money_label`）。#208 E2。"""

    amount: int

    @property
    def label(self) -> str:
        return money_label(self.amount)

    @property
    def is_negative(self) -> bool:
        return self.amount < 0


@dataclass(frozen=True)
class FinanceFigures:
    """球団 × 年の収支の金額（domain の `ClubFinance` を写したもの。#208 E2）。"""

    gate: Money
    broadcasting: Money
    sponsorship: Money
    merchandise: Money
    postseason: Money
    revenue: Money
    payroll: Money
    operations: Money
    expenses: Money
    # 補填前の収支・親会社の補填（合計と、上限を超えた分・残る赤字の分の2行。#40 K1b）・補填後の収支
    operating_balance: Money
    subsidy: Money
    overrun_subsidy: Money
    deficit_subsidy: Money
    balance: Money
    # その年の年俸の総額の上限（年額。#40 K1b）と、前年の収入が無く見込みから作った値か
    payroll_cap: Money
    cap_estimated: bool


@dataclass(frozen=True)
class ClubFinanceRow:
    """球団 × 年のチケットの値段と収支（#208 E2）。収支は保存せず導いた値。

    人気の行の無い年（この機能より前の年）は、作っていない値を見せないよう `popularity`・`figures` が None（「—」）。
    いまの年度は進める処理と同じく初期値で補う。`in_progress` はいまの年度の公式戦が終わっていない（年額の項目は
    消化した公式戦の割合で按分した途中経過）。
    """

    team_id: int
    year: int
    popularity: int | None
    # その年の値段（手動か、お任せ・AI の規則）と、手動か。人気の行の無い年は None
    ticket_price: TicketPrice | None
    manual_price: bool
    figures: FinanceFigures | None
    in_progress: bool
    # 公式戦・ポストシーズンのホーム試合の観客動員の合計
    regular_attendance: int
    postseason_attendance: int

    @property
    def price_label(self) -> str:
        """値段の表記（「やや高い」「標準（お任せ）」）。人気の行の無い年は空。"""
        if self.ticket_price is None:
            return ""
        return self.ticket_price.label if self.manual_price else f"{self.ticket_price.label}（お任せ）"

    @property
    def unit_price_label(self) -> str:
        """1人あたりの単価の表記（「4,000円」）。人気の行の無い年は空。"""
        return "" if self.ticket_price is None else f"{self.ticket_price.unit_price:,}円"

    @property
    def regular_attendance_label(self) -> str:
        return attendance_label(self.regular_attendance)


@dataclass(frozen=True)
class TicketPriceOption:
    """値段の段階ひとつの説明（経営の画面の表。段階と効きの出典は domain の `TicketPrice`）。#208 E2。"""

    price: TicketPrice
    unit_price: int
    # 入場率の平均への効き（「+0.08」）と、翌年の人気への効き（「-2.0」）
    fill_effect_label: str
    popularity_effect_label: str

    @property
    def label(self) -> str:
        return self.price.label

    @property
    def unit_price_label(self) -> str:
        return f"{self.unit_price:,}円"


@dataclass(frozen=True)
class ClubFinanceView:
    """経営の画面の材料（受け持つ球団。#208 E2）。

    - `current`: いまの年度の値段と収支（途中経過）
    - `history`: 前の年までの値段と収支（新しい年が先。人気の行の無い年は「—」）
    - `manual`: いまの年度の手動の値段（お任せなら None）、`auto_price`: いまの年度のお任せの値段（AI の規則）
    - `blocker`: 値段を変えられない理由（開幕した後など）。変えられるなら空
    """

    team_id: int
    team_name: str
    year: int
    current: ClubFinanceRow
    history: tuple[ClubFinanceRow, ...]
    manual: TicketPrice | None
    auto_price: TicketPrice
    blocker: str
    options: tuple[TicketPriceOption, ...]


@dataclass(frozen=True)
class PennantHome:
    """GM ホームの材料。状態は保存せず、日程と試合から導く。"""

    world: WorldContext
    own: OwnTeamSummary | None
    # 自軍の今後の日程（先頭が次の試合）
    upcoming: list[UpcomingGame]
    advance_options: list[AdvanceOption]
    # 二重送信の検出に使う「いまの今日」（日付、まだ試合が無ければ空）
    expected_today: str
    summary: AdvanceSummary | None
    standings: HomeStandings
    batters: list[KeyBatterRow]
    pitchers: list[KeyPitcherRow]
    titles: list[TitleRaceRow]
    # 順位表・主力・タイトルの年。締めた後の開幕前は前年（今季の成績がまだ無いため）
    stats_year: int
    shows_previous_season: bool
    # 最終シーズンを終えた世界の通算（#104）。終えていなければ None
    finale: WorldFinale | None = None
    # 自軍の人気と観客動員（#208 E1）。受け持つ球団が無ければ None
    popularity: PopularityCard | None = None
    # 自軍のいまの年度のチケットの値段と収支（途中経過。#208 E2）。受け持つ球団が無ければ None
    finance: ClubFinanceRow | None = None
    # 自軍のいまの年度の年俸の合計・平均・最高と前年との差（#40 K1a）。受け持つ球団が無ければ None
    payroll: PayrollSummary | None = None

    @property
    def season_finished(self) -> bool:
        return self.world.phase is SeasonPhase.FINISHED


@dataclass(frozen=True)
class WorldDeletion:
    """世界の削除の確認に出す、消えるものの規模。"""

    world: WorldContext
    season_count: int
    game_count: int


# --- ペナントの能力の表示（P4c） ---


@dataclass(frozen=True)
class RatingCell:
    """能力ひとつぶんの表示。「B 74」の区分と数値。

    区分の境目と目立たせ方は domain の `RatingGrade` が出典で、ここは写すだけ。
    """

    key: str  # 項目の識別子（並べ替えのキーと同じ）
    label: str  # ミート・球威など
    value: int
    grade: str  # S〜G
    emphasis: RatingEmphasis


@dataclass(frozen=True)
class OutlookCell:
    """受け持つ球団の選手の「見込み」（#308 P3）。`peak_age` 歳ごろの総合の見込みを、球団のスカウトの見立てで見た区分。

    区分と目立たせ方だけを持ち、見込みの数値も伸びしろも持たない（隠し値を見せない）。
    `grade` が None なのは `peak_age` 歳以上の選手（見込み＝今の能力。画面は「—」）。
    区分は domain の `outlook.outlook_grade` が出典で、写すだけ。
    """

    grade: str | None
    emphasis: RatingEmphasis
    peak_age: int


@dataclass(frozen=True)
class PlayerRatingsCard:
    """選手ページの「能力（年度）」カード。成長型・伸びしろは隠し値なので持たない。

    `outlook` は受け持つ球団に在籍する選手だけ（ほかの球団の選手・受け持つ球団の無い世界は None）。
    """

    year: int
    is_pitcher: bool
    cells: tuple[RatingCell, ...]
    outlook: OutlookCell | None = None


@dataclass(frozen=True)
class RatingColumn:
    """能力の表の1列。key は並べ替えのキー。"""

    key: str
    label: str


@dataclass(frozen=True)
class RatingsRow:
    """球団の能力の表の1行。能力がまだ無い選手は cells が空（画面では「—」）。"""

    id: int
    number: str
    name: str
    position: str
    is_foreign_player: bool
    age: int | None
    cells: tuple[RatingCell, ...]
    # 育成契約か（一覧の「育成」の印）
    is_developmental: bool = False
    # 野手: 打率・OPS。投手: 防御率（average の位置）・投球回
    batting_average: float = 0.0
    ops: float = 0.0
    earned_run_average: float = 0.0
    innings_pitched: str = ""


@dataclass(frozen=True)
class RatingsTable:
    """球団の能力の表（野手か投手のどちらか）。sort / descending は実際に使った並び。"""

    is_pitcher: bool
    year: int  # 能力の年度（試合・編成と同じ規則で決めた年）
    columns: tuple[RatingColumn, ...]
    rows: tuple[RatingsRow, ...]
    sort: str
    descending: bool


@dataclass(frozen=True)
class SeasonClosed:
    """シーズンを締めた結果。"""

    # 締めた年と、これから始まる年
    year: int
    next_year: int
    retired_count: int
    # AI の戦力外の人数（引退した選手を含まない。育成契約の満了は別）
    released_count: int
    # 育成から支配下への昇格の人数と、育成契約の満了で自由契約にした人数（#170）
    promoted_count: int
    expired_count: int
    # 新人（ドラフトの日本人）の人数（育成を含む）と、そのうち育成ドラフトの人数
    draftee_count: int
    development_draftee_count: int
    # 獲得した外国人（新外国人）の人数（#169）
    signed_foreign_count: int
    # ドラフト会議の本指名の1巡目の入札の重複（抽選）の件数（外れ1位の再入札の抽選も数える。入札の無い規則は0）
    first_round_lottery_count: int
    # 翌年の能力を作らなかった選手の数（締める年の能力が無かった選手）
    without_ratings_count: int
    # 引退・戦力外の選手を含んでいたため、自動に戻した編成の区画。受け持つ球団のぶん（無ければ空）
    reverted_sections: tuple[PlanSection, ...]
    # 自動に戻した球団の数（受け持ち以外も含む）
    reverted_club_count: int
    # 翌年の日程の試合数
    fixture_count: int
    # 新しく就いた監督の数（退いた監督の後任と、監督のいなかった球団への就任。#210 M1）
    manager_changes: int = 0
    # そのうち AI 球団が成績で解任した監督の数（#210 M2）
    manager_dismissals: int = 0
    # 契約更改（#40 K1a）の人数と、年俸の総額の増減（翌年 − 締めた年。円）
    renewal_count: int = 0
    renewal_change: int = 0
    # 年俸の上限（#40 K1b）で獲得しなかった外国人の人数（全球団。AI の補いたかった人数と GM の指名のうち）
    cap_trimmed_count: int = 0
    # 契約更改で保留した選手の人数（#40 K1c。全球団と、受け持つ球団のぶん）。妥結額と希望額は出さない
    holdout_count: int = 0
    own_holdout_count: int = 0


@dataclass(frozen=True)
class SeasonCloseOption:
    """「シーズンを締める」の出せる状態。画面が、ボタンを出すか理由を出すかを決める材料。"""

    # 締める年（最後に試合をした年）。まだ試合をしていなければ None
    year: int | None
    # 締めた後の年。締められないときも、年が分かれば入れる
    next_year: int | None
    can_close: bool
    # 締められない理由（締められるときは空）
    reason: str = ""
    # 受け持つ球団の戦力外を手動で指名した人数（保存した指名の件数。締めるときに引退で除かれる選手も数える）。
    # None は自動（締められないときも None）
    release_count: int | None = None
    # 受け持つ球団の育成の手動の指名（#170 P2）で、支配下に登録する人数と自由契約にする人数（保存した指名の件数）。
    # None は自動（締められないときも None）
    development_promote_count: int | None = None
    development_release_count: int | None = None
    # 受け持つ球団の外国人の手動の指名（#169 F2）で獲得する候補の人数（保存した指名の件数。締めるときに枠に
    # 収まらない分は獲得しない）。None はお任せ（締められないときも None）
    foreign_signing_count: int | None = None


@dataclass(frozen=True)
class ReleasePlayerRow:
    """「戦力外」タブに並べる、受け持つ球団の支配下の選手1人（育成は外せないので並べない）。"""

    player_id: int
    name: str
    position: Position
    is_foreign: bool


@dataclass(frozen=True)
class ReleasePlanView:
    """編成画面の「戦力外」タブの材料。シーズン終了で締められるときだけ作る。

    `is_manual` が False なら自動（AI と同じ規則で締めるときに決める）で、`chosen_ids` は空。
    """

    team_id: int
    team_name: str
    # 締める年（指名はこの年のオフにだけ使う）
    year: int
    is_manual: bool
    chosen_ids: frozenset[int]
    players: tuple[ReleasePlayerRow, ...]
    # 指名を変えられない理由（その年のドラフト会議を始めた。domain の `pre_draft_input_blocker`）。変えられるなら空。
    # 画面は指名を読むだけにして理由を出す（#297 D3）
    blocker: str = ""

    @property
    def can_change(self) -> bool:
        return not self.blocker


# --- ドラフト会議（#297 D3） ---


def draft_round_label(round_number: int, *, is_development: bool) -> str:
    return f"{'育成' if is_development else ''}{round_number}巡目"


@dataclass(frozen=True)
class DraftTurnView:
    """会議の次の番（domain の `DraftTurn` に球団の名前と、受け持つ球団の番かを足したもの）。"""

    team_id: int
    team_name: str
    # 区分の中の巡（本指名・育成それぞれ1から）と、入札の回（入札の巡だけ。指名の巡は1）
    round_number: int
    is_bid: bool
    attempt: int
    is_development: bool
    is_mine: bool

    @property
    def round_label(self) -> str:
        """「1巡目」「育成2巡目」（区分の中の巡）。"""
        return draft_round_label(self.round_number, is_development=self.is_development)


@dataclass(frozen=True)
class DraftLotteryView:
    """入札の重複と抽選の結果（入札した球団と当たった球団の名前）。`bidder_ids` は入札した球団の id（名前と同じ順。
    画面が受け持つ球団の外れを見分ける）。"""

    bidders: tuple[str, ...]
    winner: str
    bidder_ids: tuple[int, ...] = ()

    @property
    def label(self) -> str:
        """「3球団競合」（表記の出典は domain の `draft_lottery.contest_label`）。"""
        return contest_label(len(self.bidders))


@dataclass(frozen=True)
class DraftBoardColumn:
    """ドラフトの盤（巡 × 球団）の列ひとつ（球団）。"""

    team_id: int
    team_name: str
    is_mine: bool


@dataclass(frozen=True)
class DraftBoardCell:
    """盤のセル（球団がその巡で指名した選手）。`player_id` は入団した選手（オフの結果だけ。会議の途中は None）。"""

    team_id: int
    name: str
    position: str
    player_id: int | None = None
    lottery: DraftLotteryView | None = None


@dataclass(frozen=True)
class DraftBoardRow:
    """盤の行ひとつ（本指名か育成の巡）。`cells` は列と同じ順で、その巡で指名しなかった球団は None。"""

    round_label: str
    is_development: bool
    cells: tuple[DraftBoardCell | None, ...]


@dataclass(frozen=True)
class DraftBoard:
    """ドラフトの盤（行＝本指名の巡 → 育成の巡、列＝球団）。会議の画面とオフの結果が同じ部分テンプレートで出す。"""

    columns: tuple[DraftBoardColumn, ...]
    rows: tuple[DraftBoardRow, ...]


@dataclass(frozen=True)
class DraftMoveRow:
    """会議で確定した動きひとつ（domain の `DraftMove` に名前を足したもの）。選択終了は候補が無い（名前は空）。"""

    seq: int
    team_id: int
    team_name: str
    kind: DraftActionKind
    round_number: int
    is_development: bool
    prospect_key: int | None
    prospect_name: str
    position: Position | None
    lottery: DraftLotteryView | None = None

    @property
    def round_label(self) -> str:
        return draft_round_label(self.round_number, is_development=self.is_development)


@dataclass(frozen=True)
class DraftRoundRow:
    """いまの巡の指名順の1球団（この巡で確定した動きがあれば `move`）。"""

    team_id: int
    team_name: str
    is_mine: bool
    move: DraftMoveRow | None


@dataclass(frozen=True)
class DraftProspectRow:
    """会議の候補ひとり。能力は見せず、受け持つ球団のスカウトの見立ての見込みの区分（`projected_grade`）だけを出す
    （伸びしろ・球団の好みは出さない。#297 Q4）。"""

    key: int
    name: str
    position: Position
    route: DraftRoute
    age: int
    grade: RatingGrade
    # 指名された球団の名前（まだ指名されていなければ空）
    taken_by: str
    # 受け持つ球団がいま入札・指名できるか（domain の `DraftState.selectable`。`apply` と同じ検査）
    selectable: bool
    # 指名済みか（並べ替えで末尾に回す。domain の `sorting.ListedProspect`）。表示の名前ではなく指名の有無から立てる
    is_taken: bool = False

    @property
    def route_label(self) -> str:
        return self.route.label


@dataclass(frozen=True)
class DraftMeetingView:
    """ドラフト会議の画面の材料（#297 D3）。

    - `blocker`: 会議を開けない理由（公式戦・ポストシーズンの途中・締めた後・最終シーズン・受け持つ球団が無い）。
      空なら開ける（始めていなければ「会議を始める」を出せる）
    - `changed`: 会議を始めた後にコードが変わって、保存した会議を再生できない（`DraftChanged`。
      「会議をやり直す」だけを出す）
    - `last_seq`: 最後の行動の番号。書き込みの操作に `expected_seq` として送り返す
    - `prospects`: 候補（`position_filter`・`route_filter` で絞り、`sort`・`descending` で並べたもの。
      domain の `sorting.filter_prospects`・`sort_prospects`。指名済みは末尾）。`prospect_total` は絞る前の人数
    - `board`: 受け持つ球団のリーグの盤（巡 × 球団。#298 D4）
    """

    year: int | None
    status: DraftMeetingStatus
    blocker: str
    managed_team_id: int | None
    last_seq: int = 0
    changed: bool = False
    turn: DraftTurnView | None = None
    round_rows: tuple[DraftRoundRow, ...] = ()
    own_moves: tuple[DraftMoveRow, ...] = ()
    recent_moves: tuple[DraftMoveRow, ...] = ()
    prospects: tuple[DraftProspectRow, ...] = ()
    sort: str = ""
    descending: bool = False
    can_pass: bool = False
    # 指名できる候補がいないときだけ、受け持つ球団の番を AI に任せられる（AI は候補を足して指名する）
    can_delegate: bool = False
    prospect_total: int = 0
    # 絞り込みの選択肢（候補にいる位置と経歴。並びは値オブジェクトの定義の順）と、実際に使った値（None は絞らない）
    position_choices: tuple[Position, ...] = ()
    route_choices: tuple[DraftRoute, ...] = ()
    position_filter: Position | None = None
    route_filter: DraftRoute | None = None
    board: DraftBoard | None = None

    @property
    def can_start(self) -> bool:
        return self.status is DraftMeetingStatus.NOT_STARTED and not self.blocker

    @property
    def is_my_turn(self) -> bool:
        return self.turn is not None and self.turn.is_mine

    @property
    def is_in_progress(self) -> bool:
        """始めて、まだ終わっていない（再生できない会議も含む。締められない）。"""
        return self.status is DraftMeetingStatus.IN_PROGRESS

    @property
    def is_finished(self) -> bool:
        return self.status is DraftMeetingStatus.FINISHED


@dataclass(frozen=True)
class DraftStep:
    """会議の書き込み（始める・指名・選択終了・お任せ）の結果。`moves` はその操作で確定した動き（AI の分も含む。
    画面の「抽選の結果」などの知らせに使う）。"""

    year: int
    last_seq: int
    moves: tuple[DraftMoveRow, ...]
    is_complete: bool


# --- 期中の支配下登録（編成の「育成」タブ。#170 P3a） ---


@dataclass(frozen=True)
class DevelopmentPlayerFacts:
    """受け持つ球団の育成選手ひとり（参照クエリ `DevelopmentRosterQuery` が読んだ値）。

    `joined_year` は今の在籍の開始年（育成契約の起点の材料。`development.contract_start_year`）、
    `tenure` はその球団での在籍と登録位置・プロフィール（年齢と見込みの材料）。
    """

    player_id: int
    name: str
    number: str
    joined_year: int
    tenure: ClubTenure


@dataclass(frozen=True)
class DevelopmentRoster:
    """球団の育成選手と、支配下の人数・上限（支配下に登録できるかの材料）。"""

    team_name: str
    # その年に支配下の選手の数（判定は domain の `ContractStatus.in_year`。集約の `registered_player_count` と同じ）
    registered_count: int
    # リーグの支配下の上限。None は無制限
    registered_limit: int | None
    players: tuple[DevelopmentPlayerFacts, ...]


@dataclass(frozen=True)
class DevelopmentSquadPlayer:
    """AI の期中の昇格の候補ひとり（育成選手の id と登録位置、外国人か）。"""

    player_id: int
    position: Position
    # 外国人選手か（昇格した後の1軍の外国人枠で数える。#169 F3 の AI の期中の獲得の材料）
    is_foreign: bool


@dataclass(frozen=True)
class DevelopmentSquad:
    """球団ひとつの育成選手と支配下の人数・使っている背番号（AI の期中の昇格の材料。#170 P3b）。"""

    team_id: int
    # その年に支配下の選手の数（判定は domain の `ContractStatus.in_year`。`DevelopmentRoster` と同じ）
    registered_count: int
    # リーグの支配下の上限。None は無制限
    registered_limit: int | None
    # その年に在籍する選手（支配下・育成とも）の背番号
    numbers: frozenset[str]
    # その年に在籍する外国人の人数（支配下・育成とも。#169 F3 の保有の上限で数える）
    foreign_count: int
    players: tuple[DevelopmentSquadPlayer, ...]


@dataclass(frozen=True)
class DevelopmentPlayerRow:
    """「育成」タブの1行。能力が無い選手は `overall` が None・`cells` が空。"""

    player_id: int
    name: str
    number: str
    position: Position
    # その年の4月1日の年齢（締める処理・見込みと同じ。`offseason_player.player_age`）
    age: int
    overall: RatingCell | None
    cells: tuple[RatingCell, ...]
    outlook: OutlookCell | None
    # 育成契約の何年目か（`development.contract_season`）
    contract_season: int
    # この年のオフに育成契約が満了するか（`development.is_contract_expiring`）
    is_expiring: bool


@dataclass(frozen=True)
class MidseasonRegistrationView:
    """編成の「育成」タブの材料。補強の窓（締めた後〜7月31日）の中だけで作る。

    `blocked_reason` は支配下の上限で登録できないときの理由（行ごとのボタンの代わりに出す）。
    """

    team_id: int
    team_name: str
    # 次の公式戦の年（能力・年齢・何年目を見る年）
    year: int
    # 次の公式戦の日（登録した選手が出られる最初の日。POST で送ってもらい、古い画面を弾く）
    next_game_on: date
    # 補強の期限の日（`ReinforcementWindow.deadline`）
    deadline: date
    registered_count: int
    registered_limit: int | None
    blocked_reason: str | None
    players: tuple[DevelopmentPlayerRow, ...]


@dataclass(frozen=True)
class DevelopmentPlanRow:
    """オフの「育成」タブの1行（#170 P2）。`choices` はその選手に選べる扱い（`DevelopmentDecision.choices_for`）、
    `decision` は保存した扱い（自動のとき・保存した指名に無い選手は「何も変えない」扱い）。"""

    player: DevelopmentPlayerRow
    choices: tuple[DevelopmentDecision, ...]
    decision: DevelopmentDecision


@dataclass(frozen=True)
class DevelopmentPlanView:
    """編成の「育成」タブのオフの形の材料（#170 P2）。公式戦を終えてから締めるまで（ポストシーズン中も）だけ作る。

    `is_manual` が False なら自動（AI と同じ規則で締めるときに決める）。
    """

    team_id: int
    team_name: str
    # 締める年（指名はこの年のオフにだけ使う）
    year: int
    is_manual: bool
    registered_count: int
    registered_limit: int | None
    rows: tuple[DevelopmentPlanRow, ...]
    # 指名を変えられない理由（その年のドラフト会議を始めた。domain の `pre_draft_input_blocker`）。変えられるなら空
    blocker: str = ""

    @property
    def can_change(self) -> bool:
        return not self.blocker

    @property
    def promote_count(self) -> int:
        return sum(1 for row in self.rows if row.decision is DevelopmentDecision.PROMOTE)

    @property
    def release_count(self) -> int:
        return sum(1 for row in self.rows if row.decision is DevelopmentDecision.RELEASE)


@dataclass(frozen=True)
class ForeignHeldRow:
    """「外国人」タブの、受け持つ球団にいま在籍する外国人ひとり（#169 F2）。

    `counts_toward_quota` は枠を見る年（オフの形は翌シーズン＝締める年 + 1、期中の形はその年。#169 F3）の外国人枠で
    数えるか（FA 資格の取得で枠外なら False。
    判定は domain の `counts_toward_foreign_quota`）。`is_development` は育成（保有の人数には数え、
    1軍の枠には出ない）。
    """

    player_id: int
    name: str
    position: Position
    is_development: bool
    counts_toward_quota: bool


@dataclass(frozen=True)
class ForeignCandidateRow:
    """「外国人」タブの候補ひとり（#169 F2）。能力は見せず、受け持つ球団のスカウトの見立て（`overall`・`cells`）と
    見込みの区分（`outlook`）だけを出す（2026-10-25 ユーザー決定 Q4 A）。

    `index` は候補の鍵の添字（オフは締める年のオフの候補。`foreign_market.offseason_key`。期中はその年の期中の候補。
    `midseason_key`。#169 F3）で、フォームはこれを送る。
    `age` は入団する年（オフは締める年 + 1、期中はその年）の4月1日時点の年齢。
    `salary` は獲得したときの入団する年の年俸（見立てから。`foreign_market.candidate_salary`。#40 K1b）、
    `within_cap` は獲得しても年俸の上限に収まるか（期中だけ見る。オフは締めるときに確かめるのでいつも True）。
    """

    index: int
    name: str
    position: Position
    age: int
    background: ForeignBackground
    overall: RatingCell
    cells: tuple[RatingCell, ...]
    outlook: OutlookCell
    is_chosen: bool
    salary: Salary
    within_cap: bool = True


@dataclass(frozen=True)
class ForeignSigningPlanView:
    """編成の「外国人」タブの材料（#169 F2）。公式戦を終えてから締めるまで（ポストシーズン中も）だけ作る。

    - `is_manual` が False ならお任せ（AI と同じ規則で締めるときに選ぶ）。True なら `candidates` の `is_chosen` が指名
    - `players`: いま在籍する外国人（育成を含む）
    - `active_rules`: 1軍の外国人枠（リーグの `ForeignPlayerRules`）
    - 年俸の上限（#40 K1b）: `cap` は翌年の上限（締める年の収入から）、`current_total` は締める年の年俸の合計
      （更改の前）、`rookie_reserve` は新人の取り置き（ふだんの新人の人数ぶん）、`room` は残りの見込み
      （上限 − 合計 − 取り置き。更改と戦力外の前の見込みで、締めるときに確定する。負は超過）
    - `blocker`: 指名を変えられない理由（その年のドラフト会議を始めた。`pre_draft_input_blocker`）。変えられるなら空
    """

    team_id: int
    team_name: str
    # 締める年（候補はこの年のオフの候補で、入団は翌年）
    year: int
    is_manual: bool
    players: tuple[ForeignHeldRow, ...]
    active_rules: ForeignPlayerRules
    candidates: tuple[ForeignCandidateRow, ...]
    cap: Money
    cap_estimated: bool
    current_total: Money
    rookie_reserve: Money
    room: Money
    blocker: str = ""

    @property
    def can_change(self) -> bool:
        return not self.blocker

    @property
    def held_count(self) -> int:
        return len(self.players)

    @property
    def quota_exempt_count(self) -> int:
        return sum(1 for row in self.players if not row.counts_toward_quota)

    @property
    def chosen_count(self) -> int:
        return sum(1 for row in self.candidates if row.is_chosen)


@dataclass(frozen=True)
class MidseasonPromotion:
    """期中に支配下に登録した結果（画面のメッセージに使う）。"""

    player_id: int
    name: str
    number: str
    registered_on: date


@dataclass(frozen=True)
class MidseasonForeignView:
    """編成の「外国人」タブの期中の形の材料（#169 F3）。補強の窓（締めた後〜7月31日）の中だけで作る。

    - `players`: いま在籍する外国人（育成を含む）。`counts_toward_quota` はその年（`year`）の外国人枠で数えるか
    - `candidates`: その年の期中の候補（見せるのは受け持つ球団のスカウトの見立てだけ。`is_chosen` はいつも False）
    - `blocked_reason`: 獲得できない理由（1年の上限・支配下の上限）。行ごとのボタンの代わりに出す。
      獲得できるなら None。年俸の上限に収まらない候補は、行ごとにボタンの代わりに「上限を超える」（`within_cap`）
    - `payroll`・`cap`・`room`: その年の年俸の合計・上限・残り（#40 K1b。残りは負なら超過）
    """

    team_id: int
    team_name: str
    # 次の公式戦の年（候補・能力・年齢・枠を見る年）
    year: int
    # 次の公式戦の日（獲得した選手が出られる最初の日。POST で送ってもらい、古い画面を弾く）
    next_game_on: date
    # 補強の期限の日（`ReinforcementWindow.deadline`）
    deadline: date
    players: tuple[ForeignHeldRow, ...]
    active_rules: ForeignPlayerRules
    # その年に期中に獲得した人数と、1年の上限
    signed_this_season: int
    signing_limit: int
    registered_count: int
    registered_limit: int | None
    candidates: tuple[ForeignCandidateRow, ...]
    payroll: Money
    cap: Money
    room: Money
    blocked_reason: str | None = None

    @property
    def held_count(self) -> int:
        return len(self.players)

    @property
    def quota_exempt_count(self) -> int:
        return sum(1 for row in self.players if not row.counts_toward_quota)

    @property
    def can_sign(self) -> bool:
        return not self.blocked_reason

    @property
    def is_done(self) -> bool:
        """その年の期中の獲得を上限まで済ませたか（次に引く候補はその年には獲得できないので、候補を出さない）。"""
        return self.signed_this_season >= self.signing_limit


@dataclass(frozen=True)
class MidseasonSigning:
    """期中に外国人を獲得した結果（画面のメッセージに使う）。"""

    player_id: int
    name: str
    number: str
    position: Position
    registered_on: date


# --- オフの結果と能力の推移（P6c） ---


@dataclass(frozen=True)
class OffseasonPlayerFact:
    """オフの結果の材料になる選手ひとり。在籍・プロフィール・締める年と翌年の能力から読んだ値（保存した結果ではない）。

    `before` は締める年の能力、`after` は翌年の能力。引退した選手は `after` が、新人は `before` が無い。
    """

    player_id: int
    name: str
    position: Position
    team_id: int
    team_name: str
    league_id: int
    number: int
    profile: Profile
    before: BatterRatings | PitcherRatings | None
    after: BatterRatings | PitcherRatings | None
    # 在籍の退団の経路（引退・戦力外）。None は不明（経路を記録する前に締めた年）か、退団していない
    left_via: DepartureRoute | None = None
    # 締める年の契約区分が育成だったか（育成契約の満了の自由契約・昇格した選手を見分ける。#170）
    was_development: bool = False
    # 昇格前の背番号（昇格していなければ空）
    number_before_promotion: str = ""


@dataclass(frozen=True)
class OffseasonFacts:
    """締めた年の、世界全体のオフの材料（引退・退団・戦力外の選手、新人、残る選手、昇格した選手）。"""

    leagues: tuple[LeagueOption, ...]
    retired: tuple[OffseasonPlayerFact, ...]
    rookies: tuple[OffseasonPlayerFact, ...]
    # 締める年と翌年の両方の能力がある、残った選手
    retained: tuple[OffseasonPlayerFact, ...]
    # オフに育成から支配下に上がった選手（翌年の年で昇格した在籍。#170）
    promoted: tuple[OffseasonPlayerFact, ...] = ()
    # 世界の球団（盤の列と、抽選に入札した球団の名前。#298 D4）
    teams: tuple[OffseasonTeam, ...] = ()
    # 締めた年のドラフトの抽選の記録（指名された選手に付く。D4 より前に締めた年は無い）
    lotteries: tuple[DraftLotteryRecord, ...] = ()


@dataclass(frozen=True)
class OffseasonTeam:
    """オフの結果の盤の列になる球団（id の順）。"""

    id: int
    name: str
    league_id: int


@dataclass(frozen=True)
class OffseasonRetiredRow:
    """オフの結果の「引退・退団・戦力外」の1行。"""

    player_id: int
    name: str
    team_id: int
    team_name: str
    number: int
    position: str
    # 締める年の開幕時点の満年齢
    age: int | None
    # 退団の経路が戦力外なら「戦力外」。ほか（引退・経路が不明）は外国人が「退団」、日本人が「引退」
    leaving: str
    # 締める年の総合（能力が無い選手は None）
    rating: RatingCell | None
    # 締める年に育成だったか（画面は育成のバッジ。育成の「戦力外」は育成契約の満了の自由契約。#170 Q3）
    is_development: bool = False


@dataclass(frozen=True)
class OffseasonPromotedRow:
    """オフの結果の「支配下登録（昇格）」の1行（#170）。"""

    player_id: int
    name: str
    team_id: int
    team_name: str
    # 昇格後の背番号と、昇格前（育成）の背番号
    number: str
    number_before: str
    position: str
    # 翌年の開幕時点の満年齢
    age: int | None
    # 翌年の総合（能力が無い選手は None）
    rating: RatingCell | None


@dataclass(frozen=True)
class OffseasonRookieRow:
    """オフの結果の「新人」の1行。"""

    player_id: int
    name: str
    team_id: int
    team_name: str
    number: int
    position: str
    # 翌年の開幕時点の満年齢
    age: int | None
    # 高校・大学・社会人、獲得した外国人は「新外国人（前所属）」
    route: str
    rating: RatingCell | None
    # ドラフトの指名の順位（「1位」。`DraftPick.order_label`）。獲得した外国人など指名の無い選手は空
    pick: str = ""
    # 抽選で当たった新人の抽選（「3球団競合」。#298 D4）
    lottery: DraftLotteryView | None = None


@dataclass(frozen=True)
class OffseasonChangeRow:
    """オフの結果の「能力の変化」の1行。総合（野手は打撃、投手は抑える力）の、締める年から翌年への変化。"""

    player_id: int
    name: str
    team_id: int
    team_name: str
    position: str
    # 翌年の開幕時点の満年齢
    age: int | None
    before: RatingCell
    after: RatingCell
    # 「+2.3」のように符号つき
    delta_label: str
    delta: float


@dataclass(frozen=True)
class OffseasonPopularityRow:
    """オフの結果の「人気」の1行（球団ひとつ。#208 E1）。締めた年 Y の人気から翌年 Y+1 の人気への変化。"""

    team_id: int
    team_name: str
    is_own: bool
    before: int | None
    after: int
    # 変化（「+3」「-2」「+0」）。締めた年の値が無ければ空
    change_label: str
    # 締めた年の公式戦のホーム試合の観客動員（合計と1試合平均）。観客数のある試合が無ければ 0
    attendance_total: int
    attendance_average: int

    @property
    def attendance_total_label(self) -> str:
        return attendance_label(self.attendance_total)

    @property
    def attendance_average_label(self) -> str:
        return attendance_label(self.attendance_average)


@dataclass(frozen=True)
class OffseasonFinanceRow:
    """オフの結果の「収支」の1行（球団ひとつ。締めた年 Y の値段と収支。#208 E2）。"""

    team_id: int
    team_name: str
    is_own: bool
    finance: ClubFinanceRow


@dataclass(frozen=True)
class OffseasonSummary:
    """Y年オフの結果ページの材料。"""

    year: int
    next_year: int
    own_team_id: int | None
    own_team_name: str
    own_retired: tuple[OffseasonRetiredRow, ...]
    own_rookies: tuple[OffseasonRookieRow, ...]
    own_promoted: tuple[OffseasonPromotedRow, ...]
    # 自軍の残った選手の全員。差の大きい順
    own_changes: tuple[OffseasonChangeRow, ...]
    leagues: tuple[LeagueOption, ...]
    selected_league_id: int | None
    # 選んだリーグの引退・退団・戦力外と新人
    retired: tuple[OffseasonRetiredRow, ...]
    rookies: tuple[OffseasonRookieRow, ...]
    promoted: tuple[OffseasonPromotedRow, ...]
    # 世界全体の人数（引退・退団・戦力外の合計と、そのうち戦力外（育成契約の満了を含む）。新人。昇格）
    retired_total: int
    released_total: int
    rookie_total: int
    promoted_total: int
    # 成長と衰えの大きかった選手（世界全体の上位）
    risers: tuple[OffseasonChangeRow, ...]
    decliners: tuple[OffseasonChangeRow, ...]
    # 選んだリーグのドラフトの盤（巡 × 球団。#298 D4）。指名の無い年（順位を持たない移した選手だけ）は None
    board: DraftBoard | None = None
    # 選んだリーグの球団の人気の変化と、締めた年の観客動員（#208 E1）。この機能より前に締めた年は空
    popularity: tuple[OffseasonPopularityRow, ...] = ()
    # 選んだリーグの球団の締めた年の収支（#208 E2。補填前の収支の高い順）。人気の行の無い年は空
    finance: tuple[OffseasonFinanceRow, ...] = ()
    # 締めた年の契約更改（#40 K1a）。契約を記録する前に締めた年は None（節ごと出さない）
    renewals: RenewalSummary | None = None


@dataclass(frozen=True)
class TeamSpan:
    """選手の在籍ひとつぶん（加入年〜退団年。退団年が空なら現在も在籍）。"""

    team_id: int
    team_name: str
    from_year: int
    to_year: int | None


@dataclass(frozen=True)
class ClubStint:
    """球団での在籍ひとつぶん（加入年〜退団年。退団年が空なら現在も在籍）。

    domain の `offseason_player.TenureSpan` を満たす。"""

    team_id: int
    from_year: int
    to_year: int | None


@dataclass(frozen=True)
class ClubTenure:
    """選手ひとりの、ある球団での在籍（古い順）と、年齢・見込みの材料（登録位置・プロフィール）。

    在籍の選手の見込みの見立て（#308 P3。在籍年数で精度が上がる）に使う。参照クエリ（`ClubTenureQuery`）が作る。
    """

    position: Position
    profile: Profile
    stints: tuple[ClubStint, ...]


@dataclass(frozen=True)
class RatingsHistoryFacts:
    """選手ひとりの能力の推移の材料。年ごとの能力と、在籍・生年月日。"""

    profile: Profile
    spans: tuple[TeamSpan, ...]
    ratings: tuple[PlayerRatings, ...]


@dataclass(frozen=True)
class RatingsHistoryRow:
    """能力の推移の1行（1年ぶん）。"""

    year: int
    # その年の開幕時点の満年齢
    age: int | None
    team_name: str
    cells: tuple[RatingCell, ...]
    overall: RatingCell
    # 引退した選手の最後の年
    is_final_year: bool


@dataclass(frozen=True)
class PlayerRatingsHistory:
    """選手ページの「能力の推移」。古い年から。"""

    rows: tuple[RatingsHistoryRow, ...]


# --- 戦力分析（球団×年度の編成） ---


@dataclass(frozen=True)
class ContractFacts:
    """在籍の契約の事実。その年の区分・背番号を導く材料を、在籍の値のまま持つ。

    number は最新の背番号（昇格後）。年ごとの値はドメインの `ContractStatus.in_year`・
    `jersey_number_in` で導く（ここに判定を書かない）。
    """

    number: str
    signed_as: ContractStatus
    promoted_year: int | None
    number_before_promotion: str | None

    def contract_in(self, year: int) -> ContractStatus:
        return ContractStatus.in_year(self.signed_as, self.promoted_year, year)

    def number_in(self, year: int) -> str:
        before = None if self.number_before_promotion is None else JerseyNumber(self.number_before_promotion)
        return jersey_number_in(JerseyNumber(self.number), self.promoted_year, before, year).value


@dataclass(frozen=True)
class AnalysisRosterRow:
    """戦力分析の材料。その年に在籍していた選手1人。生年月日と利きは値のまま持つ。"""

    player_id: int
    name: str
    contract: ContractFacts
    position: Position
    birth_date: date | None
    throws: Handedness | None
    bats: Handedness | None
    is_foreign_player: bool
    # FA 取得の見込み（学歴の区分とプロ入り。`ProEntry`）の材料
    draft: DraftPick | None = None
    high_school: str = ""
    university: str = ""
    corporate_team: str = ""


@dataclass(frozen=True)
class PlayerYearSpan:
    """選手のその年の初出場日と最終出場日（打撃・投球の明細の試合日。どのチームでの出場も含む）。"""

    player_id: int
    year: int
    first_on: date
    last_on: date


@dataclass(frozen=True)
class PlayerContractStint:
    """選手の在籍1件の契約の事実（どのチームの在籍も含む）。育成だった年を導く材料。"""

    player_id: int
    from_year: int
    to_year: int | None
    contract: ContractFacts


@dataclass(frozen=True)
class ServiceHistory:
    """FA 取得の見込みの材料。在籍選手の、表示年までの年ごとの出場の幅と在籍の契約。"""

    spans: list[PlayerYearSpan]
    stints: list[PlayerContractStint]
    # 在籍選手の FA 宣言（表示年まで）。宣言の翌年から数え直す（再取得）ために使う
    declarations: list[DeclarationFact]
    # 試合の記録がある最初の年（これより前の年は数えられない）。記録が無ければ None
    records_from_year: int | None = None


@dataclass(frozen=True)
class FaSubject:
    """FA の推定の対象の選手1人（`free_agency.FaPlayer` の形）と、数え始めを決める最初の在籍の加入年。

    外国人枠の対象外を導く前段の絞り込み（出場を読む前に、取得しえない選手を外す）に使う。
    """

    player_id: int
    draft: DraftPick | None
    is_foreign_player: bool
    high_school: str
    university: str
    corporate_team: str
    # 範囲の中の在籍のうち最初の加入年（読んだ年まで）。在籍が無ければ None
    first_stint_year: int | None


@dataclass(frozen=True)
class FaSubjects:
    """外国人枠の対象外を導く前段の材料。選手の属性・FA 宣言・記録のある最初の年（読んだ年まで）。"""

    subjects: list[FaSubject]
    declarations: list[DeclarationFact]
    # 試合の記録がある最初の年。記録が無ければ None
    records_from_year: int | None


@dataclass(frozen=True)
class FielderUsage:
    """野手の守備位置ごとの出場数と先発数（その年・そのチーム）。位置が空なら None。"""

    player_id: int
    position: FieldingPosition | None
    games: int
    starts: int


@dataclass(frozen=True)
class PitcherUsage:
    """投手の登板数と先発数（その年・そのチームの試合）。"""

    player_id: int
    games: int
    starts: int


@dataclass(frozen=True)
class MoveStintRow:
    """入退団の材料。そのチームで加入年か退団年がその年の在籍1件と、その選手の登録。"""

    stint_id: int
    team_id: int
    player_id: int
    name: str
    contract: ContractFacts
    position: Position
    from_year: int
    to_year: int | None
    throws: Handedness | None = None
    bats: Handedness | None = None
    # 入団の経路。None は不明
    acquired_via: AcquisitionRoute | None = None


@dataclass(frozen=True)
class DeclarationFact:
    """入退団の判定に使う、選手の FA 宣言1件。結果（残留・移籍）は持たず、在籍から導く。"""

    player_id: int
    year: int
    kind: FreeAgencyKind


@dataclass(frozen=True)
class RelatedStint:
    """入退団の判定に使う、選手の在籍1件（他のチームを含む）。チーム名は前所属・移籍先の表示用。"""

    stint_id: int
    player_id: int
    team_id: int
    team_name: str
    from_year: int
    to_year: int | None
    # 入団の経路。FA の移籍先かどうかの判定に使う
    acquired_via: AcquisitionRoute | None = None


@dataclass(frozen=True)
class TeamAnalysisFacts:
    """戦力分析の材料一式。参照クエリが SQL で集めた事実で、区分けはアプリケーション層が行う。"""

    roster: list[AnalysisRosterRow]
    fielder_usage: list[FielderUsage]
    pitcher_usage: list[PitcherUsage]
    moves: list[MoveStintRow]
    related_stints: list[RelatedStint]
    # 入退団の対象の選手の FA 宣言（退団の表で「FA で移籍」を導く）
    declarations: list[DeclarationFact] = field(default_factory=list)
    # リーグの支配下の上限。None は無制限（在籍が1人もいないときは読まないので None）
    registered_limit: int | None = None


@dataclass(frozen=True)
class AnalysisTeamOption:
    """球団の切り替えの選択肢。"""

    id: int
    name: str
    league_name: str


@dataclass(frozen=True)
class AnalysisTab:
    """戦力分析のタブ。"""

    key: str
    label: str


@dataclass(frozen=True)
class DepthPlayer:
    """デプス表に並べる選手1人。

    投手は登板数と先発数、野手は主な守備位置での出場数と先発数。
    守備出場なしの野手は位置が空で、代打・代走を含む全体の出場数を持つ。
    """

    player_id: int
    name: str
    number: str
    age: int | None
    is_foreign_player: bool
    games: int
    starts: int
    position_label: str = ""
    tone: ColorCategory = NEUTRAL_CATEGORY
    # その年に育成の選手か
    is_developmental: bool = False


@dataclass(frozen=True)
class DepthCell:
    """デプス表の1マス（区分×左右）。"""

    hand_label: str
    players: list[DepthPlayer]

    @property
    def count(self) -> int:
        return len(self.players)

    @property
    def developmental_count(self) -> int:
        return sum(1 for player in self.players if player.is_developmental)

    @property
    def registered_count(self) -> int:
        return self.count - self.developmental_count


@dataclass(frozen=True)
class DepthRow:
    """デプス表の1行（先発・捕手など）。cells は表の左右の列と同じ並び。"""

    label: str
    cells: list[DepthCell]

    @property
    def count(self) -> int:
        return sum(cell.count for cell in self.cells)

    @property
    def registered_count(self) -> int:
        return sum(cell.registered_count for cell in self.cells)

    @property
    def developmental_count(self) -> int:
        return sum(cell.developmental_count for cell in self.cells)


@dataclass(frozen=True)
class DepthTable:
    """投手側または野手側のデプス表。"""

    columns: list[str]
    rows: list[DepthRow]

    @property
    def count(self) -> int:
        return sum(row.count for row in self.rows)

    @property
    def registered_count(self) -> int:
        return sum(row.registered_count for row in self.rows)

    @property
    def developmental_count(self) -> int:
        return sum(row.developmental_count for row in self.rows)


@dataclass(frozen=True)
class UsagePlayer:
    """起用マップの箱に並べる選手1人。その守備位置での先発数と出場数（投手は先発登板数と登板数）。"""

    player_id: int
    name: str
    number: str
    starts: int
    games: int
    tone: ColorCategory = NEUTRAL_CATEGORY


@dataclass(frozen=True)
class ColorLegendItem:
    """色分けの凡例1項目。区分と、いま画面に出ている選手の人数。"""

    category: ColorCategory
    count: int


@dataclass(frozen=True)
class TeamStatsTab:
    """戦力分析の成績一覧タブの表。行ごとに色分けの区分を付けてあり、凡例は表に出ている行で数えた値。"""

    rows: Sequence[BatterRow | PitcherRow]
    legend: list[ColorLegendItem]


@dataclass(frozen=True)
class PlayerTone:
    """選手と、いまの色分けの軸での区分。成績一覧のように別の経路で作る表の選手名に、同じ色を付けるのに使う。"""

    player_id: int
    tone: ColorCategory


@dataclass(frozen=True)
class ColorOption:
    """色分けの軸の選択肢。"""

    key: str
    label: str


@dataclass(frozen=True)
class UsageBox:
    """起用マップの守備位置1つ分の箱。

    area はダイヤモンド上の置き場所のキー（CSS のクラス名の一部）。
    players は出す選手だけで、省いた人数は hidden_count。
    """

    label: str
    area: str
    players: list[UsagePlayer]
    hidden_count: int = 0


@dataclass(frozen=True)
class AgeBandRow:
    """年齢構成の1行。"""

    band: str
    pitchers: int
    fielders: int
    total: int


@dataclass(frozen=True)
class MoveRow:
    """入退団の表の1行。kind_label は区分、other_team_name は移籍のときの前所属（加入）か移籍先（退団）。"""

    player_id: int
    name: str
    number: str
    position_label: str
    kind_label: str
    other_team_name: str = ""
    tone: ColorCategory = NEUTRAL_CATEGORY
    is_developmental: bool = False
    # 加入の表の入団の経路。不明は空文字
    acquired_via_label: str = ""
    # 退団の表で、その年に FA を宣言して別球団へ移った選手の印（「国内FA」「海外FA」）。それ以外は空文字
    fa_label: str = ""


@dataclass(frozen=True)
class FaRow:
    """FA 取得タブの1行。表示年の在籍選手1人。"""

    player_id: int
    name: str
    number: str
    education_label: str
    # ドラフトの表記（`DraftPick.label`）。ドラフトを経ていない選手は空
    draft_label: str
    # 数えたシーズン数と持ち越しの日数。プロ入りが分からないときは None
    seasons: int | None
    remainder_days: int
    includes_estimate: bool
    domestic_label: str
    overseas_label: str
    is_domestic_acquired: bool = False
    is_overseas_acquired: bool = False
    tone: ColorCategory = NEUTRAL_CATEGORY
    is_developmental: bool = False
    # 外国人選手が FA 資格の取得（または FA 宣言）で外国人枠の対象外になる年（協約 第82条 (4)）。外国人でない・
    # 対象外にならない選手は None
    foreign_quota_exempt_from: int | None = None


@dataclass(frozen=True)
class TeamAnalysis:
    """戦力分析ページの中身。"""

    team_id: int
    team_name: str
    year: int
    years: list[int]
    tab: str
    tabs: list[AnalysisTab]
    teams: list[AnalysisTeamOption]
    pitchers: DepthTable
    fielders: DepthTable
    age_rows: list[AgeBandRow]
    average_age_pitchers: float | None
    average_age_fielders: float | None
    average_age_all: float | None
    usage_boxes: list[UsageBox]
    color: str
    color_options: list[ColorOption]
    legend: list[ColorLegendItem]
    joiners: list[MoveRow]
    leavers: list[MoveRow]
    # リーグの支配下の上限（None は無制限）。チーム全体の支配下・育成の人数は下の property
    registered_limit: int | None = None
    # その年の在籍選手（デプス表に載る全員）の区分。成績一覧のタブが選手名に色を付けるのに使う
    roster_tones: list[PlayerTone] = field(default_factory=list)
    # FA 取得タブの行（タブが FA のときだけ作る）。records_from_year は試合の記録がある最初の年
    fa_rows: list[FaRow] = field(default_factory=list)
    records_from_year: int | None = None
    # 1シーズンと数える登録日数（ドメインの出典 SERVICE_DAYS_PER_SEASON）。説明文に出す
    service_days_per_season: int = SERVICE_DAYS_PER_SEASON

    @property
    def registered_count(self) -> int:
        return self.pitchers.registered_count + self.fielders.registered_count

    @property
    def developmental_count(self) -> int:
        return self.pitchers.developmental_count + self.fielders.developmental_count


# --- 編成画面の選手の詳細（#102） ---


@dataclass(frozen=True)
class ClubBattingStat:
    """編成画面に出す、野手の今季の成績。"""

    plate_appearances: int
    batting_average: float
    home_runs: int
    runs_batted_in: int
    ops: float


@dataclass(frozen=True)
class ClubPitchingStat:
    """編成画面に出す、投手の今季の成績。"""

    innings_pitched: str
    earned_run_average: float
    wins: int
    losses: int
    saves: int


@dataclass(frozen=True)
class ClubPlayerDetail[Row: (ClubPlayerRow, ReleasePlayerRow)]:
    """編成画面の選手1人の、選ぶ材料（年齢・能力の要約・今季の成績）。`player` は編成のタブの行か、「戦力外」タブの行。

    `overall` と `cells` は能力が無い選手では None / 空（画面では「—」）。成績は出場が無ければ None。
    `outlook` は見込みの区分（#308 P3）で、
    「戦力外」タブの受け持つ球団の選手だけ（ほかのタブと能力の無い選手は None）。
    """

    player: Row
    age: int | None
    overall: RatingCell | None
    cells: tuple[RatingCell, ...]
    batting: ClubBattingStat | None
    pitching: ClubPitchingStat | None
    outlook: OutlookCell | None = None
    # その年の年俸（#40 K1a。契約の行が無ければ補った値）。無ければ None（「—」）
    salary: Salary | None = None


# --- 優勝争い（#104） ---


@dataclass(frozen=True)
class OwnRace:
    """自軍の優勝争い。順位と残り試合から導いた値で、保存しない（domain の `pennant_race`）。"""

    # 残りがどう転んでも単独で首位になる（優勝の確定）
    clinched: bool
    # 優勝までのマジック（点灯しているときだけ。確定なら None）
    magic: int | None

    @property
    def label(self) -> str:
        return "優勝確定" if self.clinched else f"マジック{self.magic}"


@dataclass(frozen=True)
class FinaleSeason:
    """終えた世界の、自軍の1シーズンの結果。"""

    year: int
    rank: int
    record: str  # 「80勝60敗3分」
    is_champion: bool
    # その年の日本一（1リーグの世界は CS の優勝）を自軍が取ったか
    won_postseason: bool


@dataclass(frozen=True)
class WorldFinale:
    """最終シーズンまで終えた世界の、自軍の通算。年度ごとの順位と、勝敗・優勝回数の合計。"""

    seasons: list[FinaleSeason]
    wins: int
    losses: int
    ties: int
    titles: int
    # 通算の勝敗（「170勝113敗3分」）。画面で組み立てない
    record: str
    # 日本一の呼び名（「日本一」「CS 優勝」。`postseason.champion_title`）。
    # ポストシーズンの無い世界は空（列を出さない）
    postseason_title: str
    # 日本一の回数
    postseason_titles: int


# --- 歴代の記録・球団史（#105）。順位は導き、締めた年のタイトルと日本一は記録（#248・#242）から読む ---


@dataclass(frozen=True)
class LeagueChampionCell:
    """歴代の「リーグ優勝」の表の1マス（ある年のあるリーグ）。試合の無かったリーグは球団が無い。"""

    league_id: int
    team_id: int | None
    team_name: str
    record: str  # 「80勝60敗3分」。球団が無ければ空
    is_own: bool


@dataclass(frozen=True)
class TitleColumn:
    """タイトルの表の列見出し。部門の並びと名前は `get_league_titles` の部門が出典。"""

    key: str
    label: str
    note: str  # 「規定打席以上」など。率の部門だけ


@dataclass(frozen=True)
class TitleHolderCell:
    """タイトルの表の1マス（ある年のある部門）。同率首位は全員（部門の上位で切った人数まで）。"""

    department_key: str
    holders: list[RankingEntry]


@dataclass(frozen=True)
class PostseasonChampionCell:
    """歴代の「日本一」の1マス（ある年）。締めた年は日本一の記録、締めていない年は試合から導いた値。

    球団が無いのは、その年にポストシーズンが無かった（方式「なし」・対戦が組めない）か、まだ終わっていない
    （`in_progress`。いまの年度だけ）とき。
    """

    team_id: int | None
    team_name: str
    is_own: bool
    in_progress: bool


@dataclass(frozen=True)
class ChampionshipRow:
    """日本一の記録の1行（締めた年の優勝球団）。参照クエリ `ChampionshipQuery` が作る。"""

    year: int
    team_id: int
    team_name: str


@dataclass(frozen=True)
class HomeAttendance:
    """球団 × 年のホーム試合の観客数の合計（#208 E1）。参照クエリ `AttendanceQuery` が作る。

    `games` は観客数のあるホーム試合の数（観客数の無い試合は合計にも試合数にも数えない）。
    """

    team_id: int
    year: int
    games: int
    total: int

    @property
    def average(self) -> int:
        """1試合あたりの観客数（四捨五入）。試合が無ければ 0。"""
        return round(self.total / self.games) if self.games else 0


@dataclass(frozen=True)
class PayrollMember:
    """球団 × 年に在籍した選手ひとりと、その年の年俸の契約（#40 K1a）。参照クエリ `PayrollQuery` が作る。

    契約の行が無い選手（この機能より前の世界）は `salary` が None（補うのは application の `pennant_salary` の1か所）。
    補いの材料として、その年の区分（`ContractStatus.in_year`）・外国人か・ドラフトの年とその年の在籍の開始年も持つ。
    """

    team_id: int
    team_name: str
    year: int
    player_id: int
    name: str
    position: Position
    contract: ContractStatus
    is_foreign: bool
    # ドラフトの年（無ければ None）と、その年の在籍の開始年（プロ入りの年は domain の `salary.entered_year_of`）
    draft_year: int | None
    joined_year: int
    salary: int | None
    # その年の契約が契約更改で保留して妥結したものか（#40 K1c。契約の行が無ければ False）
    holdout: bool = False


@dataclass(frozen=True)
class SalaryHistoryRow:
    """選手ページの「年俸の推移」の1年（#40 K1a）。契約の行が無い前の年は「—」、いまの年度は補った値。"""

    year: int
    team_name: str
    salary: Salary | None
    # 契約の行が無く、補った値（いまの年度だけ）
    supplemented: bool = False
    # その年の年俸が契約更改で保留して妥結したものか（#40 K1c。希望額と提示額は出さない）
    holdout: bool = False

    @property
    def label(self) -> str:
        return "—" if self.salary is None else self.salary.label


@dataclass(frozen=True)
class PayrollSummary:
    """GM ホームの「年俸」のカード（自軍のいまの年度。#40 K1a）。行の無い選手は補った値で数える。

    `previous_total` は前年の年俸の合計（前年に契約の行の無い選手がいれば None）。
    """

    year: int
    total: Money
    player_count: int
    average: int
    top_name: str
    top: Salary
    previous_total: Money | None
    # その年の年俸の総額の上限（#40 K1b。前年の収入 × 割合）と、前年の収入が無く見込みから作った値か
    cap: Money
    cap_estimated: bool
    # 上限までの残り（超えていれば0）と、上限を超えた分（domain の `payroll_overrun`。超えた分は親会社が補填する）
    room: Money
    overrun: Money

    @property
    def cap_rate_label(self) -> str:
        """上限の割合の表記（「32%」。出典は domain の `PAYROLL_CAP_RATE`）。"""
        return f"{PAYROLL_CAP_RATE:.0%}"

    @property
    def average_label(self) -> str:
        return salary_label(round(self.average / MAN) * MAN)

    @property
    def change_label(self) -> str:
        """前年との差（「+1.2億円」「-0.4億円」）。前年が分からなければ空。"""
        if self.previous_total is None:
            return ""
        change = self.total.amount - self.previous_total.amount
        return f"+{money_label(change)}" if change > 0 else money_label(change)


@dataclass(frozen=True)
class RenewalRow:
    """オフの結果の「契約更改」の1人（自軍。締めた年の年俸 → 翌年の年俸。#40 K1a）。"""

    player_id: int
    name: str
    position: Position
    before: Salary
    after: Salary
    # 保留して妥結した更改か（#40 K1c。希望額と提示額は出さない）
    holdout: bool = False

    @property
    def change(self) -> int:
        return self.after.yen - self.before.yen

    @property
    def change_label(self) -> str:
        return salary_change_label(self.before.yen, self.after.yen)

    @property
    def rate_label(self) -> str:
        """増減の割合（「+25%」「-10%」「±0%」）。"""
        rate = round(100 * self.change / self.before.yen)
        return "±0%" if rate == 0 else f"{rate:+d}%"


@dataclass(frozen=True)
class RenewalSummary:
    """締めた年の契約更改のまとめ（自軍の全員と、世界全体の人数と総額の増減。#40 K1a）。"""

    own: tuple[RenewalRow, ...]
    total_count: int
    total_change: int
    # 自軍の翌年の年俸の合計と上限（#40 K1b）。受け持つ球団が無い・翌年の契約の無い選手がいれば None
    next_total: Money | None = None
    next_cap: Money | None = None
    # 世界全体で保留した選手の人数（#40 K1c）
    total_holdouts: int = 0

    @property
    def total_change_label(self) -> str:
        change = self.total_change
        return f"+{money_label(change)}" if change > 0 else money_label(change)


@dataclass(frozen=True)
class WorldHistoryYear:
    """歴代の記録の1年。各リーグの優勝と、選んだリーグのタイトル受賞者。"""

    year: int
    champions: list[LeagueChampionCell]  # `WorldHistory.leagues` と同じ並び
    # その年の日本一。ポストシーズンの無い世界（`WorldHistory.postseason_title` が空）は None
    postseason: PostseasonChampionCell | None
    batting: list[TitleHolderCell]  # `WorldHistory.batting_columns` と同じ並び
    pitching: list[TitleHolderCell]  # `WorldHistory.pitching_columns` と同じ並び


@dataclass(frozen=True)
class WorldHistory:
    """歴代の記録。終わったシーズンだけを古い順に並べる。"""

    leagues: list[LeagueOption]
    selected_league_id: int | None
    selected_league_name: str
    batting_columns: list[TitleColumn]
    pitching_columns: list[TitleColumn]
    years: list[WorldHistoryYear]
    # 日本一の列の見出し（「日本一」「CS 優勝」）。ポストシーズンの無い世界は空（列を出さない）
    postseason_title: str


@dataclass(frozen=True)
class ClubTitle:
    """球団史に載せる、その球団の選手が取ったタイトル。"""

    label: str
    player_id: int
    player_name: str
    team_id: int
    value: str


@dataclass(frozen=True)
class ClubHistorySeason:
    """球団史の1年。最終順位・勝敗・優勝と、その年に球団の選手が取ったタイトル。"""

    year: int
    rank: int
    team_count: int  # リーグの球団数
    wins: int
    losses: int
    ties: int
    winning_percentage: str
    games_behind: str
    is_champion: bool
    titles: list[ClubTitle]
    # その年のポストシーズンの結果（「日本一」「CS ファイナルステージ敗退」「出場なし」「進行中」）。無い年は空
    postseason: str
    won_postseason: bool
    # その年の人気（保存した行。この機能より前の年は None で「—」）と、公式戦のホーム試合の観客動員の合計（#208 E1）
    popularity: int | None = None
    attendance: int | None = None

    @property
    def attendance_text(self) -> str:
        """観客動員の表記（「1,234,567人」）。観客数のあるホーム試合が無ければ空。"""
        return "" if self.attendance is None else attendance_label(self.attendance)


@dataclass(frozen=True)
class ClubHistory:
    """球団史。終わったシーズンだけ。通算の勝敗と優勝回数を添える。"""

    team_id: int
    team_name: str
    league_name: str
    seasons: list[ClubHistorySeason]
    record: str  # 通算の勝敗（「170勝113敗3分」）
    titles: int  # リーグ優勝の回数
    # 日本一の呼び名（「日本一」「CS 優勝」）。ポストシーズンの無い世界は空（列を出さない）
    postseason_title: str
    postseason_titles: int  # 日本一の回数


@dataclass(frozen=True)
class AwardRow:
    """タイトル受賞の1行（部門の1位。同率は1人ずつ）。歴代の記録・球団史・選手ページの材料。

    締めた年は表彰（`PennantAward`）から、終わったが締めていない年は試合から導いた値（`pennant_awards.derive_award_rows`）から作る。
    どちらも同じ形にして、画面は出どころを区別しない。
    """

    year: int
    league_id: int
    title: Title
    player_id: int
    player_name: str
    team_id: int
    team_name: str
    value: str  # 記録の表記（「.345」「42」）

    @property
    def label(self) -> str:
        return self.title.label

    @property
    def sort_key(self) -> tuple[int, int, str]:
        """並び: 年 → 部門（`Title` の定義順）→ 選手名（同率の1位はタイトルの画面と同じ名前順）。"""
        return (self.year, self.title.order, self.player_name)

    def entry(self) -> RankingEntry:
        """タイトルの表の1マスに置く形（順位は1位）。"""
        return RankingEntry(
            rank=1,
            player_id=self.player_id,
            player_name=self.player_name,
            team_id=self.team_id,
            team_name=self.team_name,
            value=self.value,
        )

    def award(self) -> Award:
        """保存する表彰（名前は持たない）。"""
        return Award(
            year=self.year,
            league_id=self.league_id,
            title=self.title,
            player_id=self.player_id,
            team_id=self.team_id,
            value=self.value,
        )


@dataclass(frozen=True)
class WorkspaceContext:
    """URL の key から解決した、1回の要求のワークスペース（`WorkspaceAccessQuery.resolve`）。

    権限の判定は値オブジェクト `WorkspaceAccess` が持つ（包んでよいのは値オブジェクトだけ。集約は包まない）。
    """

    workspace_id: int
    key: str
    name: str
    access: WorkspaceAccess

    @property
    def visibility(self) -> Visibility:
        """公開範囲。出典は `access` の1か所（同じ値を2つの欄に持たない）。"""
        return self.access.visibility


@dataclass(frozen=True)
class WorkspaceRow:
    """`/` の一覧の1行。自分が持ち主・編集者・チーム担当として入っているワークスペース。"""

    key: str
    name: str
    visibility: Visibility
    role: WorkspaceRole


@dataclass(frozen=True)
class OperatorWorkspaceRow:
    """運営向けの概況の、試合の多いワークスペースの1行。"""

    workspace_id: int
    key: str
    name: str
    owner_name: str
    game_count: int


@dataclass(frozen=True)
class OperatorOverview:
    """管理画面のトップに出す、運営向けの全ワークスペースの概況（W2 T2）。

    数字は管理画面の一覧（全ワークスペースの実データ）と同じ行を数える。ペナントの世界の行は数えない。
    「いま何件あるか」と「大きいワークスペースはどれか」に絞る。成績のランキングはサイト側の役割なので置かない。
    """

    workspace_count: int
    public_workspace_count: int
    private_workspace_count: int
    user_count: int
    league_count: int
    team_count: int
    player_count: int
    game_count: int
    # 試合の多い順（同数は古い順）に最大 `OPERATOR_TOP_WORKSPACES` 件
    top_workspaces: list[OperatorWorkspaceRow]


# --- ワークスペースのメンバーと招待（W4 #80）---
#
# 役割は保存せず、持ち主・編集者の行・担当の中間表から導く（重なった行は上の役割だけ。`members_from_rows`）。


@dataclass(frozen=True)
class MemberRow:
    """メンバーの画面の1行。持ち主・編集者・チーム担当（担当チームつき）。"""

    user_id: int
    username: str
    role: WorkspaceRole
    # チーム担当のときだけ持つ（チームの表示順）。持ち主・編集者は空
    team_ids: tuple[int, ...] = ()
    team_names: tuple[str, ...] = ()

    @property
    def is_owner(self) -> bool:
        """持ち主の行（役割の変更と除名を出さない）。"""
        return self.role is WorkspaceRole.OWNER


@dataclass(frozen=True)
class InvitationRow:
    """未使用で期限内の招待の1行（取消の対象）。トークンは持たない（ダイジェストしか保存しないので見せられない）。"""

    invitation_id: int
    role: InvitedRole
    team_names: tuple[str, ...]
    expires_at: datetime
    created_at: datetime


@dataclass(frozen=True)
class IssuedInvitation:
    """発行した直後の招待。**トークンを持つのはこれだけ**（リンクを見せられるのは発行の直後1回だけ）。"""

    invitation_id: int
    token: str
    role: InvitedRole
    expires_at: datetime


@dataclass(frozen=True)
class InvitationPreview:
    """招待のリンクを開いた人に見せる中身（`InvitationPreviewQuery`）。使える招待のときだけ作る。"""

    workspace_key: str
    workspace_name: str
    role: InvitedRole
    team_names: tuple[str, ...]
    expires_at: datetime
    # 開いた人が既にメンバー（持ち主を含む）か。メンバーなら受諾のボタンを出さない。未ログインは False
    is_member: bool


@dataclass(frozen=True)
class WorkspaceWorldRow:
    """削除の確認に出す、ワークスペースに残っているペナントの世界の1つ（先に消してもらう世界）。"""

    world_id: int
    name: str
    # 世界の持ち主の利用者名。持ち主が消えた世界は None
    owner_name: str | None


@dataclass(frozen=True)
class WorkspaceContents:
    """ワークスペースの削除の確認に出す、消えるものの規模（`WorkspaceManagementQuery.contents`）。

    件数は実データの範囲（`WorldScope.real(ws)`）のもの。世界は消せない理由の材料（1つでもあれば消せない）。
    """

    league_count: int
    team_count: int
    player_count: int
    game_count: int
    worlds: tuple[WorkspaceWorldRow, ...]

    @property
    def deletion_blocker(self) -> str | None:
        """消せない理由（消せるなら None。出典は domain の `workspace_deletion_blocker`）。"""
        return workspace_deletion_blocker(len(self.worlds))


# --- 登録（リーグ・チーム・球場。W3 #79）---
#
# 消せない理由は保存せず、参照クエリが数えた件数から domain の規則（`domain/setup.py`）で作る。
# 同じ規則をリポジトリの削除も通すので、一覧で「消せる」と出た行は、その時点では消せる。


@dataclass(frozen=True)
class LeagueSetupRow:
    """登録画面のリーグの1行（一覧と編集フォームの初期値）。"""

    league_id: int
    name: str
    display_order: int
    foreign_rules: ForeignPlayerRules
    # 支配下選手の登録上限。None は無制限
    registered_player_limit: int | None
    team_count: int

    @property
    def deletion_blocker(self) -> str | None:
        """消せない理由（消せるなら None）。"""
        return league_deletion_blocker(self.team_count)


@dataclass(frozen=True)
class TeamSetupRow:
    """登録画面のチームの1行（一覧と編集フォームの初期値）。本拠地は範囲の球場だけを読む（範囲の外なら本拠地なし）。"""

    team_id: int
    name: str
    league_id: int
    league_name: str
    display_order: int
    home_stadium_id: int | None
    home_stadium_name: str | None
    stint_count: int
    captaincy_count: int
    game_count: int
    # 消すと外れる担当者の数（削除の確認に出す）
    manager_count: int

    @property
    def deletion_blocker(self) -> str | None:
        """消せない理由（消せるなら None）。"""
        return team_deletion_blocker(self.stint_count, self.captaincy_count, self.game_count)

    @property
    def league_change_blocker(self) -> str | None:
        """所属リーグを変えられない理由（変えられるなら None）。"""
        return league_change_blocker(self.game_count)


@dataclass(frozen=True)
class StadiumSetupRow:
    """登録画面の球場の1行（一覧と編集フォームの初期値）。"""

    stadium_id: int
    name: str
    profile: StadiumProfile
    # 本拠地にしている実データのチームの数と、ペナントの世界の球団の数（世界は球場を共有する）
    real_home_team_count: int
    world_home_team_count: int

    @property
    def deletion_blocker(self) -> str | None:
        """消せない理由（消せるなら None）。"""
        return stadium_deletion_blocker(self.real_home_team_count, self.world_home_team_count)


# --- 首脳陣（#210 M1） ---


@dataclass(frozen=True)
class StaffTenureRow:
    """首脳陣の就任ひとつ（人の名前・生年月日・傾向を添えた参照の行。`StaffQuery` が作る）。"""

    member_id: int
    name: str
    name_kana: str
    birth_date: date
    style: ManagerStyle
    team_id: int
    team_name: str
    role: StaffRole
    first_year: int
    # いまも就いていれば None
    last_year: int | None
    # 退いた理由（#210 M2）。いまも就いている・M1 で閉じた就任は None
    left_via: StaffDeparture | None = None
    # 元選手から就いた人の選手（架空の人は None）と、その選手が最後に在籍した球団の名前
    player_id: int | None = None
    player_team_name: str = ""
    # 同じ人の、この就任より前の最後の就任の球団の名前（前監督から就いた人。初めての就任は空）
    previous_team_name: str = ""

    def covers(self, year: int) -> bool:
        """その年に就いているか（判定の出典は domain の `StaffTenure.covers`）。"""
        tenure = StaffTenure(self.member_id, self.team_id, self.role, self.first_year, self.last_year)
        return tenure.covers(year)


@dataclass(frozen=True)
class TacticCell:
    """監督の方針の1軸（「継投」「先発を引っ張る」など）。`level` は −2〜+2 で、0 が標準。"""

    title: str
    label: str
    level: int


@dataclass(frozen=True)
class ManagerCard:
    """GM ホームの「監督」カード（その年に自軍を率いる監督）。"""

    year: int
    name: str
    name_kana: str
    age: int
    # 就任何年目（初年が1年目）
    tenure_year: int
    tactics: tuple[TacticCell, ...]


@dataclass(frozen=True)
class ManagerHistoryRow:
    """球団史の1年の監督。監督のいない年（この機能より前の年）は `name` が空。"""

    year: int
    name: str = ""


@dataclass(frozen=True)
class ManagerChangeRow:
    """オフの結果の「監督の交代」の1球団。前任のいない就任（監督のいなかった球団）は前任の欄が空。"""

    team_id: int
    team_name: str
    successor_name: str
    successor_age: int
    # 後任の方針のうち標準でない軸（「よく走る・バントが多め」。すべて標準なら「標準」）
    successor_style: str
    predecessor_name: str = ""
    # 前任の退任時（締めた年）の年齢。前任がいなければ None
    predecessor_age: int | None = None
    # 前任が退いた理由（「退任」「解任」「交代」。#210 M2）。前任がいない・M1 で閉じた就任は空
    reason: str = ""
    # 後任の出どころ（「元選手（元○○）」「前○○監督」「新任」。#210 M2）
    successor_origin: str = ""
