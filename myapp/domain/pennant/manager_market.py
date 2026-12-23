"""監督の人事（#210 M2）。後任の候補・AI 球団の交代・締めるときの交代の計画。

**純粋な値と規則**で、DB にも Django にも触れない。

決定（#430。2026-12-23 ユーザー決定、6問とも推奨）:

- **候補は保存せず導く**（`candidate_pool`）。世界で引退した日本人の選手（締める年の前年までに引退・首脳陣に
  なったことがない）と、解任・交代で退いていまどこにも就いていない監督を知名度の順に `CANDIDATE_COUNT` 人まで、
  足りない分を架空の人で補う。年齢は翌年の4月1日に `MIN_CANDIDATE_AGE`〜`MAX_CANDIDATE_AGE` 歳。
  材料はオフの間変わらない（引退から1年以上の選手の試合は締めた年のもの・オフの間は名簿も首脳陣も書かれない）ので、
  画面とシーズンを締める処理が同じ候補を引ける
- **元の選手の方針は現役時代から傾ける**（`career_leans` → `staff.draw_style`）。乱数は年に依らず、同じ人は
  毎年同じ方針になる。就任したときに保存する（Q5）
- **AI 球団の交代は決定的**（Q1。`ai_manager_change`）: 在任3年目以降、Bクラスが3年続くか最下位が2年続けば解任。
  区分の出典は `finish_class.py`
- **受け持つ球団の監督は、高齢の退任と GM の判断でだけ代わる**。GM が後任を選ばなかった高齢の退任は、AI と同じ
  選び方で後任が就く（Q3）
- 後任は世界の人を優先し、その球団の元選手を `HOMETOWN_WEIGHT` 倍選びやすくする（`choose_successor`）。
  候補を使い切っても架空の人を引き足すので尽きない（`CandidatePool.take_successor`）
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableSet, Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum

from ..simulation.randomness import GameRandom, game_uniform, weighted_index
from .finish_class import ClubFinish, FinishClass
from .offseason_player import TrackRecord
from .release import career_points
from .staff import (
    Appointment,
    ManagerChanges,
    StaffAssignment,
    StaffDeparture,
    StaffMember,
    StaffRole,
    StaffTenure,
    StyleLeans,
    age_in_year,
    draw_manager,
    draw_style,
    manager_random,
    manager_retires,
)

# 候補の年齢の幅（翌年の4月1日の満年齢）
MIN_CANDIDATE_AGE = 40
MAX_CANDIDATE_AGE = 67
# 候補の人数（Q2）
CANDIDATE_COUNT = 8
# AI 球団の解任: 在任この年数目から、Bクラスがこの年数続くか、最下位がこの年数続けば解任する（Q1）
DISMISSAL_MIN_SEASONS = 3
B_CLASS_STREAK = 3
LAST_PLACE_STREAK = 2
# 後任を選ぶとき、その球団の元選手の重み（ほかの候補は1）
HOMETOWN_WEIGHT = 3.0
# 知名度: 元の選手は通算の実績（`release.career_points`。主力の1シーズン ≒ 1）＋タイトル1つあたり、
# 前の監督は率いたシーズン1つあたり
TITLE_FAME = 1.0
MANAGER_FAME_PER_SEASON = 1.0

# --- 現役時代からの方針の傾き（`career_leans`）。600打席あたり・先発1試合あたりで見る ---
# しきい値は世界の平均を挟んで両側がほぼ同じ数になるように置いた（8リーグの世界の9シーズン目の引退した選手で、
# 盗塁は平均 8.6・犠打は 10.1（600打席あたり）、先発1試合あたり 17.3アウト。#430 の実測）
# 打者の軸（盗塁・犠打・代打）を見る打席の下限（およそ3シーズンの主力）。これより少なければ傾けない
LEAN_MIN_PLATE_APPEARANCES = 1500
# 盗塁（600打席あたり）。これ以上なら盗塁の側へ、以下なら少ない側へ
LEAN_STEALS_HIGH = 14.0
LEAN_STEALS_LOW = 4.0
# 犠打（600打席あたり）
LEAN_BUNTS_HIGH = 15.0
LEAN_BUNTS_LOW = 6.0
# 代打で出た試合の割合（打撃の明細のある試合のうち）がこれ以上なら代打の側へ。少ない側には傾けない
# （主力はみな代打で出ないので、少ない側に傾けると代打の軸だけ大きく偏る）
LEAN_PINCH_SHARE_HIGH = 0.20
# 先発の長さ: 先発がこの数以上の投手は、先発1試合あたりのアウトで傾ける
LEAN_MIN_STARTS = 30
LEAN_START_OUTS_HIGH = 19.0
LEAN_START_OUTS_LOW = 15.5
# 救援の投手（先発がこの数未満で、救援の登板がこの数以上）は継投の早い側へ
LEAN_RELIEVER_MAX_STARTS = 10
LEAN_MIN_RELIEF_APPEARANCES = 300
_PER_PLATE_APPEARANCES = 600


class CandidateOrigin(Enum):
    """後任の候補の出どころ。値は画面の表記の素。"""

    PLAYER = "元選手"
    MANAGER = "前監督"
    FICTIONAL = "新任"

    @property
    def label(self) -> str:
        return self.value


@dataclass(frozen=True)
class ManagerCandidateKey:
    """候補を引き直しても同じ人を指す鍵。元選手は選手の id、前監督は人の id、架空の人は候補の中の番号。"""

    origin: CandidateOrigin
    ref: int

    @property
    def order(self) -> tuple[int, int]:
        """並びの安定のための順（出どころ・番号）。"""
        return list(CandidateOrigin).index(self.origin), self.ref


@dataclass(frozen=True)
class RetiredCareer:
    """世界で引退した選手の経歴（世界の中の公式戦の成績だけ。分岐前の成績は数えない）。

    呼び出し側が引退の在籍・世界の試合・表彰から導いて渡す値で、これ自体は保存しない。
    `team_id` は最後に在籍した球団、`retired_year` は引退した年（在籍を閉じた年）。
    """

    player_id: int
    name: str
    name_kana: str
    birth_date: date | None
    is_foreign: bool
    team_id: int
    retired_year: int
    # 打撃
    plate_appearances: int = 0
    games_batted: int = 0
    pinch_hit_games: int = 0
    hits: int = 0
    home_runs: int = 0
    stolen_bases: int = 0
    sacrifice_bunts: int = 0
    # 投球（`start_outs` は先発した試合のアウトの合計）
    starts: int = 0
    start_outs: int = 0
    relief_appearances: int = 0
    wins: int = 0
    saves: int = 0
    holds: int = 0
    # 世界の中で取ったタイトルの数
    titles: int = 0

    @property
    def fame(self) -> float:
        """知名度（通算の実績とタイトル）。"""
        record = TrackRecord(
            hits=self.hits, home_runs=self.home_runs, wins=self.wins, saves=self.saves, holds=self.holds
        )
        return career_points(record) + TITLE_FAME * self.titles


@dataclass(frozen=True)
class ManagerCandidate:
    """後任の候補ひとり。`member` は就くときに保存する人（前監督は保存済みの人で `id` がある）。

    `former_team_id` は元選手なら最後に在籍した球団、前監督なら最後に率いた球団（架空の人は None）。
    """

    key: ManagerCandidateKey
    member: StaffMember
    fame: float = 0.0
    former_team_id: int | None = None


def candidate_birth_window(year: int) -> tuple[date, date]:
    """締める年 `year` の候補になれる生年月日の幅（最も早い日, 最も遅い日。どちらも含む）。

    翌年の4月1日に `MIN_CANDIDATE_AGE`〜`MAX_CANDIDATE_AGE` 歳（`age_in_year`）の人の生年月日。読む側が引退した選手を
    SQL で絞るのに使う（判定の出典は `eligible_former_player`。ここは同じ境を日付にしただけ）。
    """
    next_year = year + 1
    return date(next_year - MAX_CANDIDATE_AGE - 1, 4, 2), date(next_year - MIN_CANDIDATE_AGE, 4, 1)


def _age_fits(birth_date: date | None, year: int) -> bool:
    if birth_date is None:
        return False
    return MIN_CANDIDATE_AGE <= age_in_year(birth_date, year + 1) <= MAX_CANDIDATE_AGE


def eligible_former_player(career: RetiredCareer, *, year: int, staff_player_ids: Iterable[int]) -> bool:
    """締める年 `year` のオフに、元選手として候補になれるか。

    前年（`year` − 1）以前に引退した・日本人（外国人枠の対象でない）・翌年の年齢が幅の中・首脳陣になったことがない。
    """
    return (
        career.retired_year <= year - 1
        and not career.is_foreign
        and _age_fits(career.birth_date, year)
        and career.player_id not in set(staff_player_ids)
    )


def eligible_former_manager(member: StaffMember, tenures: Sequence[StaffTenure], *, year: int) -> bool:
    """締める年 `year` のオフに、前監督として候補になれるか。

    最後の就任を解任か交代で退いた・いまどこにも就いていない・翌年の年齢が幅の中。高齢の退任と、理由の無い
    （M1 で閉じた）就任の人は候補にしない。
    """
    if not tenures or any(tenure.is_current for tenure in tenures):
        return False
    last = max(tenures, key=lambda tenure: (tenure.last_year or 0, tenure.first_year))
    return last.left_via in (StaffDeparture.DISMISSED, StaffDeparture.REPLACED) and _age_fits(member.birth_date, year)


def _lean(value: float, *, high: float, low: float | None) -> int:
    if value >= high:
        return 1
    if low is not None and value <= low:
        return -1
    return 0


def career_leans(career: RetiredCareer) -> StyleLeans:
    """現役時代の成績から方針の傾きを決める（固定のしきい値。試合の少ない人は0）。

    - 盗塁・犠打: 600打席あたりの数（打席が `LEAN_MIN_PLATE_APPEARANCES` 以上の人だけ）
    - 代打: 代打で出た試合の割合が高ければ代打の側へ（少ない側には傾けない）
    - 継投: 先発の多い投手は先発1試合あたりのアウト、救援の多い投手は継投の早い側へ
    """
    steals = bunts = pinch = 0
    if career.plate_appearances >= LEAN_MIN_PLATE_APPEARANCES:
        per = _PER_PLATE_APPEARANCES / career.plate_appearances
        steals = _lean(career.stolen_bases * per, high=LEAN_STEALS_HIGH, low=LEAN_STEALS_LOW)
        bunts = _lean(career.sacrifice_bunts * per, high=LEAN_BUNTS_HIGH, low=LEAN_BUNTS_LOW)
        share = career.pinch_hit_games / career.games_batted if career.games_batted else 0.0
        pinch = _lean(share, high=LEAN_PINCH_SHARE_HIGH, low=None)
    leash = 0
    if career.starts >= LEAN_MIN_STARTS:
        leash = _lean(career.start_outs / career.starts, high=LEAN_START_OUTS_HIGH, low=LEAN_START_OUTS_LOW)
    elif career.starts < LEAN_RELIEVER_MAX_STARTS and career.relief_appearances >= LEAN_MIN_RELIEF_APPEARANCES:
        leash = -1
    return StyleLeans(starter_leash=leash, pinch_hitting=pinch, base_stealing=steals, bunting=bunts)


def former_player_member(career: RetiredCareer, *, world_seed: int) -> StaffMember:
    """元選手が首脳陣に就くときの人。方針は現役時代の傾きで引く（乱数は世界のシードと選手の id だけで、年に依らない）。

    名前・よみ・生年月日は選手の値（保存の側は写さない）。
    """
    rng = manager_random(world_seed, 0, f"manager-style:{career.player_id}")
    assert career.birth_date is not None, "候補の元選手には生年月日がある（`eligible_former_player`）"
    return StaffMember(
        name=career.name,
        name_kana=career.name_kana,
        birth_date=career.birth_date,
        style=draw_style(rng, career_leans(career)),
        player_id=career.player_id,
    )


def _tenures_by_member(history: Iterable[StaffAssignment]) -> dict[int, tuple[StaffMember, list[StaffTenure]]]:
    found: dict[int, tuple[StaffMember, list[StaffTenure]]] = {}
    for item in history:
        member_id = item.tenure.member_id
        found.setdefault(member_id, (item.member, []))[1].append(item.tenure)
    return found


def world_candidates(
    careers: Iterable[RetiredCareer], history: Sequence[StaffAssignment], *, year: int, world_seed: int
) -> list[ManagerCandidate]:
    """世界の人の候補（元選手と前監督）を、知名度の高い順に全員。同じ知名度は出どころ・鍵の順。"""
    staff_player_ids = {item.member.player_id for item in history if item.member.player_id is not None}
    found = [
        ManagerCandidate(
            key=ManagerCandidateKey(CandidateOrigin.PLAYER, career.player_id),
            member=former_player_member(career, world_seed=world_seed),
            fame=career.fame,
            former_team_id=career.team_id,
        )
        for career in careers
        if eligible_former_player(career, year=year, staff_player_ids=staff_player_ids)
    ]
    for member_id, (member, tenures) in sorted(_tenures_by_member(history).items()):
        if not eligible_former_manager(member, tenures, year=year):
            continue
        last = max(tenures, key=lambda tenure: (tenure.last_year or 0, tenure.first_year))
        seasons = sum(tenure.seasons_through(year) for tenure in tenures)
        fame = MANAGER_FAME_PER_SEASON * seasons
        found.append(
            ManagerCandidate(
                key=ManagerCandidateKey(CandidateOrigin.MANAGER, member_id),
                member=member,
                fame=fame,
                former_team_id=last.team_id,
            )
        )
    return sorted(found, key=lambda candidate: (-candidate.fame, candidate.key.order))


def _fictional(index: int, *, year: int, world_seed: int, used_names: MutableSet[str]) -> ManagerCandidate:
    member = draw_manager(
        manager_random(world_seed, year, f"manager-candidate:{index}"), year=year + 1, used_names=used_names
    )
    return ManagerCandidate(key=ManagerCandidateKey(CandidateOrigin.FICTIONAL, index), member=member)


class CandidatePool:
    """締める年のオフの後任の候補（`CANDIDATE_COUNT` 人）と、使い切ったときに引き足す架空の人。

    就いた候補は外す（同じ人が2球団に就かない）。引き足す架空の人の番号は `CANDIDATE_COUNT` から続ける。
    """

    def __init__(
        self, candidates: Sequence[ManagerCandidate], *, year: int, world_seed: int, used_names: MutableSet[str]
    ) -> None:
        self._candidates = tuple(candidates)
        self._taken: set[ManagerCandidateKey] = set()
        self._year = year
        self._world_seed = world_seed
        self._used_names = used_names
        self._next_index = (
            max(
                [CANDIDATE_COUNT - 1]
                + [c.key.ref for c in self._candidates if c.key.origin is CandidateOrigin.FICTIONAL]
            )
            + 1
        )

    @property
    def candidates(self) -> tuple[ManagerCandidate, ...]:
        """候補（画面に出す人。世界の人が知名度の順、続けて架空の人）。"""
        return self._candidates

    def available(self) -> list[ManagerCandidate]:
        """まだ就いていない候補（並びは `candidates` と同じ）。"""
        return [candidate for candidate in self._candidates if candidate.key not in self._taken]

    def take(self, key: ManagerCandidateKey) -> ManagerCandidate | None:
        """鍵の候補を就ける（外す）。候補にない・既に就いた鍵は None。"""
        candidate = next((c for c in self.available() if c.key == key), None)
        if candidate is not None:
            self._taken.add(key)
        return candidate

    def take_successor(self, team_id: int, rng: GameRandom) -> ManagerCandidate:
        """球団 `team_id` の後任を AI の選び方（`choose_successor`）で就ける。

        候補を使い切っていれば架空の人を引き足す。
        """
        candidate = choose_successor(self.available(), team_id, rng)
        if candidate is None:
            candidate = _fictional(
                self._next_index, year=self._year, world_seed=self._world_seed, used_names=self._used_names
            )
            self._next_index += 1
        self._taken.add(candidate.key)
        return candidate


def candidate_pool(
    careers: Iterable[RetiredCareer],
    history: Sequence[StaffAssignment],
    *,
    year: int,
    world_seed: int,
    used_names: MutableSet[str],
) -> CandidatePool:
    """締める年 `year` のオフの後任の候補。世界の人を知名度の順に `CANDIDATE_COUNT` 人まで、足りない分を架空の人。

    `history` は世界の首脳陣のすべての就任（人つき）。架空の人の名前は `used_names`（世界の選手・新人・首脳陣）と
    重ねず、引いた名前を足す。同じ材料なら何度呼んでも同じ候補になる。
    """
    found = world_candidates(careers, history, year=year, world_seed=world_seed)[:CANDIDATE_COUNT]
    fictional = [
        _fictional(index, year=year, world_seed=world_seed, used_names=used_names)
        for index in range(CANDIDATE_COUNT - len(found))
    ]
    return CandidatePool([*found, *fictional], year=year, world_seed=world_seed, used_names=used_names)


def choose_successor(available: Sequence[ManagerCandidate], team_id: int, rng: GameRandom) -> ManagerCandidate | None:
    """AI の後任の選び方。世界の人（元選手・前監督）がいればその中から（その球団の元選手は `HOMETOWN_WEIGHT` 倍）、
    いなければ架空の人の先頭。候補が尽きていれば None。乱数は世界の人を選ぶときだけ1回引く。"""
    world = [candidate for candidate in available if candidate.key.origin is not CandidateOrigin.FICTIONAL]
    if world:
        weights = [
            HOMETOWN_WEIGHT
            if candidate.key.origin is CandidateOrigin.PLAYER and candidate.former_team_id == team_id
            else 1.0
            for candidate in world
        ]
        return world[weighted_index(rng, weights)]
    return next(iter(available), None)


def ai_manager_change(tenure: StaffTenure, finishes: Mapping[int, Mapping[int, ClubFinish]], *, year: int) -> bool:
    """AI 球団が、締める年 `year` で監督を解任するか（決定的。Q1）。`finishes` は年 → 球団 → 最終順位。

    在任 `DISMISSAL_MIN_SEASONS` 年目以降で、在任中に Bクラスが `B_CLASS_STREAK` 年続くか、最下位が
    `LAST_PLACE_STREAK` 年続いたら解任する。Aクラスを挟めば数え直す。順位の無い年（試合の無いリーグ）は続きを切る。
    """
    if tenure.seasons_through(year) < DISMISSAL_MIN_SEASONS:
        return False

    def streak(length: int, *, last_place: bool) -> bool:
        for season in range(year - length + 1, year + 1):
            finish = finishes.get(season, {}).get(tenure.team_id)
            if finish is None or not tenure.covers(season):
                return False
            if not (finish.is_last_place if last_place else finish.finish_class is FinishClass.B):
                return False
        return True

    return streak(B_CLASS_STREAK, last_place=False) or streak(LAST_PLACE_STREAK, last_place=True)


def _current_managers(history: Iterable[StaffAssignment], year: int) -> dict[int, StaffAssignment]:
    return {
        item.tenure.team_id: item
        for item in history
        if item.tenure.role is StaffRole.MANAGER and item.tenure.is_current and item.tenure.covers(year)
    }


def history_years_needed(
    history: Iterable[StaffAssignment], *, year: int, managed_team_id: int | None, start_year: int
) -> tuple[int, ...]:
    """AI の交代の判定に、締める年より前のどの年の最終順位が要るか（重い読み込みを要るときだけにする）。

    在任 `DISMISSAL_MIN_SEASONS` 年目以降の監督のいる AI 球団があれば、締める年の前の数年（世界の開幕年から）。
    なければ空。
    """
    span = max(B_CLASS_STREAK, LAST_PLACE_STREAK)
    needed = any(
        team_id != managed_team_id and item.tenure.seasons_through(year) >= DISMISSAL_MIN_SEASONS
        for team_id, item in _current_managers(history, year).items()
    )
    if not needed:
        return ()
    return tuple(season for season in range(year - span + 1, year) if season >= start_year)


def plan_manager_changes(
    history: Sequence[StaffAssignment],
    team_ids: Iterable[int],
    *,
    year: int,
    world_seed: int,
    managed_team_id: int | None,
    finishes: Mapping[int, Mapping[int, ClubFinish]],
    careers: Iterable[RetiredCareer],
    used_names: MutableSet[str],
    chosen: ManagerCandidateKey | None = None,
) -> ManagerChanges:
    """締める年 `year` の監督の交代。`history` は世界の首脳陣のすべての就任（人つき）。就任は翌年から。

    1. 高齢の退任（`staff.manager_retires`）。全球団
    2. AI 球団の解任（`ai_manager_change`）。受け持つ球団は成績で代わらない
    3. 受け持つ球団は、GM が後任を選んでいれば（`chosen`）交代
    4. 後任: 受け持つ球団の指名を先に就け（候補に無くなった鍵は AI の選び方に落とす）、残りの球団は乱数の順に
       AI の選び方（`CandidatePool.take_successor`）で。監督のいない球団（この機能より前の世界）にも就く

    `used_names` には架空の後任の名前を足す（呼ぶ側が世界の選手・新人・首脳陣の名前を渡す）。
    """
    managers = _current_managers(history, year)
    departures: list[StaffTenure] = []
    vacant: list[int] = []
    for team_id in sorted(set(team_ids)):
        current = managers.get(team_id)
        if current is None:
            vacant.append(team_id)
            continue
        draw = game_uniform(world_seed, year, f"manager-retire:{team_id}")
        if manager_retires(current.member.age_in(year + 1), draw):
            reason = StaffDeparture.RETIRED
        elif team_id != managed_team_id and ai_manager_change(current.tenure, finishes, year=year):
            reason = StaffDeparture.DISMISSED
        elif team_id == managed_team_id and chosen is not None:
            reason = StaffDeparture.REPLACED
        else:
            continue
        departures.append(current.tenure.close(year, left_via=reason))
        vacant.append(team_id)
    if not vacant:
        return ManagerChanges(departures=tuple(departures))

    pool = candidate_pool(careers, history, year=year, world_seed=world_seed, used_names=used_names)
    successors: dict[int, ManagerCandidate] = {}
    if managed_team_id in vacant and chosen is not None:
        picked = pool.take(chosen)
        if picked is not None:
            successors[managed_team_id] = picked
    rest = sorted(
        (team_id for team_id in vacant if team_id not in successors),
        key=lambda team_id: (game_uniform(world_seed, year, f"manager-order:{team_id}"), team_id),
    )
    for team_id in rest:
        successors[team_id] = pool.take_successor(team_id, manager_random(world_seed, year + 1, f"manager:{team_id}"))
    appointments = tuple(
        Appointment(member=successors[team_id].member, team_id=team_id, role=StaffRole.MANAGER, first_year=year + 1)
        for team_id in vacant
    )
    return ManagerChanges(departures=tuple(departures), appointments=appointments)
