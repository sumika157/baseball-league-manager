"""監督の人事（#210 M2）の規則の単体テスト。Django も DB も使わない。

決定（#430。2026-12-23、6問とも推奨）から守りたいこと:
- Aクラス・Bクラスの境（上位 `team_count // 2`）と最下位。1球団のリーグは交代の材料にしない
- 候補の条件の境: 引退した年（前年まで）・翌年の年齢 40〜67歳・外国人・首脳陣になったことのある選手・
  前監督の退いた理由（解任と交代だけ。高齢の退任と M1 の空の理由は候補にしない）
- 方針の傾き（`career_leans`）の両側と、試合の少ない人は傾けない。同じ人は年に依らず同じ方針
- 候補は世界の人を知名度の順に8人まで、足りない分を架空の人。使い切っても尽きない。同じ材料なら同じ候補
- AI の交代は決定的: 在任2年目までは解任しない・Bクラス3年連続・最下位2年連続・Aクラスを挟むと数え直す
- 締めるときの交代: 高齢の退任 → AI の解任 → GM の指名で交代。指名が先に就き、消えた鍵は AI の選び方。決定的
"""

from datetime import date
from unittest import TestCase

from myapp.domain.pennant.finish_class import (
    ClubFinish,
    FinishClass,
    club_finishes,
    finish_class,
    is_last_place,
)
from myapp.domain.pennant.manager_market import (
    CANDIDATE_COUNT,
    CandidateOrigin,
    ManagerCandidateKey,
    RetiredCareer,
    ai_manager_change,
    candidate_birth_window,
    candidate_pool,
    career_leans,
    choose_successor,
    eligible_former_manager,
    eligible_former_player,
    former_player_member,
    history_years_needed,
    plan_manager_changes,
    world_candidates,
)
from myapp.domain.pennant.staff import (
    ManagerStyle,
    StaffAssignment,
    StaffDeparture,
    StaffMember,
    StaffRole,
    StaffTenure,
    StyleLeans,
    age_in_year,
)
from myapp.domain.simulation.randomness import make_random

M = StaffRole.MANAGER
YEAR = 2032


def career(player_id=1, *, birth=date(1980, 6, 1), retired=YEAR - 1, team_id=10, foreign=False, **stats):
    return RetiredCareer(
        player_id=player_id,
        name=f"元選手{player_id}",
        name_kana="モトセンシュ",
        birth_date=birth,
        is_foreign=foreign,
        team_id=team_id,
        retired_year=retired,
        **stats,
    )


def member(member_id, birth=date(1975, 6, 1)) -> StaffMember:
    return StaffMember(
        name=f"監督{member_id}", name_kana="カントク", birth_date=birth, style=ManagerStyle(), id=member_id
    )


def assignment(member_id, team_id, first, last=None, left_via=None, birth=date(1975, 6, 1)) -> StaffAssignment:
    return StaffAssignment(member(member_id, birth), StaffTenure(member_id, team_id, M, first, last, left_via))


def finishes(*years_orders: tuple[int, list[int]]) -> dict[int, dict[int, ClubFinish]]:
    """(年, 1リーグの最終順位) から、年 → 球団 → 順位。"""
    return {year: club_finishes(year, [order]) for year, order in years_orders}


class FinishClassTest(TestCase):
    def test_boundaries(self):
        self.assertEqual([finish_class(rank, 6) for rank in range(1, 7)], [FinishClass.A] * 3 + [FinishClass.B] * 3)
        self.assertEqual([finish_class(rank, 5) for rank in range(1, 6)], [FinishClass.A] * 2 + [FinishClass.B] * 3)
        self.assertEqual([finish_class(rank, 2) for rank in (1, 2)], [FinishClass.A, FinishClass.B])
        self.assertIs(finish_class(1, 1), FinishClass.A)

    def test_last_place(self):
        self.assertTrue(is_last_place(6, 6))
        self.assertFalse(is_last_place(5, 6))
        self.assertTrue(is_last_place(2, 2))
        self.assertFalse(is_last_place(1, 1), "1球団のリーグは最下位にしない")

    def test_club_finishes_from_orders(self):
        found = club_finishes(YEAR, [[3, 1, 2], []])
        self.assertEqual(found[3], ClubFinish(3, YEAR, 1, 3))
        self.assertTrue(found[2].is_last_place)
        self.assertEqual([found[3].finish_class, found[1].finish_class], [FinishClass.A, FinishClass.B])


class EligibilityTest(TestCase):
    def test_retired_year_must_be_before_the_closing_year(self):
        self.assertTrue(eligible_former_player(career(retired=YEAR - 1), year=YEAR, staff_player_ids=()))
        self.assertFalse(eligible_former_player(career(retired=YEAR), year=YEAR, staff_player_ids=()))

    def test_age_boundaries_on_april_first_of_next_year(self):
        def age_ok(birth: date) -> bool:
            return eligible_former_player(career(birth=birth), year=YEAR, staff_player_ids=())

        earliest, latest = candidate_birth_window(YEAR)
        # 40歳ちょうど（翌年の4月1日が誕生日）と39歳
        self.assertEqual(age_in_year(latest, YEAR + 1), 40)
        self.assertTrue(age_ok(latest))
        self.assertFalse(age_ok(date(latest.year, 4, 2)))
        self.assertEqual(age_in_year(date(latest.year, 4, 2), YEAR + 1), 39)
        # 67歳と68歳
        self.assertEqual(age_in_year(earliest, YEAR + 1), 67)
        self.assertTrue(age_ok(earliest))
        self.assertFalse(age_ok(date(earliest.year, 4, 1)))
        self.assertEqual(age_in_year(date(earliest.year, 4, 1), YEAR + 1), 68)
        self.assertFalse(age_ok(None))  # type: ignore[arg-type]

    def test_foreign_players_and_former_staff_are_excluded(self):
        self.assertFalse(eligible_former_player(career(foreign=True), year=YEAR, staff_player_ids=()))
        self.assertFalse(eligible_former_player(career(1), year=YEAR, staff_player_ids=[1]))

    def test_former_managers_by_reason(self):
        for reason, expected in (
            (StaffDeparture.DISMISSED, True),
            (StaffDeparture.REPLACED, True),
            (StaffDeparture.RETIRED, False),
            (None, False),
        ):
            item = assignment(1, 10, YEAR - 3, YEAR - 1, reason)
            self.assertEqual(eligible_former_manager(item.member, [item.tenure], year=YEAR), expected, reason)

    def test_a_serving_or_too_old_former_manager_is_excluded(self):
        dismissed = StaffTenure(1, 10, M, YEAR - 5, YEAR - 3, StaffDeparture.DISMISSED)
        serving = StaffTenure(1, 11, M, YEAR - 2)
        self.assertFalse(eligible_former_manager(member(1), [dismissed, serving], year=YEAR))
        old = member(1, birth=date(YEAR + 1 - 68, 1, 1))
        self.assertFalse(eligible_former_manager(old, [dismissed], year=YEAR))


class CareerLeansTest(TestCase):
    def test_both_sides(self):
        speedy = career(plate_appearances=3000, games_batted=800, stolen_bases=120, sacrifice_bunts=80)
        slugger = career(plate_appearances=3000, games_batted=800, stolen_bases=5, sacrifice_bunts=2)
        self.assertEqual(career_leans(speedy), StyleLeans(base_stealing=1, bunting=1))
        self.assertEqual(career_leans(slugger), StyleLeans(base_stealing=-1, bunting=-1))

    def test_pinch_hitters_lean_only_to_more(self):
        bench = career(plate_appearances=1600, games_batted=700, pinch_hit_games=300, stolen_bases=30)
        self.assertEqual(career_leans(bench).pinch_hitting, 1)
        regular = career(plate_appearances=3000, games_batted=800, pinch_hit_games=0, stolen_bases=40)
        self.assertEqual(career_leans(regular).pinch_hitting, 0)

    def test_starters_and_relievers(self):
        workhorse = career(starts=100, start_outs=100 * 20)
        quick = career(starts=100, start_outs=100 * 14)
        reliever = career(starts=2, relief_appearances=300)
        self.assertEqual(career_leans(workhorse).starter_leash, 1)
        self.assertEqual(career_leans(quick).starter_leash, -1)
        self.assertEqual(career_leans(reliever).starter_leash, -1)

    def test_few_games_do_not_lean(self):
        short = career(plate_appearances=1000, games_batted=300, stolen_bases=100, starts=20, start_outs=20 * 22)
        self.assertEqual(career_leans(short), StyleLeans())

    def test_the_same_player_draws_the_same_style_every_year(self):
        item = career(7, plate_appearances=3000, games_batted=800, stolen_bases=120)
        self.assertEqual(former_player_member(item, world_seed=3), former_player_member(item, world_seed=3))
        drawn = former_player_member(item, world_seed=3)
        self.assertEqual((drawn.player_id, drawn.name), (7, "元選手7"))


class CandidatePoolTest(TestCase):
    def test_the_first_offseason_is_all_fictional(self):
        pool = candidate_pool([], [], year=YEAR, world_seed=1, used_names=set())
        self.assertEqual(len(pool.candidates), CANDIDATE_COUNT)
        self.assertTrue(all(c.key.origin is CandidateOrigin.FICTIONAL for c in pool.candidates))

    def test_world_people_come_first_by_fame_and_fictional_fill_the_rest(self):
        careers = [career(1, hits=500), career(2, hits=2000, titles=2), career(3, retired=YEAR)]
        history = [assignment(9, 11, YEAR - 4, YEAR - 1, StaffDeparture.DISMISSED)]
        pool = candidate_pool(careers, history, year=YEAR, world_seed=1, used_names=set())
        keys = [c.key for c in pool.candidates]
        self.assertEqual(
            keys[:3],
            [
                ManagerCandidateKey(CandidateOrigin.PLAYER, 2),
                ManagerCandidateKey(CandidateOrigin.MANAGER, 9),
                ManagerCandidateKey(CandidateOrigin.PLAYER, 1),
            ],
        )
        self.assertEqual(len(keys), CANDIDATE_COUNT)
        self.assertTrue(all(key.origin is CandidateOrigin.FICTIONAL for key in keys[3:]))

    def test_at_most_eight_world_people(self):
        careers = [career(i, hits=100 * i) for i in range(1, 12)]
        pool = candidate_pool(careers, [], year=YEAR, world_seed=1, used_names=set())
        self.assertEqual([c.key.ref for c in pool.candidates], list(range(11, 3, -1)))

    def test_the_pool_never_runs_out(self):
        pool = candidate_pool([], [], year=YEAR, world_seed=1, used_names=set())
        taken = [pool.take_successor(10 + i, make_random(i)).key for i in range(CANDIDATE_COUNT + 3)]
        self.assertEqual(len(set(taken)), CANDIDATE_COUNT + 3)
        self.assertEqual(len({c.member.name for c in pool.candidates}), CANDIDATE_COUNT)

    def test_the_same_inputs_give_the_same_pool(self):
        careers = [career(1, hits=500)]
        first = candidate_pool(careers, [], year=YEAR, world_seed=4, used_names={"既存"})
        again = candidate_pool(careers, [], year=YEAR, world_seed=4, used_names={"既存"})
        self.assertEqual(first.candidates, again.candidates)

    def test_former_staff_players_are_not_candidates(self):
        on_staff = StaffAssignment(
            StaffMember("元選手1", "モト", date(1980, 6, 1), ManagerStyle(), id=5, player_id=1),
            StaffTenure(5, 10, M, YEAR - 1),
        )
        found = world_candidates([career(1)], [on_staff], year=YEAR, world_seed=1)
        self.assertEqual(found, [])

    def test_world_people_are_preferred_and_hometown_players_weigh_more(self):
        pool = candidate_pool(
            [career(1, team_id=10), career(2, team_id=20)], [], year=YEAR, world_seed=1, used_names=set()
        )
        picks = [choose_successor(pool.available(), 10, make_random(seed)) for seed in range(400)]
        self.assertTrue(all(p is not None and p.key.origin is CandidateOrigin.PLAYER for p in picks))
        hometown = sum(1 for p in picks if p is not None and p.key.ref == 1)
        self.assertAlmostEqual(hometown / 400, 0.75, delta=0.07)


class AiManagerChangeTest(TestCase):
    TEAMS = [1, 2, 3, 4, 5, 6]

    def tenure(self, first: int) -> StaffTenure:
        return StaffTenure(1, 6, M, first)

    def test_no_dismissal_in_the_first_two_seasons(self):
        ranks = finishes((YEAR - 1, self.TEAMS), (YEAR, self.TEAMS))
        self.assertFalse(ai_manager_change(self.tenure(YEAR - 1), ranks, year=YEAR), "在任2年目・最下位2年でも残る")

    def test_three_b_class_seasons(self):
        b_class = [1, 2, 3, 6, 4, 5]  # 球団6は4位
        ranks = finishes((YEAR - 2, b_class), (YEAR - 1, b_class), (YEAR, b_class))
        self.assertTrue(ai_manager_change(self.tenure(YEAR - 2), ranks, year=YEAR))

    def test_an_a_class_season_resets_the_count(self):
        b_class = [1, 2, 3, 6, 4, 5]
        a_class = [6, 1, 2, 3, 4, 5]
        ranks = finishes((YEAR - 3, b_class), (YEAR - 2, a_class), (YEAR - 1, b_class), (YEAR, b_class))
        self.assertFalse(ai_manager_change(self.tenure(YEAR - 3), ranks, year=YEAR))

    def test_two_last_places_from_the_third_season(self):
        a_class = [6, 1, 2, 3, 4, 5]
        ranks = finishes((YEAR - 2, a_class), (YEAR - 1, self.TEAMS), (YEAR, self.TEAMS))
        self.assertTrue(ai_manager_change(self.tenure(YEAR - 2), ranks, year=YEAR))

    def test_seasons_before_the_tenure_do_not_count(self):
        ranks = finishes((YEAR - 2, self.TEAMS), (YEAR - 1, self.TEAMS), (YEAR, self.TEAMS))
        self.assertFalse(ai_manager_change(self.tenure(YEAR - 1), ranks, year=YEAR))

    def test_years_needed(self):
        history = [assignment(1, 6, YEAR - 2), assignment(2, 7, YEAR)]
        self.assertEqual(
            history_years_needed(history, year=YEAR, managed_team_id=None, start_year=YEAR - 5), (YEAR - 2, YEAR - 1)
        )
        self.assertEqual(history_years_needed(history, year=YEAR, managed_team_id=6, start_year=YEAR - 5), ())
        self.assertEqual(
            history_years_needed(history, year=YEAR, managed_team_id=None, start_year=YEAR - 1), (YEAR - 1,)
        )


class PlanManagerChangesTest(TestCase):
    BAD = [1, 2, 3, 4, 5, 6]

    def plan(self, history, team_ids, *, managed=None, chosen=None, ranks=None, careers=()):
        return plan_manager_changes(
            history,
            team_ids,
            year=YEAR,
            world_seed=3,
            managed_team_id=managed,
            finishes=ranks or {},
            careers=careers,
            used_names=set(),
            chosen=chosen,
        )

    def test_an_old_manager_retires_and_a_successor_starts_next_year(self):
        history = [assignment(1, 6, YEAR - 1, birth=date(YEAR + 1 - 70, 1, 1))]
        changes = self.plan(history, [6])
        self.assertEqual(changes.departures, (StaffTenure(1, 6, M, YEAR - 1, YEAR, StaffDeparture.RETIRED),))
        self.assertEqual([(a.team_id, a.first_year) for a in changes.appointments], [(6, YEAR + 1)])

    def test_an_ai_club_dismisses_but_the_managed_club_does_not(self):
        ranks = finishes((YEAR - 2, self.BAD), (YEAR - 1, self.BAD), (YEAR, self.BAD))
        history = [assignment(1, 6, YEAR - 3), assignment(2, 5, YEAR - 3)]
        ranks[YEAR - 2][5] = ranks[YEAR - 1][5] = ranks[YEAR][5] = ClubFinish(5, YEAR, 6, 6)
        changes = self.plan(history, [5, 6], managed=5, ranks=ranks)
        self.assertEqual([(t.team_id, t.left_via) for t in changes.departures], [(6, StaffDeparture.DISMISSED)])
        self.assertEqual(changes.dismissals, 1)

    def test_a_team_without_a_manager_gets_one(self):
        changes = self.plan([], [10, 11])
        self.assertEqual(changes.departures, ())
        self.assertEqual([(a.team_id, a.first_year) for a in changes.appointments], [(10, YEAR + 1), (11, YEAR + 1)])

    def test_the_gm_choice_replaces_and_goes_first(self):
        careers = [career(1, hits=3000), career(2, hits=10)]
        history = [assignment(1, 5, YEAR - 1), assignment(2, 6, YEAR - 1, birth=date(YEAR + 1 - 72, 1, 1))]
        chosen = ManagerCandidateKey(CandidateOrigin.PLAYER, 2)
        changes = self.plan(history, [5, 6], managed=5, chosen=chosen, careers=careers)
        self.assertEqual(
            [(t.team_id, t.left_via) for t in changes.departures],
            [(5, StaffDeparture.REPLACED), (6, StaffDeparture.RETIRED)],
        )
        successors = {a.team_id: a.member for a in changes.appointments}
        self.assertEqual(successors[5].player_id, 2)
        self.assertEqual(successors[6].player_id, 1, "残りの世界の人から AI が選ぶ")

    def test_a_vanished_choice_falls_back_to_the_ai_way(self):
        history = [assignment(1, 5, YEAR - 1)]
        chosen = ManagerCandidateKey(CandidateOrigin.PLAYER, 99)
        changes = self.plan(history, [5], managed=5, chosen=chosen, careers=[career(1)])
        self.assertEqual(changes.departures[0].left_via, StaffDeparture.REPLACED)
        self.assertEqual(changes.appointments[0].member.player_id, 1)

    def test_a_former_manager_is_reappointed_as_the_same_person(self):
        history = [
            assignment(1, 5, YEAR - 6, YEAR - 2, StaffDeparture.DISMISSED),
            assignment(3, 5, YEAR - 1),
            assignment(2, 6, YEAR - 1, birth=date(YEAR + 1 - 75, 1, 1)),
        ]
        changes = self.plan(history, [5, 6], managed=5)
        (appointment,) = changes.appointments
        self.assertEqual((appointment.team_id, appointment.member.id), (6, 1))

    def test_the_result_is_reproducible(self):
        history = [assignment(i, 10 + i, YEAR - 3, birth=date(YEAR + 1 - 70, 1, 1)) for i in range(4)]
        careers = [career(100 + i, hits=100 * i, team_id=10 + i) for i in range(5)]
        first = self.plan(history, [10, 11, 12, 13], careers=careers)
        again = self.plan(history, [10, 11, 12, 13], careers=careers)
        self.assertEqual(first, again)
        self.assertEqual(len(first.appointments), 4)
        self.assertEqual(len({a.member.name for a in first.appointments}), 4)
