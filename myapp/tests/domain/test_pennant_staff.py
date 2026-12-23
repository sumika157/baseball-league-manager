"""ペナントの首脳陣（#210 M1: 監督）の規則の単体テスト。Django も DB も使わない。

守りたいこと:
- 就任の不変条件（最終年 ≥ 初年・同じ球団の同じ役割は同時に1人・1人1職）
- 年齢は生年月日から、その年の4月1日時点で数える
- 架空の監督は45〜65歳、傾向は0を中心に対称（−2 5%・−1 20%・0 50%・+1 20%・+2 5%）
- 退任の年齢の境（69歳までは確率、70歳は必ず、64歳は退任しない）
- 就任を閉じるときは退いた理由が要る（#210 M2）。方針の傾きは引く重みを1段ずらし、傾き0は架空の監督と同じ引き方
"""

from collections import Counter
from datetime import date
from unittest import TestCase

from myapp.domain.exceptions import InvalidStaffTenure
from myapp.domain.pennant.staff import (
    MANDATORY_RETIREMENT_AGE,
    MAX_MANAGER_AGE,
    MIN_MANAGER_AGE,
    STYLE_WEIGHTS,
    ManagerStyle,
    StaffDeparture,
    StaffMember,
    StaffRole,
    StaffTenure,
    StyleLeans,
    age_in_year,
    draw_manager,
    draw_style,
    ensure_valid_tenures,
    leaned_weights,
    manager_retires,
    plan_opening_managers,
    tactics_of,
)
from myapp.domain.simulation.randomness import make_random, weighted_index
from myapp.domain.simulation.tactics import TacticLevel, Tactics

from .markers import slow

M = StaffRole.MANAGER


def tenure(member_id=1, team_id=10, first=2026, last=None) -> StaffTenure:
    return StaffTenure(member_id=member_id, team_id=team_id, role=M, first_year=first, last_year=last)


def member(member_id=1, birth=date(1970, 6, 1), style=None) -> StaffMember:
    return StaffMember(
        name=f"監督{member_id}", name_kana="カントク", birth_date=birth, style=style or ManagerStyle(), id=member_id
    )


class TenureTest(TestCase):
    def test_last_year_before_first_year_is_rejected(self):
        with self.assertRaises(InvalidStaffTenure):
            tenure(first=2027, last=2026)
        tenure(first=2026, last=2026)  # 1年だけの就任は成り立つ

    def test_covers_and_close(self):
        open_ended = tenure(first=2026)
        self.assertFalse(open_ended.covers(2025))
        self.assertTrue(open_ended.covers(2040))
        self.assertTrue(open_ended.is_current)
        closed = open_ended.close(2028, left_via=StaffDeparture.DISMISSED)
        self.assertEqual(closed.last_year, 2028)
        self.assertTrue(closed.covers(2028))
        self.assertFalse(closed.covers(2029))
        self.assertFalse(closed.is_current)
        with self.assertRaises(InvalidStaffTenure):
            closed.close(2029, left_via=StaffDeparture.RETIRED)


class DepartureTest(TestCase):
    """退いた理由（#210 M2）。閉じるときに必ず付け、いまも就いている就任には付けられない。"""

    def test_closing_keeps_the_reason(self):
        closed = tenure(first=2026).close(2028, left_via=StaffDeparture.REPLACED)
        self.assertIs(closed.left_via, StaffDeparture.REPLACED)
        self.assertEqual([item.label for item in StaffDeparture], ["退任", "解任", "交代"])

    def test_a_current_tenure_cannot_have_a_reason(self):
        with self.assertRaises(InvalidStaffTenure):
            StaffTenure(1, 10, M, 2026, None, StaffDeparture.DISMISSED)

    def test_seasons_through_counts_the_first_year_as_one(self):
        self.assertEqual(tenure(first=2026).seasons_through(2025), 0)
        self.assertEqual(tenure(first=2026).seasons_through(2026), 1)
        self.assertEqual(tenure(first=2026).seasons_through(2028), 3)
        self.assertEqual(tenure(first=2026, last=2027).seasons_through(2030), 2)


class DrawStyleTest(TestCase):
    """方針の傾き（#210 M2）。傾きの側へ重みを1段ずらし、傾き0は架空の監督（M1）と同じ引き方。"""

    def test_no_lean_draws_like_m1(self):
        """傾き0は、M1 の引き方（軸ごとに `STYLE_WEIGHTS` で1回）と乱数の消費まで同じ。"""
        levels = list(STYLE_WEIGHTS)
        for seed in range(30):
            rng = make_random(seed)
            expected = ManagerStyle(*[levels[weighted_index(rng, list(STYLE_WEIGHTS.values()))] for _ in range(4)])
            self.assertEqual(draw_style(make_random(seed)), expected)
            self.assertEqual(draw_style(make_random(seed), StyleLeans()), expected)

    def test_lean_shifts_the_weights_by_one_level(self):
        self.assertEqual(list(leaned_weights(0).values()), [0.05, 0.20, 0.50, 0.20, 0.05])
        self.assertEqual([round(w, 2) for w in leaned_weights(1).values()], [0.0, 0.05, 0.20, 0.50, 0.25])
        self.assertEqual([round(w, 2) for w in leaned_weights(-1).values()], [0.25, 0.50, 0.20, 0.05, 0.0])

    def test_leaned_axes_move_and_others_stay(self):
        leans = StyleLeans(base_stealing=1, bunting=-1)
        stealing = [draw_style(make_random(seed), leans).base_stealing for seed in range(400)]
        bunting = [draw_style(make_random(seed), leans).bunting for seed in range(400)]
        self.assertGreater(sum(stealing) / 400, 0.7)
        self.assertLess(sum(bunting) / 400, -0.7)
        self.assertNotIn(TacticLevel.MUCH_LESS, stealing)
        self.assertNotIn(TacticLevel.MUCH_MORE, bunting)

    def test_a_lean_out_of_range_is_rejected(self):
        with self.assertRaises(ValueError):
            StyleLeans(base_stealing=2)


class EnsureValidTenuresTest(TestCase):
    def test_two_managers_of_the_same_team_in_the_same_year_are_rejected(self):
        with self.assertRaises(InvalidStaffTenure):
            ensure_valid_tenures([tenure(1, 10, 2026, 2028), tenure(2, 10, 2028)])

    def test_back_to_back_managers_are_allowed(self):
        ensure_valid_tenures([tenure(1, 10, 2026, 2027), tenure(2, 10, 2028)])

    def test_one_person_cannot_hold_two_posts_at_once(self):
        with self.assertRaises(InvalidStaffTenure):
            ensure_valid_tenures([tenure(1, 10, 2026), tenure(1, 11, 2030)])
        ensure_valid_tenures([tenure(1, 10, 2026, 2029), tenure(1, 11, 2030)])


class AgeTest(TestCase):
    def test_age_is_counted_on_april_first(self):
        self.assertEqual(age_in_year(date(1970, 4, 1), 2026), 56)
        self.assertEqual(age_in_year(date(1970, 4, 2), 2026), 55)
        self.assertEqual(member(birth=date(1970, 4, 2)).age_in(2027), 56)


class DrawManagerTest(TestCase):
    def test_age_is_within_the_range(self):
        names: set[str] = set()
        ages = {draw_manager(make_random(seed), year=2026, used_names=names).age_in(2026) for seed in range(300)}
        self.assertEqual(min(ages), MIN_MANAGER_AGE)
        self.assertEqual(max(ages), MAX_MANAGER_AGE)

    def test_names_are_not_reused(self):
        names = {"既存の名前"}
        drawn = [draw_manager(make_random(seed), year=2026, used_names=names).name for seed in range(50)]
        self.assertEqual(len(set(drawn)), 50)
        self.assertNotIn("既存の名前", drawn)

    @slow
    def test_styles_are_symmetric_around_standard(self):
        counts: Counter = Counter()
        draws = 4000
        names: set[str] = set()
        for seed in range(draws):
            style = draw_manager(make_random(seed), year=2026, used_names=names).style
            counts.update([style.starter_leash, style.pinch_hitting, style.base_stealing, style.bunting])
        total = draws * 4
        expected = {-2: 0.05, -1: 0.20, 0: 0.50, 1: 0.20, 2: 0.05}
        for level, share in expected.items():
            self.assertAlmostEqual(counts[level] / total, share, delta=0.015)
        self.assertAlmostEqual(counts[-2] / total, counts[2] / total, delta=0.01)
        self.assertAlmostEqual(counts[-1] / total, counts[1] / total, delta=0.015)

    def test_style_becomes_tactics_as_is(self):
        style = ManagerStyle(starter_leash=2, pinch_hitting=-1, base_stealing=0, bunting=1)
        self.assertEqual(tactics_of(style), Tactics(starter_leash=2, pinch_hitting=-1, base_stealing=0, bunting=1))
        self.assertEqual(tactics_of(ManagerStyle()), Tactics.STANDARD)
        self.assertIsInstance(style.starter_leash, TacticLevel)


class RetirementTest(TestCase):
    def test_age_boundaries(self):
        self.assertFalse(manager_retires(64, 0.0))
        self.assertTrue(manager_retires(65, 0.0))
        self.assertFalse(manager_retires(65, 0.999))
        self.assertFalse(manager_retires(69, 0.999))
        self.assertTrue(manager_retires(MANDATORY_RETIREMENT_AGE, 0.999))
        self.assertTrue(manager_retires(75, 0.999))


class PlanOpeningManagersTest(TestCase):
    def test_every_team_gets_a_manager_from_the_opening_year(self):
        appointments = plan_opening_managers({11: 1, 12: 2, 13: 3}, year=2026, world_seed=7, used_names=set())
        self.assertEqual([a.team_id for a in appointments], [11, 12, 13])
        self.assertTrue(all(a.first_year == 2026 and a.role is M for a in appointments))
        self.assertEqual(len({a.member.name for a in appointments}), 3)

    def test_the_same_seed_and_source_teams_give_the_same_managers(self):
        first = plan_opening_managers({11: 1, 12: 2}, year=2026, world_seed=7, used_names=set())
        again = plan_opening_managers({21: 1, 22: 2}, year=2026, world_seed=7, used_names=set())
        self.assertEqual([a.member for a in first], [a.member for a in again])
