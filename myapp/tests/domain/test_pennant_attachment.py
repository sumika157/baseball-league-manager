"""ペナントの選手の愛着と契約更改の保留（#40 K1c-1・#395）。Django も DB も使わない。

守りたいこと（#395 の計画と 2026-12-23 のユーザーの決定）:
- 愛着は直近3年の更改（妥結した年俸 ÷ 満額の更改）と、生え抜き・在籍年数・保留から導く。満額どおり・保留なしなら
  生え抜きで長くても「普通」。冷遇すると「低い」、保留すると下がり、3年より前の更改は効かない。更改の無い選手は中立
- 希望額は満額の更改 × 愛着 × 乱数（Q1）で、減額の下限を下回らない。育成は保留しない。同じ世界・年・選手なら同じ値
- 提示が希望に届けば合意、届かなければ保留して提示と希望の中間で妥結する（Q3）。妥結は提示より多く希望以下
- 予算が十分で保留が無ければ、更改は K1b と同じ額（満額の更改）
- 会議を始めるときと締めるときの更改は一致する（同じ `prepare_meeting`）
"""

from __future__ import annotations

import math
import unittest
from dataclasses import replace

from myapp.domain.pennant.attachment import (
    HIGH_FROM,
    HOLDOUT_PENALTY,
    LOW_BELOW,
    MAX_COUNTED_SEASONS,
    Attachment,
    AttachmentGrade,
    RenewalRecord,
    derive_attachment,
)
from myapp.domain.pennant.contract import MAN, Salary
from myapp.domain.pennant.draft_meeting import DraftContext
from myapp.domain.pennant.draft_order import DraftOrderRule, DraftStandings
from myapp.domain.pennant.offseason import plan_offseason, prepare_meeting
from myapp.domain.pennant.salary import (
    ASK_MARGIN,
    ai_renewal_offer,
    asking_salary,
    decide_renewals,
    fair_renewal,
    holdout_noise,
    market_facts,
    market_salary,
    past_renewal,
    salary_floor,
    settle_holdout,
)
from myapp.domain.value_objects import ContractStatus
from myapp.tests.domain.payroll_builders import AMPLE_CAP

from .test_foreign_market import START_YEAR
from .test_payroll_cap_enforcement import paid_club
from .test_pennant_salary import SEED, YEAR, offseason_player

REGISTERED = ContractStatus.REGISTERED
DEVELOPMENTAL = ContractStatus.DEVELOPMENTAL
LOW = Attachment(LOW_BELOW - 0.01)
HIGH = Attachment(HIGH_FROM)


def man(amount: int) -> Salary:
    return Salary(amount * MAN)


def record(year: int, salary: int, fair: int, *, holdout: bool = False) -> RenewalRecord:
    return RenewalRecord(year=year, salary=man(salary), fair=man(fair), holdout=holdout)


def attachment(history: list[RenewalRecord], *, homegrown: bool = False, seasons: int = 0) -> Attachment:
    return derive_attachment(history, homegrown=homegrown, seasons=seasons, year=YEAR)


class AttachmentTest(unittest.TestCase):
    def test_no_renewals_is_neutral(self):
        self.assertEqual(attachment([]), Attachment.NEUTRAL)
        self.assertIs(Attachment.NEUTRAL.grade, AttachmentGrade.NORMAL)

    def test_full_pay_without_holdouts_is_normal_even_for_a_long_serving_homegrown_player(self):
        """満額どおり・保留なしなら、生え抜きで長く在籍しても「普通」（愛着を入れる前の人気が動かない）。"""
        history = [record(YEAR - n, 5_000, 5_000) for n in (1, 2, 3)]
        result = attachment(history, homegrown=True, seasons=MAX_COUNTED_SEASONS + 5)
        self.assertGreater(result, Attachment.NEUTRAL)
        self.assertIs(result.grade, AttachmentGrade.NORMAL)

    def test_underpaying_lowers_the_attachment(self):
        """満額の8割で更改し続けると「低い」。"""
        history = [record(YEAR - n, 4_000, 5_000) for n in (1, 2, 3)]
        self.assertIs(attachment(history).grade, AttachmentGrade.LOW)

    def test_paying_above_the_full_renewal_raises_it(self):
        history = [record(YEAR - n, 6_000, 5_000) for n in (1, 2, 3)]
        self.assertIs(attachment(history).grade, AttachmentGrade.HIGH)

    def test_a_holdout_lowers_it(self):
        fair = [record(YEAR - 1, 5_000, 5_000)]
        held = [record(YEAR - 1, 5_000, 5_000, holdout=True)]
        self.assertAlmostEqual(attachment(fair).score - attachment(held).score, HOLDOUT_PENALTY)

    def test_renewals_older_than_three_years_do_not_count(self):
        old = [record(YEAR - 4, 2_000, 5_000, holdout=True)]
        self.assertEqual(attachment(old), Attachment.NEUTRAL)
        # 締める年そのもの（まだ決まっていない更改）も数えない
        self.assertEqual(attachment([record(YEAR, 2_000, 5_000)]), Attachment.NEUTRAL)

    def test_the_pay_term_is_the_mean_of_the_log_ratios(self):
        history = [record(YEAR - 1, 4_000, 5_000), record(YEAR - 2, 5_000, 5_000)]
        self.assertAlmostEqual(attachment(history).score, math.log(0.8) / 2)

    def test_grade_boundaries(self):
        self.assertIs(Attachment(LOW_BELOW).grade, AttachmentGrade.NORMAL)
        self.assertIs(Attachment(LOW_BELOW - 1e-9).grade, AttachmentGrade.LOW)
        self.assertIs(Attachment(HIGH_FROM).grade, AttachmentGrade.HIGH)
        self.assertIs(Attachment(HIGH_FROM - 1e-9).grade, AttachmentGrade.NORMAL)

    def test_the_factors_by_grade(self):
        self.assertEqual(Attachment.NEUTRAL.ask_factor, 1.0)
        self.assertEqual(Attachment.NEUTRAL.star_factor, 1.0)
        self.assertGreater(LOW.ask_factor, 1.0)
        self.assertLess(HIGH.ask_factor, 1.0)
        self.assertEqual((LOW.star_factor, HIGH.star_factor), (0.5, 1.25))


class AskingSalaryTest(unittest.TestCase):
    def test_developmental_players_do_not_hold_out(self):
        ask = asking_salary(man(300), man(320), contract=DEVELOPMENTAL, attachment=LOW, noise=3.0)
        self.assertIsNone(ask)

    def test_the_ask_is_below_the_full_renewal_on_average_and_never_below_the_floor(self):
        neutral = asking_salary(man(5_000), man(6_000), contract=REGISTERED, attachment=Attachment.NEUTRAL, noise=0)
        self.assertEqual(neutral, man(round(6_000 * (1 - ASK_MARGIN) / 10) * 10))
        low = asking_salary(man(20_000), man(12_000), contract=REGISTERED, attachment=HIGH, noise=-5.0)
        self.assertEqual(low, salary_floor(man(20_000), contract=REGISTERED))

    def test_a_lower_attachment_asks_more(self):
        asks = [
            asking_salary(man(5_000), man(6_000), contract=REGISTERED, attachment=item, noise=0.5)
            for item in (HIGH, Attachment.NEUTRAL, LOW)
        ]
        self.assertEqual(asks, sorted(asks))
        self.assertLess(asks[0], asks[2])

    def test_the_noise_is_deterministic_per_world_year_and_player(self):
        self.assertEqual(holdout_noise(SEED, YEAR, 7), holdout_noise(SEED, YEAR, 7))
        self.assertNotEqual(holdout_noise(SEED, YEAR, 7), holdout_noise(SEED, YEAR, 8))
        self.assertNotEqual(holdout_noise(SEED, YEAR, 7), holdout_noise(SEED, YEAR + 1, 7))


class SettleHoldoutTest(unittest.TestCase):
    def test_the_settlement_is_between_the_offer_and_the_ask(self):
        self.assertEqual(settle_holdout(man(4_000), man(5_000)), man(4_500))
        self.assertEqual(settle_holdout(man(10_000), man(12_000)), man(11_000))

    def test_an_ask_within_the_offer_is_the_offer(self):
        self.assertEqual(settle_holdout(man(5_000), man(5_000)), man(5_000))
        self.assertEqual(settle_holdout(man(5_000), man(4_000)), man(5_000))

    def test_the_settlement_is_always_above_the_offer(self):
        for offer, ask in ((420, 430), (9_990, 10_100), (2_060, 2_070), (10_000, 10_100)):
            settled = settle_holdout(man(offer), man(ask))
            with self.subTest(offer=offer, ask=ask):
                self.assertGreater(settled, man(offer))
                self.assertLessEqual(settled, man(ask))


class DecideRenewalsWithHoldoutsTest(unittest.TestCase):
    def roster(self, count: int = 120, *, attachment_: Attachment = Attachment.NEUTRAL):
        return [
            replace(
                offseason_player(i, salary=man(500 + 37 * i), level=40 + i % 25, plate_appearances=40 * (i % 15)),
                attachment=attachment_,
            )
            for i in range(1, count + 1)
        ]

    def test_without_holdouts_an_ample_budget_gives_the_full_renewal(self):
        """予算が十分で保留しなければ、K1b と同じ額（満額の更改）。保留したら提示と希望の中間。"""
        for renewal, player in zip(
            decide_renewals(self.roster(), year=YEAR, budget=None, world_seed=SEED), self.roster(), strict=True
        ):
            assert player.salary is not None
            full = ai_renewal_offer(
                player.salary, market_salary(market_facts(player, YEAR)), contract=REGISTERED, room_factor=1.0
            )
            with self.subTest(player=player.player_id):
                self.assertEqual(renewal.offer, full)
                self.assertEqual(renewal.fair, full)
                if renewal.holdout:
                    self.assertGreater(renewal.salary, renewal.offer)
                else:
                    self.assertEqual(renewal.salary, renewal.offer)

    def test_the_holdout_is_decided_by_the_ask(self):
        """提示 ≥ 希望なら合意、提示 < 希望なら保留し、妥結は提示より多く希望以下。"""
        for renewal, player in zip(
            decide_renewals(self.roster(), year=YEAR, budget=0, world_seed=SEED), self.roster(), strict=True
        ):
            assert player.salary is not None
            ask = asking_salary(
                player.salary,
                renewal.fair,
                contract=REGISTERED,
                attachment=player.attachment,
                noise=holdout_noise(SEED, YEAR, player.player_id),
            )
            assert ask is not None
            with self.subTest(player=player.player_id):
                self.assertEqual(renewal.holdout, renewal.offer < ask)
                if renewal.holdout:
                    self.assertEqual(renewal.salary, settle_holdout(renewal.offer, ask))
                    self.assertLessEqual(renewal.salary, ask)

    def test_squeezing_the_budget_and_a_low_attachment_cause_more_holdouts(self):
        def holdouts(roster, budget):
            return sum(r.holdout for r in decide_renewals(roster, year=YEAR, budget=budget, world_seed=SEED))

        ample = holdouts(self.roster(), None)
        self.assertLess(ample, len(self.roster()) // 10, "満額どおりの提示ならめったに保留しない")
        self.assertGreater(holdouts(self.roster(), 0), ample)
        self.assertGreater(holdouts(self.roster(attachment_=LOW), None), ample)

    def test_developmental_players_always_agree(self):
        roster = [
            replace(offseason_player(i, salary=man(300), level=45, contract=DEVELOPMENTAL), attachment=LOW)
            for i in range(1, 40)
        ]
        renewals = decide_renewals(roster, year=YEAR, budget=0, world_seed=SEED)
        self.assertFalse(any(renewal.holdout for renewal in renewals))

    def test_the_record_carries_the_salary_the_full_renewal_and_the_mark(self):
        (renewal,) = decide_renewals(self.roster(1), year=YEAR, budget=None, world_seed=SEED)
        self.assertEqual(
            renewal.record(YEAR), RenewalRecord(YEAR, renewal.salary, renewal.fair, holdout=renewal.holdout)
        )

    def test_a_past_renewal_rebuilds_the_full_renewal_from_the_same_facts(self):
        player = self.roster(1)[0]
        assert player.salary is not None
        (renewal,) = decide_renewals([player], year=YEAR, budget=0, world_seed=SEED)
        rebuilt = past_renewal(
            year=YEAR,
            previous=player.salary,
            salary=renewal.salary,
            facts=market_facts(player, YEAR),
            holdout=renewal.holdout,
        )
        self.assertEqual(rebuilt, renewal.record(YEAR))
        self.assertEqual(rebuilt.fair, fair_renewal(player.salary, renewal.market, contract=REGISTERED))


class MeetingAndCloseAgreeTest(unittest.TestCase):
    def test_the_meeting_and_the_close_decide_the_same_renewals(self):
        """会議を始めるとき（`prepare_meeting`）と締めるとき（`plan_offseason`）で、保留を含む更改が一致する。"""
        base = paid_club(1, foreign=0, payroll_cap=AMPLE_CAP)
        players = tuple(replace(player, attachment=LOW if player.player_id % 2 else HIGH) for player in base.players)
        clubs = [replace(base, players=players)]
        context = DraftContext(DraftOrderRule.NPB, DraftStandings(leagues=((1,),)))
        arguments = {"year": YEAR, "world_seed": SEED, "start_year": START_YEAR, "used_names": (), "draft": context}
        meeting = prepare_meeting(clubs, **arguments)
        closed = plan_offseason(clubs, **arguments)
        self.assertEqual(meeting.renewals, closed.renewals)


if __name__ == "__main__":
    unittest.main()
