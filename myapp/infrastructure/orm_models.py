"""Django ORM のモデル定義（永続化専用）。

ここにあるのは「テーブルの形」だけで、業務ルールは持たせない。
ルールは myapp/domain 側にあり、両者の変換は repositories.py が担う。

チームの勝敗も選手の通算成績も**保持しない**。試合（Game）が唯一の出典で、
必要な値はそこから集計して求める。同じ事実の出典を2つ作らないため。
"""

from django.conf import settings
from django.db import models

from ..domain.entities import (
    LEAGUE_NAME_MAX_LENGTH,
    STADIUM_CITY_MAX_LENGTH,
    STADIUM_NAME_MAX_LENGTH,
    TEAM_NAME_MAX_LENGTH,
)
from ..domain.pennant.development import DevelopmentDecision
from ..domain.pennant.draft_meeting import DraftActionKind
from ..domain.pennant.draft_order import DraftOrderRule
from ..domain.pennant.postseason import PostseasonFormat
from ..domain.pennant.reinforcement import RegistrationKind
from ..domain.pennant.staff import StaffDeparture, StaffRole
from ..domain.pennant.ticket_price import TicketPrice
from ..domain.services.rankings import Title
from ..domain.simulation.ratings import BatterRatings, GrowthType, PitcherRatings
from ..domain.simulation.tactics import TacticAxis, TacticLevel
from ..domain.value_objects import (
    BACK_NAME_MAX_LENGTH,
    DEFAULT_REGISTERED_PLAYER_LIMIT,
    PROFILE_TEXT_MAX_LENGTH,
    AcquisitionRoute,
    AdvanceReason,
    Base,
    ContractStatus,
    DepartureRoute,
    ErrorKind,
    FieldingPosition,
    ForeignBackground,
    ForeignPlayerRules,
    FreeAgencyKind,
    GameStage,
    Handedness,
    PlateAppearanceResult,
    Position,
    StadiumProfile,
)
from ..domain.workspace import KEY_LENGTH as WORKSPACE_KEY_LENGTH
from ..domain.workspace import MAX_NAME_LENGTH as WORKSPACE_NAME_MAX_LENGTH
from ..domain.workspace import TOKEN_DIGEST_LENGTH, InvitedRole, Visibility

# 守備位置の選択肢はドメインの Position を唯一の出典とする。
POSITION_CHOICES = [(position.value, position.value) for position in Position]
# 契約区分（支配下/育成）の選択肢もドメインの ContractStatus が唯一の出典
CONTRACT_STATUS_CHOICES = [(status.value, status.value) for status in ContractStatus]
# 入団の経路・FA 宣言の種別の選択肢もドメインの値オブジェクトが唯一の出典
ACQUISITION_ROUTE_CHOICES = [(route.value, route.value) for route in AcquisitionRoute]
DEPARTURE_ROUTE_CHOICES = [(route.value, route.value) for route in DepartureRoute]
FREE_AGENCY_KIND_CHOICES = [(kind.value, kind.value) for kind in FreeAgencyKind]
# 前所属の区分の選択肢もドメインの ForeignBackground が唯一の出典
FOREIGN_BACKGROUND_CHOICES = [(item.value, item.value) for item in ForeignBackground]
GAME_STAGE_CHOICES = [(stage.value, stage.value) for stage in GameStage]
# ポストシーズンの方式の選択肢もドメインの PostseasonFormat が唯一の出典
POSTSEASON_FORMAT_CHOICES = [(item.value, item.value) for item in PostseasonFormat]
DRAFT_ORDER_RULE_CHOICES = [(item.value, item.value) for item in DraftOrderRule]
# 育成選手のオフの扱い（GM の指名。#170 P2）の選択肢もドメインの DevelopmentDecision が唯一の出典
DEVELOPMENT_DECISION_CHOICES = [(item.value, item.value) for item in DevelopmentDecision]
# 期中の支配下登録の区分（昇格・獲得。#169 F3）の選択肢もドメインの RegistrationKind が唯一の出典
REGISTRATION_KIND_CHOICES = [(item.value, item.value) for item in RegistrationKind]
# チケットの値段の段階（#208 E2）の選択肢もドメインの TicketPrice が唯一の出典
TICKET_PRICE_CHOICES = [(item.value, item.value) for item in TicketPrice]
STAFF_ROLE_CHOICES = [(item.value, item.value) for item in StaffRole]
# 首脳陣が就任から退いた理由（#210 M2）の選択肢もドメインの StaffDeparture が唯一の出典
STAFF_DEPARTURE_CHOICES = [(item.value, item.value) for item in StaffDeparture]
# ドラフト会議の行動の種類の選択肢もドメインの DraftActionKind が唯一の出典
DRAFT_ACTION_KIND_CHOICES = [(item.value, item.value) for item in DraftActionKind]
# 試合で就いた守備位置。登録位置（Position）とは別の概念
FIELDING_POSITION_CHOICES = [(p.value, p.value) for p in FieldingPosition]
# 打席まわりの選択肢も同じくドメインの値オブジェクトが出典。ここに文字列を
# 並べ直すと、種別を増やしたときに片方だけ古いまま静かにずれる。
PLATE_APPEARANCE_RESULT_CHOICES = [(r.value, r.value) for r in PlateAppearanceResult]
ADVANCE_REASON_CHOICES = [(r.value, r.value) for r in AdvanceReason]
ERROR_KIND_CHOICES = [(k.value, k.value) for k in ErrorKind]
# 塁は順序そのものが意味を持つ（大小比較が「進んだか」）ため数値で持つ
BASE_CHOICES = [(base.value, base.label) for base in Base]
# 打球の処理経路（スコアブックの 6-3）は守備位置をこの記号で連ねて1列に持つ
FIELDED_BY_SEPARATOR = "-"
# 公開範囲の選択肢もドメインの Visibility が唯一の出典
VISIBILITY_CHOICES = Visibility.choices()
VISIBILITY_MAX_LENGTH = max(len(member.value) for member in Visibility)
# 招待の役割の選択肢もドメインの InvitedRole が唯一の出典
INVITED_ROLE_CHOICES = InvitedRole.choices()
INVITED_ROLE_MAX_LENGTH = max(len(member.value) for member in InvitedRole)


class Workspace(models.Model):
    """ワークスペース。データ（リーグ・球場・ペナントの世界）の持ち主ごとの区切り。

    リーグ・球場・世界は `workspace` でここに属す（ペナントのリーグは世界経由）。
    ここには持ち主と公開範囲だけを置き、権限の判定はドメイン側が行う。
    """

    key = models.CharField(
        max_length=WORKSPACE_KEY_LENGTH,
        unique=True,
        verbose_name="キー",
        help_text=f"URL に入れる識別子（英小文字と数字の{WORKSPACE_KEY_LENGTH}文字）。",
    )
    name = models.CharField(max_length=WORKSPACE_NAME_MAX_LENGTH, verbose_name="ワークスペース名")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_workspaces",
        verbose_name="持ち主",
        help_text="このワークスペースの全権を持つユーザー。",
    )
    visibility = models.CharField(
        max_length=VISIBILITY_MAX_LENGTH,
        choices=VISIBILITY_CHOICES,
        verbose_name="公開範囲",
        help_text="誰が閲覧できるか。",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="作成日時")

    class Meta:
        verbose_name = "ワークスペース"
        verbose_name_plural = "ワークスペース"
        ordering = ["id"]

    def __str__(self) -> str:
        return self.name


class WorkspaceEditor(models.Model):
    """ワークスペースの編集者（持ち主のほかに、全体を編集できるユーザー）。"""

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="editors", verbose_name="ワークスペース"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="workspace_editings",
        verbose_name="編集者",
    )

    class Meta:
        verbose_name = "ワークスペースの編集者"
        verbose_name_plural = "ワークスペースの編集者"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "user"], name="unique_workspace_editor"),
        ]

    def __str__(self) -> str:
        return f"{self.workspace} / {self.user}"


class PennantWorld(models.Model):
    """ペナントモードの世界（セーブデータ）。ペナント専用で、実データには現れない。

    持つのは作ったときに決まる事実と、オーナーが変えられる設定（ポストシーズンの方式）だけ。
    「今日」や「シーズン中か」・ポストシーズンの勝ち上がりは日程と試合から導く。
    リーグがこの世界に属する（`League.world`）ことで、球団・選手・試合も世界に属する。
    """

    name = models.CharField(max_length=100, verbose_name="世界の名前")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pennant_worlds",
        verbose_name="オーナー",
        help_text="この世界を遊ぶユーザー。ペナントの書き込みはこの人だけに許します。",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.PROTECT,
        related_name="pennant_worlds",
        verbose_name="ワークスペース",
        help_text="この世界が属すワークスペース。",
    )
    seed = models.PositiveBigIntegerField(verbose_name="乱数のシード")
    managed_team = models.ForeignKey(
        "Team",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_in_worlds",
        verbose_name="受け持つ球団",
    )
    start_year = models.IntegerField(verbose_name="開幕年")
    # ポストシーズンの方式（オーナーが変えられる設定。勝ち上がりは保存せず試合から導く）。既定の「なし」は、
    # 方式を足す前に作った世界（AddField で入る）と同じ進み方。新しい世界の既定は作る側が渡す
    postseason_format = models.CharField(
        max_length=30,
        choices=POSTSEASON_FORMAT_CHOICES,
        default=PostseasonFormat.NONE.value,
        verbose_name="ポストシーズンの方式",
        help_text=(
            "シーズン終了の後に行うポストシーズン（CS と日本シリーズ）の形。「なし」ならすぐにシーズンを締められます。"
        ),
    )
    # ドラフト会議の指名順の規則（オーナーが変えられる設定。指名順は保存せず、規則とその年の公式戦の順位から導く）。
    # 既定は NPB 方式（規則を足す前に作った世界も AddField で NPB 方式になる）
    draft_order_rule = models.CharField(
        max_length=30,
        choices=DRAFT_ORDER_RULE_CHOICES,
        default=DraftOrderRule.NPB.value,
        verbose_name="ドラフトの指名順",
        help_text="シーズンを締めるときのドラフト会議で、どの球団から指名するかの規則。",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="作成日時")

    class Meta:
        verbose_name = "ペナントの世界"
        verbose_name_plural = "ペナントの世界"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return self.name


class League(models.Model):
    name = models.CharField(max_length=LEAGUE_NAME_MAX_LENGTH, verbose_name="リーグ名")
    # 空なら実データ。実データとペナントの世界は、このリーグの帰属で分ける
    world = models.ForeignKey(
        PennantWorld,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="leagues",
        verbose_name="世界",
        help_text="空なら実データのリーグです。",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="leagues",
        verbose_name="ワークスペース",
        help_text="実データのリーグが属すワークスペース。ペナントのリーグは空で、世界から決まります。",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="登録日時")
    # 管理画面でドラッグして並べ替えた結果がここに入る
    display_order = models.PositiveIntegerField(default=0, verbose_name="表示順")
    # 外国人選手の1軍登録の枠（野球協約 第82条の2）。既定は ForeignPlayerRules.NPB が出典。
    # ForeignPlayerRules との変換は repositories.foreign_rules_from / foreign_rule_values だけが行う
    foreign_active_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=ForeignPlayerRules.NPB.active,
        verbose_name="外国人選手の1軍登録枠",
        help_text=(
            "1軍（出場選手登録）に置ける外国人選手の上限人数"
            f"（野球協約 第82条の2 は{ForeignPlayerRules.NPB.active}人）。"
            "空欄なら無制限。"
            "保有（育成を含む在籍）の人数は縛りません。実データの試合では、出場した外国人選手に当てて検査します。"
        ),
    )
    foreign_active_pitcher_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=ForeignPlayerRules.NPB.pitchers,
        verbose_name="外国人選手の1軍登録枠（うち投手）",
        help_text=(
            "1軍に置ける外国人選手のうち、登録位置が投手の選手の上限人数"
            f"（協約は{ForeignPlayerRules.NPB.pitchers}人）。空欄なら無制限。"
        ),
    )
    foreign_active_batter_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=ForeignPlayerRules.NPB.batters,
        verbose_name="外国人選手の1軍登録枠（うち野手）",
        help_text=(
            "1軍に置ける外国人選手のうち、登録位置が投手でない選手の上限人数"
            f"（協約は{ForeignPlayerRules.NPB.batters}人）。空欄なら無制限。"
        ),
    )
    registered_player_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=DEFAULT_REGISTERED_PLAYER_LIMIT,
        verbose_name="支配下選手登録枠",
        help_text="登録できる支配下選手の上限人数（育成は数えません）。空欄なら無制限。",
    )

    class Meta:
        verbose_name = "リーグ"
        # 日本語では単複同形。既定のままだと管理画面に 'Leagues' と出る
        verbose_name_plural = "リーグ"
        # 手動の並び順を既定とし、未設定どうしは名前で安定させる
        ordering = ["display_order", "name"]
        constraints = [
            # 実データのリーグ名はワークスペースの中で一意にする。ペナントのリーグは workspace が NULL で
            # 一意制約に引っかからないが、世界の中の一意は下の unique_world_league_name が保つ
            models.UniqueConstraint(
                fields=["workspace", "name"],
                name="unique_workspace_league_name",
                violation_error_message="同じワークスペースに同じ名前のリーグがあります。",
            ),
            models.UniqueConstraint(fields=["world", "name"], name="unique_world_league_name"),
            # 実データのリーグは workspace だけ、ペナントのリーグは world だけを持つ（ちょうど片方）
            models.CheckConstraint(
                condition=(
                    models.Q(workspace__isnull=False, world__isnull=True)
                    | models.Q(workspace__isnull=True, world__isnull=False)
                ),
                name="league_workspace_xor_world",
                violation_error_message="リーグはワークスペースか世界のどちらか一方にだけ属します。",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Stadium(models.Model):
    """球場。所在地はここが持つ（チーム側に地名を二重に持たせない）。"""

    # 選択肢はドメインの StadiumProfile が唯一の出典。ここには並べない
    SURFACE_CHOICES = [(s, s) for s in StadiumProfile.SURFACES]
    ROOF_CHOICES = [(r, r) for r in StadiumProfile.ROOFS]

    name = models.CharField(max_length=STADIUM_NAME_MAX_LENGTH, verbose_name="球場名")
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.PROTECT,
        related_name="stadiums",
        verbose_name="ワークスペース",
        help_text="この球場が属すワークスペース。",
    )
    city = models.CharField(max_length=STADIUM_CITY_MAX_LENGTH, blank=True, verbose_name="所在地")
    capacity = models.PositiveIntegerField(null=True, blank=True, verbose_name="収容人数")
    surface = models.CharField(max_length=10, choices=SURFACE_CHOICES, blank=True, verbose_name="グラウンド")
    roof = models.CharField(
        max_length=10,
        choices=ROOF_CHOICES,
        blank=True,
        verbose_name="屋根",
        help_text="開閉式は、屋根を閉じれば天候に左右されません。",
    )
    opened_year = models.IntegerField(null=True, blank=True, verbose_name="開場年")

    class Meta:
        verbose_name = "球場"
        verbose_name_plural = "球場"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"],
                name="unique_workspace_stadium_name",
                violation_error_message="同じワークスペースに同じ名前の球場があります。",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Team(models.Model):
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="teams", verbose_name="リーグ")
    name = models.CharField(max_length=TEAM_NAME_MAX_LENGTH, verbose_name="チーム名")
    home_stadium = models.ForeignKey(
        Stadium,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="home_teams",
        verbose_name="本拠地球場",
    )
    # リーグ編集画面でドラッグして並べ替えた結果がここに入る
    display_order = models.PositiveIntegerField(default=0, verbose_name="表示順")
    # チーム担当者。ログインすれば誰でも全チームを編集できた状態をやめ、
    # 担当者はこのチームが関わる範囲（ロスター・このチームが絡む試合）だけ
    # 編集できるようにする。ワークスペースの持ち主・編集者は担当者に関わらず全体を編集できる
    # （判定は domain の WorkspaceAccess。管理ユーザー（is_staff）はサイトでは何の権限も持たない。W2 T5）。
    managers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="managed_teams",
        verbose_name="担当者",
        help_text=(
            "このチームの選手・試合を編集できるユーザー。ワークスペースの持ち主・編集者は担当に関わらず全チームを編集できます。"
            "管理画面に入れること（スタッフ権限）は、サイトでの編集の権限に何も足しません。"
        ),
    )

    class Meta:
        verbose_name = "チーム"
        verbose_name_plural = "チーム"
        # 手動の並び順を既定とし、未設定どうしは名前で安定させる
        ordering = ["display_order", "name"]

    def __str__(self) -> str:
        return self.name


class WorkspaceInvitation(models.Model):
    """ワークスペースへの招待（W4。#80）。期限内に1回だけ使え、受諾したら消す。

    トークンそのものは持たず、SHA-256 のダイジェストだけを持つ（リンクは発行の直後に1回だけ見せる）。
    招待できるのは持ち主だけなので、作った人の列は持たない（持ち主と同じ事実の出典が2つになる）。
    """

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="invitations", verbose_name="ワークスペース"
    )
    token_digest = models.CharField(max_length=TOKEN_DIGEST_LENGTH, unique=True, verbose_name="トークンのダイジェスト")
    role = models.CharField(max_length=INVITED_ROLE_MAX_LENGTH, choices=INVITED_ROLE_CHOICES, verbose_name="役割")
    teams = models.ManyToManyField(
        Team,
        blank=True,
        related_name="invitations",
        verbose_name="担当チーム",
        help_text="役割が「担当チームを編集」のときに、受諾した人が担当になるチーム（このワークスペースの実データのチーム）。",
    )
    expires_at = models.DateTimeField(verbose_name="期限")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="作成日時")

    class Meta:
        verbose_name = "ワークスペースへの招待"
        verbose_name_plural = "ワークスペースへの招待"
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.workspace} / {self.get_role_display()}"


class Player(models.Model):
    """選手。所属チームと背番号は在籍（PlayerStint）が持つ。

    移籍すると所属が変わるため、選手そのものにチームを持たせない。
    """

    name = models.CharField(max_length=100, verbose_name="選手名")
    name_kana = models.CharField(max_length=PROFILE_TEXT_MAX_LENGTH, blank=True, verbose_name="よみがな")
    back_name = models.CharField(
        max_length=BACK_NAME_MAX_LENGTH,
        blank=True,
        verbose_name="背ネーム",
        help_text="ユニフォーム背面のアルファベット表記。",
    )
    position = models.CharField(
        max_length=10,
        choices=POSITION_CHOICES,
        default=Position.INFIELDER.value,
        verbose_name="守備位置",
    )
    # --- プロフィール。どれも任意で、分かっているものだけ埋める ---
    HANDEDNESS_CHOICES = [(h.value, h.value) for h in Handedness]

    birth_date = models.DateField(null=True, blank=True, verbose_name="生年月日")
    throws = models.CharField(max_length=2, choices=HANDEDNESS_CHOICES, blank=True, verbose_name="投")
    bats = models.CharField(max_length=2, choices=HANDEDNESS_CHOICES, blank=True, verbose_name="打")
    height_cm = models.PositiveIntegerField(null=True, blank=True, verbose_name="身長(cm)")
    weight_kg = models.PositiveIntegerField(null=True, blank=True, verbose_name="体重(kg)")
    birthplace = models.CharField(max_length=PROFILE_TEXT_MAX_LENGTH, blank=True, verbose_name="出身地")
    # ドラフトの指名（ドメインの `DraftPick`）。年が空ならドラフトを経ていない（外国人選手など）。入団年は持たない
    draft_year = models.IntegerField(
        null=True, blank=True, verbose_name="ドラフト年", help_text="指名された年。入団はふつうその翌年です。"
    )
    draft_round = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name="ドラフト順位",
        help_text="本指名と育成ドラフトで別に数えます。分からなければ空欄。",
    )
    is_development_draft = models.BooleanField(default=False, verbose_name="育成ドラフト")
    # プロ入り前の経歴。通った所だけ埋める
    high_school = models.CharField(max_length=PROFILE_TEXT_MAX_LENGTH, blank=True, verbose_name="出身高校")
    university = models.CharField(max_length=PROFILE_TEXT_MAX_LENGTH, blank=True, verbose_name="出身大学")
    corporate_team = models.CharField(max_length=PROFILE_TEXT_MAX_LENGTH, blank=True, verbose_name="出身社会人チーム")
    nationality = models.CharField(max_length=PROFILE_TEXT_MAX_LENGTH, blank=True, verbose_name="国籍")
    is_foreign_player = models.BooleanField(
        default=False,
        verbose_name="外国人選手",
        help_text=(
            "外国人枠の対象として数える選手かどうか。日本国籍を持たない選手のうち、"
            "野球協約 第82条 (1)〜(3)・(5)（日本の学校・居住・社会人の年数など）に当たらない選手に付けます。"
        ),
    )
    foreign_background = models.CharField(
        max_length=20,
        choices=FOREIGN_BACKGROUND_CHOICES,
        blank=True,
        verbose_name="前所属",
        help_text="海外から入団した選手の、入団前の所属の区分。分からない・当たらなければ空欄。",
    )

    class Meta:
        verbose_name = "選手"
        verbose_name_plural = "選手"
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.position})"


class PlayerStint(models.Model):
    """在籍。ある選手が、あるチームに、いつからいつまで在籍したか。

    背番号も在籍ごとに持つ。移籍で変わるため選手側には持たせない。
    to_year が空なら現在も在籍している。
    """

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="stints", verbose_name="選手")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="stints", verbose_name="チーム")
    number = models.CharField(
        max_length=3, verbose_name="背番号", help_text="0・00・1〜999。「0」と「00」は別の番号です。"
    )
    from_year = models.IntegerField(verbose_name="加入年")
    to_year = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="退団年",
        help_text="空欄なら現在も在籍しています。",
    )
    signed_as = models.CharField(
        max_length=10,
        choices=CONTRACT_STATUS_CHOICES,
        default=ContractStatus.REGISTERED.value,
        verbose_name="加入時の契約区分",
        help_text="支配下または育成。育成の背番号は3桁（100以上）、支配下は00・0〜99です。",
    )
    promoted_year = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="支配下登録年",
        help_text="育成から支配下に上がった年。育成で加入し、まだ上がっていなければ空欄。",
    )
    number_before_promotion = models.CharField(
        max_length=3,
        null=True,
        blank=True,
        verbose_name="昇格前の背番号",
        help_text="育成から支配下に上がる前の背番号（3桁・100以上）。支配下登録年を入れたときは必須です。",
    )
    acquired_via = models.CharField(
        max_length=20,
        choices=ACQUISITION_ROUTE_CHOICES,
        null=True,
        blank=True,
        verbose_name="入団の経路",
        help_text=(
            "この在籍にどう加わったか。空欄は不明です（推測では埋めません）。"
            "育成ドラフトは育成、ドラフトは支配下で加入した在籍だけ選べます。"
            "FA は、加入年の前年の FA 宣言が必要です（オフの FA 移籍は宣言の翌年に加入として記録します）。"
        ),
    )
    left_via = models.CharField(
        max_length=10,
        choices=DEPARTURE_ROUTE_CHOICES,
        null=True,
        blank=True,
        verbose_name="退団の経路",
        help_text="この在籍からどう離れたか（引退・戦力外）。空欄は不明か在籍中です。在籍中の在籍には設定できません。",
    )

    class Meta:
        verbose_name = "在籍"
        verbose_name_plural = "在籍"
        ordering = ["-from_year", "id"]
        constraints = [
            # 同じチームに同じ年から二重に加入することはない
            models.UniqueConstraint(fields=["player", "team", "from_year"], name="unique_player_team_from"),
            # 在籍中の在籍は退団の経路を持てない（集約の `Stint` と同じ不変条件。集約を通らない書き込みの最後の砦）
            models.CheckConstraint(
                condition=models.Q(left_via__isnull=True) | models.Q(to_year__isnull=False),
                name="stint_left_via_only_when_closed",
            ),
        ]

    def __str__(self) -> str:
        end = self.to_year or "現在"
        return f"{self.player.name} / {self.team.name} ({self.from_year}〜{end})"


class PlayerFreeAgentDeclaration(models.Model):
    """FA 宣言。選手がある年に国内か海外かで FA を宣言した記録。

    宣言の結果（残留か移籍か）は持たない。在籍から導けるため、持つと食い違いうる。
    """

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="fa_declarations", verbose_name="選手")
    year = models.IntegerField(
        verbose_name="宣言した年", help_text="宣言した年に、どこかの球団に在籍している必要があります。"
    )
    kind = models.CharField(
        max_length=10,
        choices=FREE_AGENCY_KIND_CHOICES,
        default=FreeAgencyKind.DOMESTIC.value,
        verbose_name="種別",
        help_text="国内 FA か海外 FA か。残留したか移籍したかは在籍から導くので入力しません。",
    )

    class Meta:
        verbose_name = "FA 宣言"
        verbose_name_plural = "FA 宣言"
        ordering = ["-year"]
        constraints = [
            # 同じ年に宣言できるのは1回だけ
            models.UniqueConstraint(fields=["player", "year"], name="unique_fa_declaration_player_year"),
        ]

    def __str__(self) -> str:
        return f"{self.player.name} / {self.year}年 {self.kind}FA"


class Captaincy(models.Model):
    """主将在任。PlayerStint と同じ形の期間テーブルだが、対象は別軸。

    to_year が空なら現在も主将。
    """

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="captaincies", verbose_name="選手")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="captaincies", verbose_name="チーム")
    from_year = models.IntegerField(verbose_name="就任年")
    to_year = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="退任年",
        help_text="空欄なら現在も主将です。",
    )

    class Meta:
        verbose_name = "主将在任"
        verbose_name_plural = "主将在任"
        ordering = ["-from_year"]
        constraints = [
            models.UniqueConstraint(fields=["player", "team", "from_year"], name="unique_captaincy_player_team_from"),
        ]

    def __str__(self) -> str:
        end = self.to_year or "現在"
        return f"{self.player.name} / {self.team.name} 主将 ({self.from_year}〜{end})"


class Game(models.Model):
    """試合。チームの勝敗も選手の成績も、すべてここから集計する。"""

    year = models.IntegerField(verbose_name="シーズン")
    played_on = models.DateField(verbose_name="試合日")
    home_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="home_games", verbose_name="ホーム")
    away_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="away_games", verbose_name="ビジター")
    home_score = models.PositiveIntegerField(default=0, verbose_name="ホーム得点")
    away_score = models.PositiveIntegerField(default=0, verbose_name="ビジター得点")
    # 試合の開始・終了時刻（試合日の現地の時刻）・中断・観客数。打席からは導けない手入力の事実
    # （試合時間は持たない。`GameTimes` が終了 − 開始 − 中断で導く）。集計しないので索引は付けない
    start_time = models.TimeField(null=True, blank=True, verbose_name="開始時刻")
    end_time = models.TimeField(null=True, blank=True, verbose_name="終了時刻")
    ends_next_day = models.BooleanField(default=False, verbose_name="終了が翌日")
    interruption_minutes = models.PositiveIntegerField(
        default=0,
        verbose_name="中断時間（分）",
        help_text="雨天・停電などの中断。試合時間から差し引きます。",
    )
    attendance = models.PositiveIntegerField(null=True, blank=True, verbose_name="観客数")
    # 公式戦かポストシーズンか（`GameStage`）。公式戦の集計はポストシーズンを数えないので、試合を読む
    # 入口（`scoping.games_in` など）が区分を必須の引数で受け取る。実データの試合は常に公式戦
    stage = models.CharField(
        max_length=10,
        choices=GAME_STAGE_CHOICES,
        # 既定値は AddField（既存の試合）と管理画面の試合の登録のため。domain の `Game.stage` は既定値なしの必須
        default=GameStage.REGULAR.value,
        verbose_name="区分",
        help_text="公式戦かポストシーズンか。ポストシーズンの試合は公式戦の成績・順位・タイトルに数えません。",
    )

    class Meta:
        verbose_name = "試合"
        verbose_name_plural = "試合"
        ordering = ["-played_on", "-id"]
        constraints = [
            models.CheckConstraint(
                # check= は Django 5.1 で condition= に改名された（6.0 で削除）
                condition=~models.Q(home_team=models.F("away_team")),
                name="game_teams_differ",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.played_on} {self.home_team.name} {self.home_score}-{self.away_score} {self.away_team.name}"


class GameInningScore(models.Model):
    """イニングスコア。回ごとの得点。

    勝敗・セーブ・ホールドは継投した時点のスコアで決まるため、最終得点だけでは
    導けない。延長もあるので回数は固定しない。
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="inning_scores", verbose_name="試合")
    inning = models.PositiveIntegerField(verbose_name="回")
    is_home = models.BooleanField(
        verbose_name="ホームの攻撃",
        help_text="ビジターが表、ホームが裏に攻めます。",
    )
    runs = models.PositiveIntegerField(default=0, verbose_name="得点")

    class Meta:
        verbose_name = "イニングスコア"
        verbose_name_plural = "イニングスコア"
        ordering = ["inning", "is_home"]
        constraints = [
            models.UniqueConstraint(fields=["game", "inning", "is_home"], name="unique_game_inning_half"),
        ]

    def __str__(self) -> str:
        half = "裏" if self.is_home else "表"
        return f"{self.inning}回{half} {self.runs}点"


class GameBattingLine(models.Model):
    """1試合ぶんの打撃成績。"""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="batting_lines", verbose_name="試合")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="game_batting", verbose_name="選手")
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        related_name="game_batting_lines",
        verbose_name="チーム",
        help_text="試合のホームかビジター。守備位置を選手に引くのに使います。",
    )
    entered_sequence = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name="出場した打席",
        help_text="試合に入った最初の打席の通し番号。スタメンは空欄（試合開始から）。途中出場で空欄なら不明です。",
    )
    # 打線での位置づけ。並びはこの3つで決まる（打順 → 交代の順）
    batting_order = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="打順",
        help_text="1〜9。空欄なら並びは末尾になります。",
    )
    slot_sequence = models.IntegerField(
        default=0,
        verbose_name="交代の順",
        help_text="0 がスタメン。1以上は同じ打順への途中出場です。",
    )
    fielding_position = models.CharField(
        max_length=2,
        choices=FIELDING_POSITION_CHOICES,
        blank=True,
        verbose_name="守備位置",
        help_text="この試合で就いた守備。代打は「打」、代走は「走」。",
    )
    at_bats = models.IntegerField(default=0, verbose_name="打数")
    singles = models.IntegerField(default=0, verbose_name="単打")
    doubles = models.IntegerField(default=0, verbose_name="二塁打")
    triples = models.IntegerField(default=0, verbose_name="三塁打")
    home_runs = models.IntegerField(default=0, verbose_name="本塁打")
    runs_batted_in = models.IntegerField(default=0, verbose_name="打点")
    walks = models.IntegerField(default=0, verbose_name="四球")
    hit_by_pitch = models.IntegerField(default=0, verbose_name="死球")
    sacrifice_flies = models.IntegerField(default=0, verbose_name="犠飛")
    # ここから下は打席の記録から導く項目。手入力していた頃は数えられなかった
    runs = models.IntegerField(default=0, verbose_name="得点")
    strikeouts = models.IntegerField(default=0, verbose_name="三振")
    sacrifice_bunts = models.IntegerField(default=0, verbose_name="犠打")
    intentional_walks = models.IntegerField(default=0, verbose_name="故意四球")
    stolen_bases = models.IntegerField(default=0, verbose_name="盗塁")
    caught_stealing = models.IntegerField(default=0, verbose_name="盗塁刺")
    double_plays = models.IntegerField(default=0, verbose_name="併殺打")

    class Meta:
        verbose_name = "打撃成績"
        verbose_name_plural = "打撃成績"
        constraints = [
            models.UniqueConstraint(fields=["game", "player"], name="unique_game_batting"),
        ]

    def __str__(self) -> str:
        return f"{self.player.name} の打撃成績"


class GamePitchingLine(models.Model):
    """1試合ぶんの投球成績。"""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="pitching_lines", verbose_name="試合")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="game_pitching", verbose_name="選手")
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        related_name="game_pitching_lines",
        verbose_name="チーム",
        help_text="試合のホームかビジター。年の途中で移籍した投手の成績を球団ごとに分けるのに使います。",
    )
    # 登板順。1 が先発。ボックススコアは投げた順に並べる
    appearance_order = models.IntegerField(default=1, verbose_name="登板順")
    # 何回から投げたか。セーブ・ホールドの条件は登板した時点のスコアで決まる
    entered_inning = models.PositiveIntegerField(default=1, verbose_name="登板した回")
    # 野球表記の投球回（5.2 = 5回と2/3）。解釈は domain の InningsPitched が担う。
    innings_pitched = models.FloatField(default=0.0, verbose_name="投球回")
    wins = models.IntegerField(default=0, verbose_name="勝利")
    losses = models.IntegerField(default=0, verbose_name="敗戦")
    saves = models.IntegerField(default=0, verbose_name="セーブ")
    # 日本プロ野球の公式記録。セーブが記録される状況で登板し、
    # リードを保ったまま次の投手へ引き継いだ救援投手に付く
    holds = models.IntegerField(default=0, verbose_name="ホールド")
    # 失点。自責点だけでは「失策絡みで失点したが自責点ではない」投手を評価できない
    runs_allowed = models.IntegerField(default=0, verbose_name="失点")
    earned_runs = models.IntegerField(default=0, verbose_name="自責点")
    strikeouts = models.IntegerField(default=0, verbose_name="奪三振")
    hits_allowed = models.IntegerField(default=0, verbose_name="被安打")
    walks_allowed = models.IntegerField(default=0, verbose_name="与四球")
    # FIP は本塁打・四死球・三振だけで投手を評価するため、この2つが要る
    home_runs_allowed = models.IntegerField(default=0, verbose_name="被本塁打")
    hit_by_pitch_allowed = models.IntegerField(default=0, verbose_name="与死球")

    class Meta:
        verbose_name = "投球成績"
        verbose_name_plural = "投球成績"
        constraints = [
            models.UniqueConstraint(fields=["game", "player"], name="unique_game_pitching"),
        ]

    def __str__(self) -> str:
        return f"{self.player.name} の投球成績"


class GameFieldingLine(models.Model):
    """1試合ぶんの守備成績。**打席から導いた値**で、通算成績の集計のために保存する。

    出典は打席（打球の処理経路と失策の記録）で、打撃・投球の明細と同じく
    集約が保存前に照合する。守備に就いた選手は、守備機会が無くても行がある
    （守備の試合数を数えるため）。
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="fielding_lines", verbose_name="試合")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="game_fielding", verbose_name="選手")
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        related_name="game_fielding_lines",
        verbose_name="チーム",
        help_text="試合のホームかビジター。年の途中で移籍した選手の成績を球団ごとに分けるのに使います。",
    )
    putouts = models.IntegerField(default=0, verbose_name="刺殺")
    assists = models.IntegerField(default=0, verbose_name="補殺")
    errors = models.IntegerField(default=0, verbose_name="失策")
    double_plays_turned = models.IntegerField(default=0, verbose_name="併殺参加")

    class Meta:
        verbose_name = "守備成績"
        verbose_name_plural = "守備成績"
        constraints = [
            models.UniqueConstraint(fields=["game", "player"], name="unique_game_fielding"),
        ]

    def __str__(self) -> str:
        return f"{self.player.name} の守備成績"


class GamePlateAppearance(models.Model):
    """1打席。紙のスコアブックのマス目1つにあたる。

    **数えた結果はここに持たない。** 打数・安打・打点・投球回・失点は、この行と
    進塁（GameRunnerAdvance）から導出する。上の GameBattingLine / GamePitchingLine は
    移行が終わるまで並存する導出値で、去就は実測して決める。
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="plate_appearances", verbose_name="試合")
    sequence = models.PositiveIntegerField(
        verbose_name="打席の順番",
        help_text="試合内の通し番号。1から欠けずに続きます。試合の時系列はこれだけで決まります。",
    )
    inning = models.PositiveIntegerField(verbose_name="回")
    is_bottom = models.BooleanField(
        verbose_name="ホームの攻撃",
        help_text="ビジターが表、ホームが裏に攻めます。",
    )
    batter = models.ForeignKey(Player, on_delete=models.PROTECT, related_name="plate_appearances", verbose_name="打者")
    pitcher = models.ForeignKey(
        Player, on_delete=models.PROTECT, related_name="plate_appearances_pitched", verbose_name="投手"
    )
    batting_order = models.PositiveIntegerField(verbose_name="打順", help_text="1〜9。")
    slot_sequence = models.IntegerField(
        default=0,
        verbose_name="交代の順",
        help_text="0 がスタメン。1以上は同じ打順への途中出場です。",
    )
    result = models.CharField(max_length=10, choices=PLATE_APPEARANCE_RESULT_CHOICES, verbose_name="結果")
    fielded_by = models.CharField(
        max_length=30,
        blank=True,
        verbose_name="打球の処理",
        help_text="守備位置を「-」で連ねます（遊ゴロ併殺なら 遊-二-一）。刺殺・補殺の出典です。",
    )

    class Meta:
        verbose_name = "打席"
        verbose_name_plural = "打席"
        ordering = ["sequence"]
        constraints = [
            models.UniqueConstraint(fields=["game", "sequence"], name="unique_game_plate_appearance"),
        ]

    def __str__(self) -> str:
        half = "裏" if self.is_bottom else "表"
        return f"{self.inning}回{half} {self.batting_order}番 {self.result}"


class GameRunnerAdvance(models.Model):
    """打席の中で走者が動いた記録。打者自身も走者として記録する（進塁前は「打者席」）。

    得点・打点・盗塁・残塁・自責点はすべてここから導く。**理由を持たない進塁は
    作らない** — 失策で還った走者に打点が付いてしまう。
    """

    plate_appearance = models.ForeignKey(
        GamePlateAppearance, on_delete=models.CASCADE, related_name="advances", verbose_name="打席"
    )
    runner = models.ForeignKey(Player, on_delete=models.PROTECT, related_name="runner_advances", verbose_name="走者")
    from_base = models.IntegerField(choices=BASE_CHOICES, verbose_name="進塁前")
    to_base = models.IntegerField(choices=BASE_CHOICES, verbose_name="進塁後")
    reason = models.CharField(max_length=10, choices=ADVANCE_REASON_CHOICES, verbose_name="理由")
    error_index = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="失策の位置",
        help_text="失策に起因する進塁なら、同じ打席の何番目の失策か（0 から数えます）。",
    )

    class Meta:
        verbose_name = "進塁"
        verbose_name_plural = "進塁"
        # 失策の位置と同じく、打席の中での並びを保つ（読み書きで順が変わらないように）
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.runner.name} {self.get_from_base_display()}→{self.get_to_base_display()}（{self.reason}）"


class GameRunnerSubstitution(models.Model):
    """代走。塁上の走者を別の選手に入れ替える。

    交代は進塁ではないため GameRunnerAdvance では表せない。これが無いと塁の状態を
    再生したときに「その塁にいない走者が進んだ」と誤って弾いてしまう。
    """

    plate_appearance = models.ForeignKey(
        GamePlateAppearance, on_delete=models.CASCADE, related_name="substitutions", verbose_name="打席"
    )
    base = models.IntegerField(choices=BASE_CHOICES, verbose_name="塁")
    leaving_runner = models.ForeignKey(
        Player, on_delete=models.PROTECT, related_name="replaced_on_base", verbose_name="退く走者"
    )
    entering_runner = models.ForeignKey(
        Player, on_delete=models.PROTECT, related_name="pinch_running", verbose_name="代走"
    )

    class Meta:
        verbose_name = "代走"
        verbose_name_plural = "代走"
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.get_base_display()} {self.leaving_runner.name}→{self.entering_runner.name}"


class GameFieldingError(models.Model):
    """失策。誰がどこで何をしたか。

    自責点の判定（規則 9.16 の「失策が無かったものと仮定した再構成」）と守備成績の出典。
    捕逸は公式記録では失策として数えないため、ここではなく進塁の理由として記録する。
    """

    plate_appearance = models.ForeignKey(
        GamePlateAppearance, on_delete=models.CASCADE, related_name="errors", verbose_name="打席"
    )
    player = models.ForeignKey(Player, on_delete=models.PROTECT, related_name="fielding_errors", verbose_name="守備者")
    position = models.CharField(max_length=2, choices=FIELDING_POSITION_CHOICES, verbose_name="守備位置")
    kind = models.CharField(max_length=4, choices=ERROR_KIND_CHOICES, verbose_name="失策の種類")

    class Meta:
        verbose_name = "失策"
        verbose_name_plural = "失策"
        # 進塁の error_index がこの並び順を指すため、読み書きで順が変わってはいけない
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.player.name}（{self.position}）の{self.kind}"


def _rating_field(
    label: str,
) -> "models.PositiveSmallIntegerField[float | int | str | None, int | None]":
    # 空を許す列なので、django-stubs 6.1.3 から型引数に None が入る（無引数の注釈では合わない）
    """能力の1項目の列。項目名の表示は domain の `LABELS` が出典。野手と投手で片方は空。"""
    return models.PositiveSmallIntegerField(null=True, blank=True, verbose_name=label)


class PennantPlayerRatings(models.Model):
    """ペナントの世界の、選手 × 年の能力。**入力**で、成績はここから生まれる結果。

    野手は野手の5項目、投手は投手の4項目を持ち、もう片方は空。成長型と伸びしろは両方が持つ。
    項目の列は domain の `BatterRatings` / `PitcherRatings` のフィールドが出典
    （`tests/integration/test_pennant_ratings.py` が突き合わせる）。
    ペナント専用だが、選手経由で世界に属す（選手の在籍をたどると世界が決まる）。
    翌年の能力は新しい行として足すので、年ごとの推移が残る。
    """

    GROWTH_CHOICES = [(growth.value, growth.value) for growth in GrowthType]

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="pennant_ratings", verbose_name="選手")
    year = models.IntegerField(verbose_name="年度")
    growth = models.CharField(max_length=4, choices=GROWTH_CHOICES, verbose_name="成長型")
    # 伸びしろ（隠し値。1〜100、50 が普通）。空は #308 より前に作った行
    # （普通として扱い、次に締めるときに引いて翌年の行に書く）
    potential = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="伸びしろ")
    contact = _rating_field(BatterRatings.LABELS["contact"])
    power = _rating_field(BatterRatings.LABELS["power"])
    eye = _rating_field(BatterRatings.LABELS["eye"])
    speed = _rating_field(BatterRatings.LABELS["speed"])
    fielding = _rating_field(BatterRatings.LABELS["fielding"])
    stuff = _rating_field(PitcherRatings.LABELS["stuff"])
    control = _rating_field(PitcherRatings.LABELS["control"])
    home_run_avoidance = _rating_field(PitcherRatings.LABELS["home_run_avoidance"])
    stamina = _rating_field(PitcherRatings.LABELS["stamina"])

    class Meta:
        verbose_name = "ペナントの能力"
        verbose_name_plural = "ペナントの能力"
        ordering = ["year", "player_id"]
        constraints = [
            models.UniqueConstraint(fields=["player", "year"], name="unique_pennant_ratings_player_year"),
            # 野手の5項目がそろっているか、投手の4項目がそろっているか（混ざった行を作らない）
            models.CheckConstraint(
                condition=(
                    models.Q(
                        contact__isnull=False,
                        power__isnull=False,
                        eye__isnull=False,
                        speed__isnull=False,
                        fielding__isnull=False,
                        stuff__isnull=True,
                        control__isnull=True,
                        home_run_avoidance__isnull=True,
                        stamina__isnull=True,
                    )
                    | models.Q(
                        contact__isnull=True,
                        power__isnull=True,
                        eye__isnull=True,
                        speed__isnull=True,
                        fielding__isnull=True,
                        stuff__isnull=False,
                        control__isnull=False,
                        home_run_avoidance__isnull=False,
                        stamina__isnull=False,
                    )
                ),
                name="pennant_ratings_batter_or_pitcher",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.player.name} の{self.year}年の能力"


class PennantFixture(models.Model):
    """ペナントの世界の、未消化の対戦。消化したら `Game` を作ってこの行を消す。

    **試合のあとまで残さない**（日付と対戦カードの出典が `Game` とここの2つになるため）。
    世界の列は持たない。ホームの球団のリーグで世界が決まる（試合と同じ。世界の出典はリーグの1か所）。
    「今日」やシーズン中かは保存せず、この表と試合から導く。
    """

    date = models.DateField(db_index=True, verbose_name="試合日")
    home_team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="home_fixtures", verbose_name="ホーム")
    visitor_team = models.ForeignKey(
        Team, on_delete=models.CASCADE, related_name="visitor_fixtures", verbose_name="ビジター"
    )

    class Meta:
        verbose_name = "ペナントの日程"
        verbose_name_plural = "ペナントの日程"
        ordering = ["date", "home_team_id"]
        constraints = [
            models.UniqueConstraint(fields=["date", "home_team", "visitor_team"], name="unique_pennant_fixture"),
            models.CheckConstraint(
                condition=~models.Q(home_team=models.F("visitor_team")),
                name="pennant_fixture_teams_differ",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.date} {self.home_team.name} 対 {self.visitor_team.name}"


class PennantClubPlan(models.Model):
    """ペナントの球団の編成の上書き。球団ごとに1つ。自動の区画は行を持たない。

    持つのは**選手の id だけ**（`PennantClubPlanEntry`）。抑えはこの行が持つ。
    世界の列は持たない。球団のリーグで世界が決まる（日程・試合と同じ）。
    すべて自動の球団は行を持たない（持つ意味が無いので、保存のときに消す）。
    """

    team = models.OneToOneField(Team, on_delete=models.CASCADE, related_name="club_plan", verbose_name="球団")
    closer = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="抑え",
        help_text="空なら自動（AI 監督が決める）。",
    )

    class Meta:
        verbose_name = "ペナントの編成"
        verbose_name_plural = "ペナントの編成"
        ordering = ["team_id"]

    def __str__(self) -> str:
        return f"{self.team.name}の編成"


class PennantClubPlanEntry(models.Model):
    """編成の上書きの1行。1軍登録・オーダー・ローテーションの選手を、区画と順で持つ。

    区画の行が1つも無ければ、その区画は自動。オーダーの行だけが守備位置を持つ。
    """

    ACTIVE = "active"
    LINEUP = "lineup"
    ROTATION = "rotation"
    SECTION_CHOICES = [(ACTIVE, "1軍登録"), (LINEUP, "オーダー"), (ROTATION, "ローテーション")]

    plan = models.ForeignKey(PennantClubPlan, on_delete=models.CASCADE, related_name="entries", verbose_name="編成")
    section = models.CharField(max_length=10, choices=SECTION_CHOICES, verbose_name="区画")
    # 区画の中の順（オーダーなら打順、ローテーションなら先発の序列）。1から
    order = models.PositiveSmallIntegerField(verbose_name="順")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+", verbose_name="選手")
    fielding_position = models.CharField(
        max_length=2, choices=FIELDING_POSITION_CHOICES, blank=True, default="", verbose_name="守備位置"
    )

    class Meta:
        verbose_name = "ペナントの編成の行"
        verbose_name_plural = "ペナントの編成の行"
        ordering = ["plan_id", "section", "order"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "section", "player"], name="unique_pennant_plan_entry_player"),
            models.UniqueConstraint(fields=["plan", "section", "order"], name="unique_pennant_plan_entry_order"),
            # 守備位置を持つのはオーダーだけ
            models.CheckConstraint(
                condition=models.Q(section="lineup", fielding_position__gt="")
                | (~models.Q(section="lineup") & models.Q(fielding_position="")),
                name="pennant_plan_entry_position_only_in_lineup",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.plan} {self.get_section_display()} {self.order}"


class PennantReleasePlan(models.Model):
    """ペナントの受け持つ球団の、戦力外の手動の指名。球団ごとに1つ。自動の球団は行を持たない。

    `year` は指名した締める年（その年のオフにだけ使い、締めた時点で消す）。選手は `PennantReleasePlanEntry`。
    行があって選手が0人なら「手動で0人」。戦力外の事実は在籍の退団の経路（`PlayerStint.left_via`）に1つだけ残す。
    世界の列は持たない。球団のリーグで世界が決まる（編成と同じ）。
    """

    team = models.OneToOneField(Team, on_delete=models.CASCADE, related_name="release_plan", verbose_name="球団")
    year = models.PositiveSmallIntegerField(verbose_name="締める年")

    class Meta:
        verbose_name = "ペナントの戦力外の指名"
        verbose_name_plural = "ペナントの戦力外の指名"
        ordering = ["team_id"]

    def __str__(self) -> str:
        return f"{self.team.name}の{self.year}年の戦力外の指名"


class PennantReleasePlanEntry(models.Model):
    """戦力外の指名の1人。"""

    plan = models.ForeignKey(
        PennantReleasePlan, on_delete=models.CASCADE, related_name="entries", verbose_name="戦力外の指名"
    )
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+", verbose_name="選手")

    class Meta:
        verbose_name = "ペナントの戦力外の指名の行"
        verbose_name_plural = "ペナントの戦力外の指名の行"
        ordering = ["plan_id", "player_id"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "player"], name="unique_pennant_release_plan_entry_player"),
        ]

    def __str__(self) -> str:
        return f"{self.plan} {self.player_id}"


class PennantDevelopmentPlan(models.Model):
    """ペナントの受け持つ球団の、育成選手のオフの手動の指名（#170 P2）。球団ごとに1つ。自動の球団は行を持たない。

    `year` は指名した締める年（その年のオフにだけ使い、締めた時点で消す）。選手ごとの扱いは
    `PennantDevelopmentPlanEntry`。
    昇格の事実は在籍の昇格の年（`PlayerStint.promoted_year`）、自由契約は退団の経路に1つだけ残す。
    世界の列は持たない。球団のリーグで世界が決まる（戦力外の指名と同じ）。
    """

    team = models.OneToOneField(Team, on_delete=models.CASCADE, related_name="development_plan", verbose_name="球団")
    year = models.PositiveSmallIntegerField(verbose_name="締める年")

    class Meta:
        verbose_name = "ペナントの育成の指名"
        verbose_name_plural = "ペナントの育成の指名"
        ordering = ["team_id"]

    def __str__(self) -> str:
        return f"{self.team.name}の{self.year}年の育成の指名"


class PennantDevelopmentPlanEntry(models.Model):
    """育成の指名の1人（選手と扱い）。扱いの選択肢は domain の `DevelopmentDecision` が出典。"""

    plan = models.ForeignKey(
        PennantDevelopmentPlan, on_delete=models.CASCADE, related_name="entries", verbose_name="育成の指名"
    )
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+", verbose_name="選手")
    decision = models.CharField(max_length=10, choices=DEVELOPMENT_DECISION_CHOICES, verbose_name="扱い")

    class Meta:
        verbose_name = "ペナントの育成の指名の行"
        verbose_name_plural = "ペナントの育成の指名の行"
        ordering = ["plan_id", "player_id"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "player"], name="unique_pennant_development_plan_entry_player"),
        ]

    def __str__(self) -> str:
        return f"{self.plan} {self.player_id} {self.decision}"


class PennantForeignSigningPlan(models.Model):
    """ペナントの受け持つ球団の、外国人のオフの手動の指名（#169 F2）。球団ごとに1つ。お任せの球団は行を持たない。

    `year` は指名した締める年（その年のオフにだけ使い、締めた時点で消す）。獲得する候補は
    `PennantForeignSigningPlanEntry`（候補は保存せず、世界のシードから導く。行は候補の鍵＝添字だけ）。
    獲得の事実は在籍の入団の経路（新外国人）とプロフィールの前所属に残す。
    世界の列は持たない。球団のリーグで世界が決まる（戦力外の指名と同じ）。
    """

    team = models.OneToOneField(
        Team, on_delete=models.CASCADE, related_name="foreign_signing_plan", verbose_name="球団"
    )
    year = models.PositiveSmallIntegerField(verbose_name="締める年")

    class Meta:
        verbose_name = "ペナントの外国人の指名"
        verbose_name_plural = "ペナントの外国人の指名"
        ordering = ["team_id"]

    def __str__(self) -> str:
        return f"{self.team.name}の{self.year}年の外国人の指名"


class PennantForeignSigningPlanEntry(models.Model):
    """外国人の指名の1人（候補の鍵）。候補は締める年・オフ・球団から導くので、球団の中の添字だけを持つ
    （domain の `foreign_market.offseason_key`）。"""

    plan = models.ForeignKey(
        PennantForeignSigningPlan, on_delete=models.CASCADE, related_name="entries", verbose_name="外国人の指名"
    )
    candidate_index = models.PositiveSmallIntegerField(verbose_name="候補の添字")

    class Meta:
        verbose_name = "ペナントの外国人の指名の行"
        verbose_name_plural = "ペナントの外国人の指名の行"
        ordering = ["plan_id", "candidate_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "candidate_index"], name="unique_pennant_foreign_signing_plan_entry_candidate"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.plan} {self.candidate_index}"


class PennantMidseasonRegistration(models.Model):
    """ペナントの期中の支配下登録（#170 P3a・#169 F3）。球団・選手・登録日（その選手が出られる最初の公式戦の日）・区分
    （育成からの昇格か、外国人の獲得か）。

    在籍は年単位で、オフの昇格・獲得（締めた年 Y に翌年 Y+1 で書く）と Y+1 年の期中の昇格・獲得を在籍からは区別
    できないので、登録日だけを足す。昇格・獲得の事実は在籍（`PlayerStint.promoted_year`・`from_year` と経路）が持ち、
    登録日の年と一致することはリポジトリが書く前に照合する（`reinforcement.ensure_registration_matches_stint`）。
    世界の列は持たない。球団のリーグで世界が決まる（編成と同じ）。
    一意制約は選手と登録日（同じ選手が同じ日に昇格と獲得の両方になることは無い）。
    """

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+", verbose_name="選手")
    registered_on = models.DateField(verbose_name="登録日")
    kind = models.CharField(max_length=4, choices=REGISTRATION_KIND_CHOICES, verbose_name="区分")

    class Meta:
        verbose_name = "ペナントの期中の支配下登録"
        verbose_name_plural = "ペナントの期中の支配下登録"
        ordering = ["registered_on", "player_id"]
        constraints = [
            models.UniqueConstraint(fields=["player", "registered_on"], name="unique_pennant_midseason_registration"),
        ]

    def __str__(self) -> str:
        return f"{self.registered_on} {self.player_id}"


class PennantAward(models.Model):
    """ペナントの表彰。締めたシーズンのタイトル受賞者（部門の1位。同率は1人ずつ1行）。

    CLAUDE.md の「集計を保存しない」の例外（範囲は締めたシーズンのタイトル受賞者だけ。#248）。書くのはシーズンを
    締める処理だけで、そのとき導いた受賞者をそのまま写す（締めたシーズンの試合は書き換えないので、ずれない）。
    世界の列は持たない。リーグで世界が決まる。`team` は受賞した年の所属球団、`value` は受賞時の記録の表記。
    """

    # 部門の選択肢は domain の `Title` が唯一の出典
    TITLE_CHOICES = [(title.value, title.label) for title in Title]

    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name="+", verbose_name="リーグ")
    year = models.PositiveSmallIntegerField(verbose_name="年度")
    title = models.CharField(max_length=32, choices=TITLE_CHOICES, verbose_name="部門")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="pennant_awards", verbose_name="選手")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    value = models.CharField(max_length=16, verbose_name="記録")

    class Meta:
        verbose_name = "ペナントの表彰"
        verbose_name_plural = "ペナントの表彰"
        ordering = ["year", "league_id", "id"]
        constraints = [
            models.UniqueConstraint(fields=["league", "year", "title", "player"], name="unique_pennant_award"),
        ]

    def __str__(self) -> str:
        return f"{self.year}年 {self.get_title_display()} {self.player_id}"


class PennantChampionship(models.Model):
    """ペナントの日本一の記録。締めたシーズンのポストシーズンの優勝球団（1リーグの世界は CS の優勝）。

    CLAUDE.md の「集計を保存しない」の例外（表彰と同じ。範囲は締めたシーズンの優勝球団だけ。#242）。書くのは
    シーズンを締める処理だけで、そのとき導いた優勝球団をそのまま写す。世界の列は持たない。球団のリーグで世界が決まる。
    1世界1年に1つは、リポジトリが書く前に検査する（世界は球団の先にあるので、DB の一意制約では言えない）。
    """

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    year = models.PositiveSmallIntegerField(verbose_name="年度")

    class Meta:
        verbose_name = "ペナントの日本一"
        verbose_name_plural = "ペナントの日本一"
        ordering = ["year", "id"]
        constraints = [
            models.UniqueConstraint(fields=["team", "year"], name="unique_pennant_championship"),
        ]

    def __str__(self) -> str:
        return f"{self.year}年 {self.team_id}"


class PennantClubPopularity(models.Model):
    """ペナントの球団の人気（球団 × 年。1〜100。#208 E1）。

    試合の集計ではなく年ごとの状態（能力の行と同じ型）。書くのは世界の作成（開幕年）とシーズンを締める処理（翌年）だけ。
    値の範囲の出典は domain の `Popularity`。世界の列は持たない（球団のリーグで世界が決まる）。管理画面には出さない。
    """

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    year = models.PositiveSmallIntegerField(verbose_name="年度")
    value = models.PositiveSmallIntegerField(verbose_name="人気")

    class Meta:
        verbose_name = "ペナントの球団の人気"
        verbose_name_plural = "ペナントの球団の人気"
        ordering = ["year", "team_id"]
        constraints = [
            models.UniqueConstraint(fields=["team", "year"], name="unique_pennant_club_popularity"),
        ]

    def __str__(self) -> str:
        return f"{self.year}年 {self.team_id} 人気{self.value}"


class PennantTicketPrice(models.Model):
    """GM が手動にしたチケットの値段（球団 × 年。#208 E2）。行の無い球団 × 年はお任せ（AI と同じ規則で導く）。

    書けるのはその年の開幕前だけで、翌年には引き継がない。段階の選択肢の出典は domain の `TicketPrice`。
    世界の列は持たない（球団のリーグで世界が決まる）。管理画面には出さない。
    """

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    year = models.PositiveSmallIntegerField(verbose_name="年度")
    price = models.CharField(max_length=10, choices=TICKET_PRICE_CHOICES, verbose_name="チケットの値段")

    class Meta:
        verbose_name = "ペナントのチケットの値段"
        verbose_name_plural = "ペナントのチケットの値段"
        ordering = ["year", "team_id"]
        constraints = [
            models.UniqueConstraint(fields=["team", "year"], name="unique_pennant_ticket_price"),
        ]

    def __str__(self) -> str:
        return f"{self.year}年 {self.team_id} {self.price}"


def _tactic_level_check(field: str) -> models.Q:
    return models.Q(**{f"{field}__gte": int(min(TacticLevel)), f"{field}__lte": int(max(TacticLevel))})


class PennantStaffMember(models.Model):
    """ペナントの首脳陣のひとり（#210 M1: 監督）。名前・生年月日と素の傾向（4軸。−2〜+2）。

    世界の列は持たない（就任 `PennantStaffTenure` の球団のリーグで世界が決まる。未雇用の候補は保存しない）。
    年齢は保持しない（生年月日から導く）。傾向の段階の出典は domain の `TacticLevel`。管理画面には出さない。

    世界で引退した選手から就いた人（#210 M2）は `player` を指し、名前・よみ・生年月日は持たない（選手から読む。
    同じ事実の出典を2つ作らない）。架空の人は `player` が空で、名前・よみ・生年月日を持つ（CHECK でどちらか一方）。
    1人の選手から人は1人（一意）。選手は人を消してからでないと消せない（PROTECT。世界の削除は人を先に消す）。
    """

    name = models.CharField(max_length=50, null=True, blank=True, verbose_name="名前")
    name_kana = models.CharField(max_length=100, null=True, blank=True, verbose_name="よみがな")
    birth_date = models.DateField(null=True, blank=True, verbose_name="生年月日")
    player = models.OneToOneField(
        Player,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pennant_staff",
        verbose_name="元の選手",
    )
    starter_leash = models.SmallIntegerField(verbose_name=TacticAxis.STARTER_LEASH.title)
    pinch_hitting = models.SmallIntegerField(verbose_name=TacticAxis.PINCH_HITTING.title)
    base_stealing = models.SmallIntegerField(verbose_name=TacticAxis.BASE_STEALING.title)
    bunting = models.SmallIntegerField(verbose_name=TacticAxis.BUNTING.title)

    class Meta:
        verbose_name = "ペナントの首脳陣"
        verbose_name_plural = "ペナントの首脳陣"
        ordering = ["id"]
        constraints = [
            *(
                models.CheckConstraint(
                    condition=_tactic_level_check(axis.value), name=f"pennant_staff_{axis.value}_range"
                )
                for axis in TacticAxis
            ),
            models.CheckConstraint(
                condition=models.Q(
                    player__isnull=True, name__isnull=False, name_kana__isnull=False, birth_date__isnull=False
                )
                | models.Q(player__isnull=False, name__isnull=True, name_kana__isnull=True, birth_date__isnull=True),
                name="pennant_staff_identity_from_one_source",
            ),
        ]

    def __str__(self) -> str:
        return self.name or f"選手 {self.player_id}"


class PennantStaffTenure(models.Model):
    """首脳陣の就任（人・球団・役割・初年〜最終年。最終年が空なら、いまも就いている。#210 M1）。

    同じ球団の同じ役割が同じ年に2人・1人が同じ年に2職にならないことは、リポジトリが domain の
    `ensure_valid_tenures` で確かめる（期間の重なりは制約で書けないため）。管理画面には出さない。
    """

    member = models.ForeignKey(
        PennantStaffMember, on_delete=models.CASCADE, related_name="tenures", verbose_name="首脳陣"
    )
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    role = models.CharField(max_length=10, choices=STAFF_ROLE_CHOICES, verbose_name="役割")
    first_year = models.PositiveSmallIntegerField(verbose_name="初年")
    last_year = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="最終年")
    # 退いた理由（#210 M2）。閉じた就任にだけ付く。M1 で閉じた就任は空のまま（解任ではない。backfill しない）
    left_via = models.CharField(
        max_length=10, choices=STAFF_DEPARTURE_CHOICES, null=True, blank=True, verbose_name="退いた理由"
    )

    class Meta:
        verbose_name = "ペナントの首脳陣の就任"
        verbose_name_plural = "ペナントの首脳陣の就任"
        ordering = ["team_id", "first_year", "id"]
        constraints = [
            models.UniqueConstraint(fields=["team", "role", "first_year"], name="unique_pennant_staff_tenure"),
            models.CheckConstraint(
                condition=models.Q(last_year__isnull=True) | models.Q(first_year__lte=models.F("last_year")),
                name="pennant_staff_tenure_years_ordered",
            ),
            models.CheckConstraint(
                condition=models.Q(left_via__isnull=True) | models.Q(last_year__isnull=False),
                name="pennant_staff_tenure_reason_when_closed",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.team_id} {self.role} {self.first_year}〜{self.last_year or ''}"


class PennantSalaryContract(models.Model):
    """ペナントの選手の年俸の契約（選手 × 期間。#40 K1a）。決めた事実で、相場・総額・減額の下限は保存せず導く。

    書くのは世界の作成（開幕年）・シーズンを締める処理（翌年と、行の無い選手の締める年の補った値）・期中の外国人の
    獲得（その年）だけ。同じ選手の期間は重ならない（検査はリポジトリ。domain の `contract.ensure_no_overlap`）。
    球団は持たない（在籍から引く）。選手経由で世界に属す。年俸は円（万円刻み）。管理画面には出さない。
    """

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+", verbose_name="選手")
    first_year = models.PositiveSmallIntegerField(verbose_name="最初の年")
    last_year = models.PositiveSmallIntegerField(verbose_name="最後の年")
    salary = models.PositiveBigIntegerField(verbose_name="年俸（円）")
    # 契約更改で保留して妥結した契約か（#40 K1c。希望額と提示額は保存しない）
    holdout = models.BooleanField(default=False, verbose_name="保留")

    class Meta:
        verbose_name = "ペナントの年俸の契約"
        verbose_name_plural = "ペナントの年俸の契約"
        ordering = ["player_id", "first_year"]
        constraints = [
            models.UniqueConstraint(fields=["player", "first_year"], name="unique_pennant_salary_contract"),
            models.CheckConstraint(
                condition=models.Q(first_year__lte=models.F("last_year")),
                name="pennant_salary_contract_period",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.player_id} {self.first_year}〜{self.last_year}年 {self.salary}円"


class PennantDraft(models.Model):
    """ペナントのドラフト会議の記録（世界 × 年。#297 D3）。会議は締める前の入力で、締めた時点で消す。

    `signature` は会議を始めたときの候補の指紋（候補の身元だけ。候補そのものは保存せず、決定的に作り直して照合する）。
    人数の幅は `PennantDraftSlot`、行動は `PennantDraftAction`。巡・次の番・状態は保存せず、行動の並びから導く。
    会議は世界そのものに属す（球団に属さない）ので、世界を直接指す（世界 × 年の一意を DB の制約で言える）。
    """

    world = models.ForeignKey(PennantWorld, on_delete=models.CASCADE, related_name="drafts", verbose_name="世界")
    year = models.PositiveSmallIntegerField(verbose_name="締める年")
    signature = models.CharField(max_length=64, verbose_name="候補の指紋")

    class Meta:
        verbose_name = "ペナントのドラフト会議"
        verbose_name_plural = "ペナントのドラフト会議"
        ordering = ["world_id", "year"]
        constraints = [
            models.UniqueConstraint(fields=["world", "year"], name="unique_pennant_draft_year"),
        ]

    def __str__(self) -> str:
        return f"{self.world_id} {self.year}年のドラフト会議"


class PennantDraftSlot(models.Model):
    """ドラフト会議を始めたときに写した、球団の人数の幅（domain の `DraftSlot`。出典は `meeting_slots`）。

    位置の計画と会議の前の位置ごとの人数は、位置（`Position` の値）の並び・位置 → 人数として JSON で持つ。
    """

    draft = models.ForeignKey(PennantDraft, on_delete=models.CASCADE, related_name="slots", verbose_name="会議")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    minimum = models.PositiveSmallIntegerField(verbose_name="本指名の最少")
    maximum = models.PositiveSmallIntegerField(verbose_name="本指名の最多")
    planned = models.JSONField(default=list, verbose_name="本指名の位置の計画")
    base_counts = models.JSONField(default=dict, verbose_name="会議の前の位置ごとの人数")
    development_planned = models.JSONField(default=list, verbose_name="育成の位置の計画")
    development_max = models.PositiveSmallIntegerField(verbose_name="育成の最多")

    class Meta:
        verbose_name = "ペナントのドラフト会議の人数の幅"
        verbose_name_plural = "ペナントのドラフト会議の人数の幅"
        ordering = ["draft_id", "team_id"]
        constraints = [
            models.UniqueConstraint(fields=["draft", "team"], name="unique_pennant_draft_slot_team"),
        ]

    def __str__(self) -> str:
        return f"{self.draft_id} {self.team_id}"


class PennantDraftAction(models.Model):
    """ドラフト会議の行動ひとつ（入札・指名・選択終了。domain の `DraftAction`）。`seq` は1からの番号。

    区分・巡・入札の回・抽選の当たり外れは持たない（行動の並びから導く。抽選は種で再生できる）。
    `extra_position` は、位置の候補が尽きたときにその場で足した候補の位置（足していなければ空）。
    会議 × 番号の一意制約が、二重送信・別のタブの同時の書き込みの最後の砦。
    """

    draft = models.ForeignKey(PennantDraft, on_delete=models.CASCADE, related_name="actions", verbose_name="会議")
    seq = models.PositiveIntegerField(verbose_name="番号")
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")
    kind = models.CharField(max_length=8, choices=DRAFT_ACTION_KIND_CHOICES, verbose_name="種類")
    prospect_key = models.PositiveIntegerField(null=True, blank=True, verbose_name="候補の番号")
    extra_position = models.CharField(
        max_length=10, choices=POSITION_CHOICES, blank=True, default="", verbose_name="足した候補の位置"
    )

    class Meta:
        verbose_name = "ペナントのドラフト会議の行動"
        verbose_name_plural = "ペナントのドラフト会議の行動"
        ordering = ["draft_id", "seq"]
        constraints = [
            models.UniqueConstraint(fields=["draft", "seq"], name="unique_pennant_draft_action_seq"),
        ]

    def __str__(self) -> str:
        return f"{self.draft_id} {self.seq} {self.kind}"


class PennantDraftLottery(models.Model):
    """締めた年のドラフトの抽選ひとつ（domain の `DraftLotteryRecord`。#298 D4）。書くのはシーズンを締める処理だけ。

    `player` は抽選で当たった球団が指名した選手（1人に抽選は1つ）。年・巡・本指名か育成かは選手の指名
    （`draft_year` など）、当たった球団は選手の最初の在籍の球団で分かるので持たない。入札した球団は
    `PennantDraftLotteryBid`。会議の行動の行は締めると消えるので、締めた後はこの行だけが抽選の出典。
    """

    player = models.OneToOneField(
        Player, on_delete=models.CASCADE, related_name="draft_lottery", verbose_name="指名された選手"
    )
    attempt = models.PositiveSmallIntegerField(verbose_name="入札の回")

    class Meta:
        verbose_name = "ペナントのドラフトの抽選"
        verbose_name_plural = "ペナントのドラフトの抽選"
        ordering = ["player_id"]

    def __str__(self) -> str:
        return f"{self.player_id} {self.attempt}回目"


class PennantDraftLotteryBid(models.Model):
    """ドラフトの抽選に入札した球団ひとつ（当たった球団も含む）。"""

    lottery = models.ForeignKey(
        PennantDraftLottery, on_delete=models.CASCADE, related_name="bids", verbose_name="抽選"
    )
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="+", verbose_name="球団")

    class Meta:
        verbose_name = "ペナントのドラフトの抽選の入札"
        verbose_name_plural = "ペナントのドラフトの抽選の入札"
        ordering = ["lottery_id", "team_id"]
        constraints = [
            models.UniqueConstraint(fields=["lottery", "team"], name="unique_pennant_draft_lottery_bid"),
        ]

    def __str__(self) -> str:
        return f"{self.lottery_id} {self.team_id}"
