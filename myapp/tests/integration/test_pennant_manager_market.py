"""監督の人事（#210 M2a: 候補と AI の交代）の永続化と締める処理。

決定（#430。2026-12-23、6問とも推奨）と計画から:
- 元選手から就いた人は選手を指し、名前・よみ・生年月日を写さない（読むときは選手から）。1人の選手から人は1人
- 退いた監督がほかの球団で再び就くときは、同じ人に就任を足す。他の世界の人・選手は就けられない
- 締める処理: 2年目のオフから、引退した世界の選手が後任の候補になる。AI 球団は在任3年目から成績で解任され、
  理由（解任）が就任に残る。受け持つ球団は成績では代わらない
- オフの結果の「監督の交代」に、退いた理由と後任の出どころが出る
- 世界を消すと、元選手から就いた人も消える（人を選手より先に消す）

世界は2リーグ×3球団（`test_pennant_staff.StaffCase`）。
"""

from __future__ import annotations

from datetime import date

from django.db import IntegrityError, transaction

from myapp.application.pennant_race import LeagueFinishReader
from myapp.domain.exceptions import InvalidStaffTenure
from myapp.domain.pennant.finish_class import club_finishes
from myapp.domain.pennant.manager_market import ai_manager_change
from myapp.domain.pennant.staff import Appointment, ManagerStyle, StaffDeparture, StaffMember, StaffRole, StaffTenure
from myapp.infrastructure import orm_models
from myapp.infrastructure.queries import DjangoGameListQuery
from myapp.presentation.views import (
    build_league_view_service,
    build_pennant_staff_view_service,
    build_pennant_world_service,
)

from ..helpers import real_scope, world_scope, ws_url
from .test_pennant_staff import StaffCase, _newcomer
from .world_case import YEAR

M = StaffRole.MANAGER


class ManagerMarketCase(StaffCase):
    def world_player(self, team_id: int | None = None) -> orm_models.Player:
        stints = orm_models.PlayerStint.objects.filter(team__league__world_id=self.world_id, to_year__isnull=True)
        if team_id is not None:
            stints = stints.filter(team_id=team_id)
        stint = stints.select_related("player").order_by("player_id").first()
        assert stint is not None
        return stint.player

    def retired_player(self, team_id: int) -> orm_models.Player:
        """球団 `team_id` の選手を1人、締める前の年 `YEAR` で引退させて返す（首脳陣にできるのは現役でない選手）。"""
        player = self.world_player(team_id)
        stints = orm_models.PlayerStint.objects.filter(player=player, to_year__isnull=True)
        stints.update(to_year=YEAR, left_via="引退")
        return player

    def former_player(self, player: orm_models.Player) -> StaffMember:
        assert player.birth_date is not None
        return StaffMember(
            name=player.name,
            name_kana=player.name_kana,
            birth_date=player.birth_date,
            style=ManagerStyle(),
            player_id=player.id,
        )

    def retire_now(self, player: orm_models.Player, *, year: int, birth: date) -> None:
        """選手を `year` で引退させ、候補の年齢・日本人にする（締める前の設定）。"""
        orm_models.PlayerStint.objects.filter(player=player, to_year__isnull=True).update(
            to_year=year, left_via="引退"
        )
        orm_models.Player.objects.filter(id=player.id).update(birth_date=birth, is_foreign_player=False)

    def manager_of(self, team_id: int, year: int) -> orm_models.PennantStaffTenure:
        return (
            orm_models.PennantStaffTenure.objects.filter(team_id=team_id, first_year__lte=year)
            .exclude(last_year__lt=year)
            .select_related("member")
            .get()
        )


class RepositoryTest(ManagerMarketCase):
    def test_a_former_player_is_saved_without_copying_his_name(self):
        player = self.retired_player(self.teams[1])
        (current, *_) = [a for a in self.repository().find_serving(YEAR + 1) if a.tenure.team_id == self.teams[1]]
        self.repository().apply(
            departures=[current.tenure.close(YEAR + 1, left_via=StaffDeparture.DISMISSED)],
            appointments=[Appointment(self.former_player(player), self.teams[1], M, YEAR + 2)],
        )
        row = orm_models.PennantStaffMember.objects.get(player=player)
        self.assertEqual((row.name, row.name_kana, row.birth_date), (None, None, None))
        # 選手の名前を変えると、首脳陣の名前も変わる（写していない）
        orm_models.Player.objects.filter(id=player.id).update(name="改名した元選手")
        history = {(a.tenure.team_id, a.tenure.first_year): a for a in self.repository().find_history()}
        successor = history[(self.teams[1], YEAR + 2)]
        self.assertEqual((successor.member.name, successor.member.player_id), ("改名した元選手", player.id))
        self.assertIs(history[(self.teams[1], YEAR)].tenure.left_via, StaffDeparture.DISMISSED)

    def test_a_former_manager_is_reappointed_as_the_same_person(self):
        serving = {a.tenure.team_id: a for a in self.repository().find_serving(YEAR + 1)}
        moved, replaced = serving[self.teams[1]], serving[self.teams[2]]
        members_before = orm_models.PennantStaffMember.objects.count()
        self.repository().apply(
            departures=[
                moved.tenure.close(YEAR + 1, left_via=StaffDeparture.DISMISSED),
                replaced.tenure.close(YEAR + 1, left_via=StaffDeparture.RETIRED),
            ],
            appointments=[
                Appointment(moved.member, self.teams[2], M, YEAR + 2),
                Appointment(_newcomer(), self.teams[1], M, YEAR + 2),
            ],
        )
        self.assertEqual(orm_models.PennantStaffMember.objects.count(), members_before + 1)
        tenures = orm_models.PennantStaffTenure.objects.filter(member_id=moved.member.id).order_by("first_year")
        self.assertEqual(
            list(tenures.values_list("team_id", "first_year", "last_year", "left_via")),
            [(self.teams[1], YEAR, YEAR + 1, "解任"), (self.teams[2], YEAR + 2, None, None)],
        )

    def test_people_and_players_that_cannot_be_appointed_are_rejected_without_writing(self):
        other_world = self.create_world()
        other_member = orm_models.PennantStaffMember.objects.filter(
            tenures__team__league__world_id=other_world
        ).first()
        other_player = orm_models.Player.objects.filter(stints__team__league__world_id=other_world).first()
        serving = {a.tenure.team_id: a for a in self.repository().find_serving(YEAR + 1)}
        closing = serving[self.teams[1]].tenure.close(YEAR + 1, left_via=StaffDeparture.DISMISSED)
        player = self.retired_player(self.teams[2])
        active = self.world_player(self.teams[0])
        outsider = StaffMember(
            name="他所の人", name_kana="ヨソ", birth_date=date(1970, 1, 1), style=ManagerStyle(), id=other_member.id
        )
        before = (list(orm_models.PennantStaffTenure.objects.values()), orm_models.PennantStaffMember.objects.count())
        cases = {
            "他の世界の人": [Appointment(outsider, self.teams[1], M, YEAR + 2)],
            "他の世界の選手": [Appointment(self.former_player(other_player), self.teams[1], M, YEAR + 2)],
            "現役の選手": [Appointment(self.former_player(active), self.teams[1], M, YEAR + 2)],
        }
        for label, appointments in cases.items():
            with self.subTest(label), self.assertRaises(InvalidStaffTenure):
                self.repository().apply(departures=[closing], appointments=appointments)
        with self.assertRaises(InvalidStaffTenure):
            self.repository().apply(
                departures=[serving[self.teams[1]].tenure.close(YEAR + 1, left_via=StaffDeparture.DISMISSED)],
                appointments=[
                    Appointment(self.former_player(player), self.teams[1], M, YEAR + 2),
                    Appointment(self.former_player(player), self.teams[2], M, YEAR + 3),
                ],
            )
        after = (list(orm_models.PennantStaffTenure.objects.values()), orm_models.PennantStaffMember.objects.count())
        self.assertEqual(after, before)

    def test_a_player_already_on_the_staff_cannot_become_a_second_person(self):
        player = self.retired_player(self.teams[1])
        serving = {a.tenure.team_id: a for a in self.repository().find_serving(YEAR + 1)}
        self.repository().apply(
            departures=[serving[self.teams[1]].tenure.close(YEAR + 1, left_via=StaffDeparture.DISMISSED)],
            appointments=[Appointment(self.former_player(player), self.teams[1], M, YEAR + 2)],
        )
        with self.assertRaises(InvalidStaffTenure):
            self.repository().apply(
                departures=[serving[self.teams[2]].tenure.close(YEAR + 1, left_via=StaffDeparture.RETIRED)],
                appointments=[Appointment(self.former_player(player), self.teams[2], M, YEAR + 2)],
            )

    def test_the_identity_comes_from_exactly_one_source(self):
        player = self.world_player()
        with self.assertRaises(IntegrityError), transaction.atomic():
            orm_models.PennantStaffMember.objects.create(
                name="二重", name_kana="ニジュウ", birth_date=date(1970, 1, 1), player=player, **_axes()
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            orm_models.PennantStaffMember.objects.create(**_axes())
        with self.assertRaises(IntegrityError), transaction.atomic():
            tenure = orm_models.PennantStaffTenure.objects.filter(team__league__world_id=self.world_id).first()
            orm_models.PennantStaffTenure.objects.filter(id=tenure.id).update(left_via="解任")

    def test_deleting_the_world_deletes_former_player_staff_first(self):
        player = self.retired_player(self.teams[1])
        serving = {a.tenure.team_id: a for a in self.repository().find_serving(YEAR + 1)}
        self.repository().apply(
            departures=[serving[self.teams[1]].tenure.close(YEAR + 1, left_via=StaffDeparture.DISMISSED)],
            appointments=[Appointment(self.former_player(player), self.teams[1], M, YEAR + 2)],
        )
        build_pennant_world_service(real_scope()).delete_world(self.world_id)
        self.assertFalse(orm_models.PennantStaffMember.objects.filter(player_id=player.id).exists())
        self.assertFalse(orm_models.Player.objects.filter(id=player.id).exists())


def _axes() -> dict[str, int]:
    return dict.fromkeys(("starter_leash", "pinch_hitting", "base_stealing", "bunting"), 0)


class CloseTest(ManagerMarketCase):
    def test_a_retired_player_becomes_a_manager_in_the_second_offseason(self):
        """1年目のオフは候補が全員架空。2年目のオフから、前の年に引退した選手が後任になる。"""
        # 高齢の退任で交代が混ざらないように全員を若くし、球団1の監督だけを高齢にする
        self.members().update(birth_date=date(1980, 1, 1))
        self.finish_regular_season()
        retired = self.world_player(self.teams[2])
        # 2028年4月1日に47歳の日本人として、YEAR で引退させる
        self.retire_now(retired, year=YEAR, birth=date(1980, 6, 1))
        self.make_manager_old(self.teams[1], birth=date(YEAR + 1 - 72, 1, 1))
        self.close()
        first = self.manager_of(self.teams[1], YEAR + 1)
        self.assertIsNone(first.member.player_id, "1年目のオフは引退から1年たった選手がいないので架空の人")

        orm_models.PennantStaffMember.objects.filter(id=first.member_id).update(birth_date=date(YEAR + 2 - 72, 1, 1))
        self.finish_regular_season()
        self.close()
        second = self.manager_of(self.teams[1], YEAR + 2)
        self.assertIsNotNone(second.member.player_id, "2年目のオフは世界の人を優先する")
        self.assertIsNone(second.member.name, "元選手の名前は写さない")

        changes = build_pennant_staff_view_service(world_scope(self.world_id)).manager_changes(YEAR + 1)
        (change,) = [row for row in changes if row.team_id == self.teams[1]]
        self.assertEqual(change.reason, "退任")
        self.assertTrue(change.successor_origin.startswith("元選手（元"), change.successor_origin)
        content = self.client.get(ws_url("pennant_offseason", self.world_id, YEAR + 1)).content.decode()
        self.assertIn(change.successor_origin, content)
        self.assertIn("歳・退任）", content)

    def test_ai_clubs_dismiss_by_the_finishes_and_the_managed_club_does_not(self):
        """3シーズン目のオフに、在任3年目の AI 球団の監督が成績で解任される（決定的）。受け持つ球団は成績で代わらない。

        どの球団が解任されるかは、締めた3年の公式戦の最終順位から domain の規則で導いた値と一致する。
        """
        # 高齢の退任で交代が混ざらないように、全員を若くする
        self.members().update(birth_date=date(1980, 1, 1))
        for _ in range(3):
            self.finish_regular_season()
            self.close()
        closed_year = YEAR + 2
        scope = world_scope(self.world_id)

        reader = LeagueFinishReader(league_view=build_league_view_service(scope), games=DjangoGameListQuery(scope))
        finishes = {
            year: club_finishes(year, [[row.team_id for row in league.standings] for league in reader.finishes(year)])
            for year in (YEAR, YEAR + 1, YEAR + 2)
        }
        history = {a.tenure.team_id: a for a in self.repository().find_history() if a.tenure.first_year == YEAR}
        expected = sorted(
            team_id
            for team_id, item in history.items()
            if team_id != self.teams[0]
            and ai_manager_change(StaffTenure(item.tenure.member_id, team_id, M, YEAR), finishes, year=closed_year)
        )
        dismissed = sorted(
            orm_models.PennantStaffTenure.objects.filter(
                team__league__world_id=self.world_id, last_year=closed_year, left_via="解任"
            ).values_list("team_id", flat=True)
        )
        self.assertEqual(dismissed, expected)
        self.assertTrue(expected, "このシードでは解任が起きる（起きないと検査が空振りする）")
        self.assertNotIn(self.teams[0], dismissed)
        # 解任の後任が就き、オフの結果に理由が出る
        changes = build_pennant_staff_view_service(scope).manager_changes(closed_year)
        self.assertEqual(sorted(row.team_id for row in changes if row.reason == "解任"), expected)
