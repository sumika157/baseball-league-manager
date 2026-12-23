"""ペナントの選手の愛着と契約更改の保留（#40 K1c-1・#395）。

計画（#395）と 2026-12-23 のユーザーの決定から:
- 保留の印は契約の `holdout`（新しく保存する唯一の事実）。締める処理が翌年の契約に書き、希望額と提示額は保存しない
- 締めた直後のメッセージに保留の人数（全球団と自軍）、オフの結果と選手ページの年俸の推移に保留の印
- 愛着は保存せず、直近の契約と、締めたときと同じ材料から導き直した相場で導く（`AttachmentReader`）。導き直した
  満額の更改は、締めたときの満額の更改と一致する
- 受け持つ球団もいまは AI と同じ規則（お任せ）

世界は `test_pennant_salary.SalaryCase`（2リーグ×3球団・公式戦を1週間だけ進めて終えた年にする）。
保留を起こすために、希望額の割り引き `ASK_MARGIN` を負にして（希望額 ＝ 満額の1.5倍）支配下のほぼ全員を保留させる。
"""

from __future__ import annotations

from unittest import mock

from myapp.domain.pennant import offseason as offseason_module
from myapp.domain.pennant import salary as salary_module
from myapp.domain.pennant.attachment import derive_attachment
from myapp.domain.pennant.contract import Salary, SalaryContract
from myapp.domain.pennant.offseason import OffseasonPlan
from myapp.infrastructure import orm_models
from myapp.infrastructure.queries import DjangoPayrollQuery
from myapp.infrastructure.repositories import DjangoAwardRepository, DjangoSalaryContractRepository
from myapp.presentation.views import (
    build_offseason_view_service,
    build_pennant_offseason_service,
    build_pennant_payroll_view_service,
)

from ..helpers import world_ledger, ws_url
from .test_pennant_salary import SalaryCase
from .world_case import YEAR

# 希望額 ＝ 満額の更改 × 1.5（乱数の幅 ±数%では届かない）。支配下はほぼ全員が保留する
GREEDY = mock.patch.object(salary_module, "ASK_MARGIN", -0.5)


class HoldoutCase(SalaryCase):
    def close_with_holdouts(self):
        """保留を起こして締め、締める処理が計算した計画と結果を返す。"""
        plans: list[OffseasonPlan] = []
        original = offseason_module.plan_offseason

        def capture(*args, **kwargs):
            plans.append(original(*args, **kwargs))
            return plans[-1]

        self.finish_regular_season()
        with GREEDY, mock.patch("myapp.application.pennant_offseason.plan_offseason", side_effect=capture):
            result = self.close()
        return plans[0], result

    def next_contracts(self) -> dict[int, SalaryContract]:
        return {c.player_id: c for c in DjangoSalaryContractRepository(self.scope()).find_by_year(YEAR + 1)}

    def managed_team(self) -> int:
        team_id = world_ledger().find_by_id(self.world_id).managed_team_id
        assert team_id is not None
        return team_id


class RepositoryTest(HoldoutCase):
    def test_the_holdout_mark_round_trips(self):
        player_id = next(iter(self.active_player_ids()))
        repository = DjangoSalaryContractRepository(self.scope())
        repository.add_all([SalaryContract.for_year(player_id, YEAR + 1, Salary(800 * 10_000), holdout=True)])
        (saved,) = [c for c in repository.find_by_year(YEAR + 1) if c.player_id == player_id]
        self.assertTrue(saved.holdout)
        self.assertFalse(next(c for c in repository.find_by_year(YEAR) if c.player_id == player_id).holdout)
        (member,) = [
            m
            for m in DjangoPayrollQuery(self.scope()).for_player(player_id, through_year=YEAR + 1)
            if m.year == YEAR + 1
        ]
        self.assertTrue(member.holdout)

    def test_award_counts_through_a_year(self):
        self.finish_regular_season()
        self.close()
        awards = DjangoAwardRepository(self.scope())
        self.assertEqual(awards.count_by_player_through(YEAR), awards.count_by_player())
        self.assertEqual(awards.count_by_player_through(YEAR - 1), {})


class CloseTest(HoldoutCase):
    def test_closing_writes_the_holdout_mark_and_counts_it(self):
        plan, result = self.close_with_holdouts()
        contracts = self.next_contracts()
        held = {renewal.player_id for renewal in plan.renewals if renewal.holdout}
        self.assertTrue(held, "希望が満額の1.5倍なら支配下は保留する")
        self.assertEqual({pid for pid, c in contracts.items() if c.holdout}, held)
        self.assertEqual(result.holdout_count, len(held))
        own = set(
            orm_models.PlayerStint.objects.filter(team_id=self.managed_team(), to_year=None).values_list(
                "player_id", flat=True
            )
        )
        self.assertEqual(result.own_holdout_count, len(held & own))
        for renewal in plan.renewals:
            with self.subTest(player=renewal.player_id):
                self.assertEqual(contracts[renewal.player_id].salary, renewal.salary)
                if renewal.holdout:
                    self.assertGreater(renewal.salary, renewal.offer, "妥結は提示より多い")

    def test_newcomers_never_hold_out(self):
        plan, _ = self.close_with_holdouts()
        renewed = {renewal.player_id for renewal in plan.renewals}
        newcomers = [c for pid, c in self.next_contracts().items() if pid not in renewed]
        self.assertTrue(newcomers)
        self.assertFalse(any(c.holdout for c in newcomers))

    def test_the_reader_rebuilds_the_same_full_renewal_as_the_close(self):
        """翌年の愛着は、締めたときの更改（満額の更改と保留）から導いた値と一致する（相場を同じ材料で導き直す）。"""
        plan, _ = self.close_with_holdouts()
        records = {renewal.player_id: renewal.record(YEAR) for renewal in plan.renewals}
        service = build_pennant_offseason_service(self.scope())
        world = world_ledger().find_by_id(self.world_id)
        inputs = service._inputs.read(world, YEAR + 1)
        checked = 0
        for club in inputs.clubs:
            for player in club.players:
                if player.player_id not in records:
                    continue
                expected = derive_attachment(
                    [records[player.player_id]],
                    homegrown=player.track_record.homegrown,
                    seasons=player.track_record.seasons,
                    year=YEAR + 1,
                )
                with self.subTest(player=player.player_id):
                    self.assertEqual(player.attachment, expected)
                checked += 1
        self.assertGreater(checked, 0)


class ScreenTest(HoldoutCase):
    def test_the_close_message_shows_the_holdouts(self):
        self.finish_regular_season()
        self.client.force_login(self.owner)
        with GREEDY:
            response = self.client.post(
                ws_url("pennant_close_season", self.world_id), {"expected_year": YEAR}, follow=True
            )
        held = sum(1 for c in self.next_contracts().values() if c.holdout)
        self.assertGreater(held, 0)
        self.assertContains(response, f"（うち保留 {held}人・自軍 ")

    def test_the_offseason_and_the_player_page_show_the_mark(self):
        plan, _ = self.close_with_holdouts()
        summary = build_offseason_view_service(self.scope()).get_summary(self.context(), YEAR)
        assert summary is not None and summary.renewals is not None
        self.assertEqual(summary.renewals.total_holdouts, sum(1 for r in plan.renewals if r.holdout))
        held_rows = [row for row in summary.renewals.own if row.holdout]
        self.assertTrue(held_rows)
        content = self.client.get(ws_url("pennant_offseason", self.world_id, YEAR)).content.decode()
        self.assertIn(f"（うち保留 {summary.renewals.total_holdouts}人）", content)
        self.assertEqual(content.count('data-testid="holdout-mark"'), len(held_rows))

        player_id = held_rows[0].player_id
        history = build_pennant_payroll_view_service(self.scope()).history(self.context(), player_id)
        self.assertEqual([row.year for row in history if row.holdout], [YEAR + 1])
        page = self.client.get(ws_url("pennant_player_detail", self.world_id, self.managed_team(), player_id))
        self.assertContains(page, 'data-testid="holdout-mark"', count=1)
