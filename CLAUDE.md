# プロジェクト規則

野球リーグ管理の Django アプリ。セットアップと起動は [README.md](README.md)、画面構成・仕様・アーキテクチャは Wiki（原稿は [docs/wiki/](docs/wiki/)。入口は [Home](docs/wiki/Home.md)）を参照。

ここには**どのファイルを触るときでも効く規則**だけを書く。特定の場所でだけ効く規則は `.claude/rules/`（`paths` で
スコープ済み。該当ファイルを読んだときに読み込まれる）、手順とコマンドは `.claude/skills/` に置く。
**何を作るかを決める段階で必要な規則（依存の向き・出典の一元化・不変条件）はこのファイルに置く。**

## 実行環境

- **すべてのコマンドは Docker コンテナ経由**で実行する（`docker compose exec web python manage.py ...`）。ホストに Python 環境は無い。
- リポジトリの実体は WSL2 内（Windows からは `U:\`）。実行中コンテナへの操作（`exec` / `logs` / `ps`）は Windows 側から直接叩ける。
  **コンテナを新規作成する操作（`docker compose up` / `run`）だけは WSL 側から実行する**（Windows 側から作るとバインドマウントが
  実体と切り離され、書き込みが実リポジトリに届かない）。手順は `docker-ops` スキル。
- テスト（フル）は `docker compose exec web python manage.py test myapp.tests.domain myapp.tests.integration --parallel 4` と
  `docker compose exec web python manage.py test myapp.tests.e2e` の2回（WSL からは `make test`）。domain 層のみなら
  `docker compose exec -e DJANGO_SETTINGS_MODULE= web python -m unittest discover -s myapp/tests/domain -t .`（DB 不要・最速）。
  **手元では並列数を `auto` にしない**（手元のコンテナは他のエージェントと共有で、20本にしたら Docker のエンジンが応答しなくなった。#184）。
  CI は専用のランナーなので `auto` でよい。どれを流すかの判断は `run-tests` スキル。
- `.env` の値に `$` を含めない（Docker Compose が変数展開して壊す。エラーにならず気づけない）。
- `requirements.txt`・`requirements-dev.txt` は**間接依存まで `==` でバージョン固定**する。変更したら `docker compose build --no-cache` でイメージを作り直す。

## アーキテクチャ規則（DDD）

依存の向きは常に内側（domain）へ: `presentation → application → domain ← infrastructure`

- **`myapp/domain/` は Django を一切 import しない。** domain 層のテストは Django 設定なしで通ること。
- application は domain のインターフェース（`domain/repositories.py`）越しに永続化を使う。`infrastructure/orm_models.py` を直接 import しない。
- presentation（views）は application 経由で操作する。ORM モデルやリポジトリ実装を直接触らない。
- **更新と参照を分ける**: 更新はリポジトリ経由で集約単位（`Team` / `Game`）に読み書きする。一覧表示などの参照は `infrastructure/queries.py` から直接 DTO を作る（集約を組み立てない）。参照クエリのインターフェースは `application/queries.py`（戻り値が DTO のため domain には置けない）。
- **ワークスペースどうし・実データとペナントの世界を混ぜない**: リポジトリと参照クエリは範囲 `WorldScope(workspace_id, world_id)` を
  必須の引数で受け取り（既定値なし）、実データはそのワークスペース、ペナントはその世界だけを読み書きする。
  世界の台帳（`WorldRepository`・`WorldSummaryQuery`）もワークスペースの id を必須で受け取る。「範囲が無ければ全部読む」形の API を作らない。
  **例外は次の3つだけ**（どれも使ってよい場所を `test_wiring.py` が検査する）:
  - 管理画面専用の `admin_real_queryset`（全ワークスペースの実データ。`admin.py` だけ。運営向けの概況もここ）
  - ワークスペースそのものの台帳（`WorkspaceRepository`・`WorkspaceAccessQuery`・`WorkspaceListQuery`・`InvitationPreviewQuery`・`InvitationRepository`）。key・id・利用者・招待のトークンからワークスペースとそのメンバー・招待を引くだけで、中のデータ（リーグ・試合など）は読まない（招待の取消・期限切れの掃除はワークスペースの id で絞る）。ワークスペースの削除だけは中のデータを消すが、そのワークスペースの範囲（`WorldScope.real(ws)`）で絞って消す。ワークスペースの作成で見本のリーグを入れるときだけは、新しいワークスペースの範囲（`WorldScope.real(ws)`）で組み立てた `WorkspaceSampleService` が中のデータを書く（範囲は組み立て口が作る）
  - 台帳の相関副問い合わせ用の `real_teams_of_outer_workspace()`（`infrastructure/queries.py` だけ）

  ワークスペースは URL（`/w/<key>/`）の key から `workspace_view` が解決する。範囲を作るのは views の `_real_scope(request)`・
  `_world_scope(request, world_id)`、管理コマンドの `--workspace`・`--world`、テストの `real_scope()`・`world_scope()` だけ（Wiki「ペナントモードの仕組み」の「世界の分け方」・Wiki「ワークスペースの仕組み」の「範囲と例外」）。
- **依存の組み立ては `presentation/views.py` の `build_*()` 関数だけ。** サービスを増やすときは組み立て口もここに足し、依存を全部渡す
  （`tests/integration/test_wiring.py` が検査する）。管理コマンドとテスト（`tests/helpers.py` 経由）もここから取る。呼ぶ側ごとに一部の依存だけを
  渡さない（渡し忘れが「開く画面によって落ちるサービス」になる。管理画面のテンプレートタグで実際に起きた）。
  **組み立て口はすべて範囲（`scope`）を必須で受け取る**（台帳だけを読む `build_pennant_world_view(workspace_id)`・
  `build_workspace_access_query()`・`build_workspace_list_query()`・`build_workspace_service()`・`build_workspace_member_service()`・
  `build_invitation_preview_query()`・`build_workspace_management_query(workspace_id)` を除く）。
  ペナント専用・実データ専用の組み立て口に違う種類の範囲を渡すと `InvalidWorld`（どれがどれかは `test_wiring.py` の分類が出典）。
- **層をまたぐ受け渡しに素の `dict` を使わない。** application が presentation に返す形は `application/dto.py` の dataclass にする（文字列キーの dict は綴りを間違えても静的検査が黙る）。DTO に集約を包ませない。集約からの取り出しは application が担い、presentation は DTO を写すだけにする（前例: `application/game_edit.py` と `GameEditData`）。
- **application のサービスは対象ごとに分けてある**（参照は `LeagueViewService`・`TeamViewService`・`GameViewService`、
  更新は `RosterService`・`GameRecordingService`・`LeagueSetupService`・`WorkspaceService`・`WorkspaceMemberService`・`WorkspaceSampleService`。#219）。対象の違うメソッドを既存のサービスに足す前に、別のサービスに置けないか考える。
  参照のサービスに更新を足さない。分ける判断は選択肢としてユーザーに提示する。
- **サイトの権限は `WorkspaceAccess`（持ち主・編集者・チーム担当・閲覧）だけで判定する。** 判定の材料は `workspace_view` が要求ごとに
  1回読む。`is_staff`・`is_superuser` は管理画面に入る条件にだけ使い、サイトの読み書きの判定に使わない。`WorkspaceAccess` は「そのチームを
  編集できる役割か」だけを見て、チームがこのワークスペースのものかは見ない。他所の id を混ぜた書き込みは、範囲で絞ったリポジトリ・サービスが
  止める（新しい書き込みの経路は、id を必ず範囲で絞って引く）。

## 同じ事実の出典を2つ作らない

- **チームの勝敗・選手の通算成績・順位はテーブルに保持しない。** すべて `Game` から集計する。集計結果をフィールドやキャッシュとして保存する変更は入れない。
- **年齢は保持しない。** 生年月日から算出する。
- 投球回の変換（`5.2` = 5回2/3 = 17アウト）は `InningsPitched` 値オブジェクトが唯一の出典。他の場所に再実装しない。率（打率・防御率など）は試合ごとの率を平均せず、合算した実数から計算し直す。
- 選択肢の一覧（球場の屋根種別など）はドメインの値オブジェクトが唯一の出典。画面やモデルに複製しない。
- **成績のカウント項目は値オブジェクト（`BattingLine` / `PitchingLine` / `FieldingLine`）のフィールドが出典。** 永続化（`infrastructure/repositories.py` の `_BATTING_FIELDS` など）とテーブルの列はそれに従い、`tests/integration/test_stat_fields.py` が突き合わせる。**項目を増やすときは値オブジェクト・永続化・参照クエリ（守備）・マイグレーションを同じコミットで直す**（ずれても例外にならず、その項目だけ保存されないという静かな不具合になる）。

### 例外: 1試合の明細は打席の導出値だが、保存もする

**試合の成績の出典は打席（`GamePlateAppearance`）。** `GameBattingLine` / `GamePitchingLine` / `GameFieldingLine` /
`GameInningScore` はそこから導ける値だが、**通算成績の集計のために保存もしている**（この規則の例外。もう1つは下の表彰と日本一）。
自責点と失点は走者ごとの逐次再生でしか出せず、SQL で集計できないため（経緯と実測は Wiki「試合がすべての出典」）。

同じ事実が2か所にあるので、**集約が照合する**:

- `domain/services/scoring.py` の `ensure_lines_match_plate_appearances()` が、保存しようとしている明細を打席から数え直した値と突き合わせる。
- `DjangoGameRepository.save()` が保存前に必ず通す。`bulk_create` で直接書くコード（`seed_virtual_games`）は素通りするので、自分で呼ぶ。
- 照合しないのは勝敗・セーブ・ホールド・先発登板だけ（打席からは決まらず、イニングスコアと継投から決まる別の関心事）。

**この例外を他の項目に広げない。** 「集計が遅いから保存する」を一般化すると、通算成績も順位も保存する形に戻ってしまう。

### 例外: ペナントの締めたシーズンのタイトル受賞者（表彰）と日本一は保存する

ペナントの世界でシーズンを締めるとき、その年のタイトル受賞者（部門の1位。同率は全員）を**表彰**（`PennantAward`。
`domain/pennant/awards.py`）として保存する（#248。2026-10-15 ユーザー決定）。「集計の結果」ではなく
**締めた時点で確定した記録**として扱う。戦力外の実績の加点がタイトルの数を使い、締めるたびに過去の全シーズンを
導き直すと 8リーグの10シーズン目で約24秒かかるため。同じ扱いで、その年のポストシーズンの優勝球団（**日本一**。
1リーグの世界は CS の優勝）を `PennantChampionship`（`domain/pennant/championship.py`）に保存する（#242。2026-10-24 ユーザー決定）。

- **範囲は締めたシーズンのタイトル受賞者と日本一だけ。** 通算成績・順位・勝敗・タイトルの上位（画面の3人）・球団ごとのポストシーズンの到達段（「CS ファイナルステージ敗退」など）・勝ち上がりは保存しない。実データのタイトルも保存しない（実データの試合は後から入力・修正される）
- **書くのはシーズンを締める処理だけ**で、受賞者はタイトルの画面と同じ集計（`application/pennant_awards.py` の `derive_awards`。`get_league_titles`）で、日本一は締められるかの検査と同じ勝ち上がり（`PostseasonBracketReader.bracket`）で導いてそのまま写す。保存した記録と後から導いた値がずれないのは、**締めたシーズンの試合を書き換えない**から（`tests/integration/test_pennant_awards.py`・`test_pennant_championships.py` が固定する）。これを次で守る:
  - 世界の試合を書くのは日を進める処理だけ。スコアブック・管理画面・明細の再構築（`rebuild_fielding_lines`）は実データの範囲に固定してある（`test_wiring.py`・`test_world_isolation.py`・`test_seed_commands_scope.py` が固定）
  - `DjangoGameRepository` の書き込み（`save` / `add_all` / `prepare_add_all`）は、世界の締めた年（`is_season_closed`）の試合を `AlreadyClosed` で拒む。締める前の年（シーズン終了後のポストシーズンなど）は書ける
  - 締めた年の試合を書き換える経路を足すなら、その年の表彰と日本一を消して同じ関数で導き直す
- **過去の記録は締めた時の規定で確定し、書き換えない。** 部門・規定・記録の書式・ポストシーズンの方式を後から変えても、締めた年の表彰と日本一は導き直さない（記録の表記も受賞時のまま）
- **同じ年を両方から読まない**: 締めた年は記録（表彰・日本一）を読み、終わったが締めていない年（`season.unclosed_completed_year`）だけを導く。球団史が到達段のために締めた年の勝ち上がりを導くときも、日本一の出典は記録だけ（導いた優勝と食い違えば `InvalidPostseason` で止め、どちらかに黙って寄せない）

**この例外は締めたシーズンのタイトル受賞者と日本一に限る。** 締めた年の順位・リーグ優勝・成績・タイトルの上位・ポストシーズンの到達段など、同じ条件（締めた後に変わらない・導くのが遅い）を満たすものも、ユーザーの決定なしに保存しない。

## 不変条件は集約が守る

背番号の一意性（期間が重なる同番号の禁止）、在籍期間の重複禁止などは `Team` 集約が自身で検査する。
ORM に直接 `bulk_create` 等で書き込むコード（データ投入コマンドなど）は、集約の検査を素通りするため自分で同じ検査を行うこと。

## テストと品質のゲート

- **テストは層ごとのディレクトリに置く**: 業務ルールは `tests/domain/`（DB 不要・Django 非依存）、画面の動作・リポジトリの往復・フォーム検証は `tests/integration/`、実ブラウザでの確認だけ `tests/e2e/`。
- **バグを修正したら、同じコミットに再発防止テストを添える**（前例: `tests/integration/test_templates.py`）。
- コミット前に `ruff check .`・`ruff format --check .`・`mypy .` を通す（コンテナ内。WSL からは `make lint`）。ルールの設定は `pyproject.toml` が唯一の出典。**`# noqa` で黙らせる前に指摘のとおり直す**（それでも黙らせるなら理由をコメントに残す）。
- **CI（`.github/workflows/ci.yml`）が PR と main・`epic/` への push で lint・型検査・React のビルド・フルテストを流す。** 直しては確かめる繰り返しは手元で行い、
  push の前に1回だけ手元でフルテストを流す。マージは CI の `test` が通ってから（自動マージは CI が通るまで待つ）。マージの後は main・epic への push で走った CI を確かめる
  （並行した PR は単独で通っても組み合わせで壊れる。#32 と #37）。落ちていたら次の作業より先に直す。
  差分がテストに影響しないパスだけなら、手元のフルテストを省く（CI も `test` の中で ruff だけを流し、ビルドとテストを飛ばす。
  ruff は Markdown の中の Python のコード例も検査するので、ドキュメントだけの変更でも落ちうる。#350）。どのパスが該当するかは `ci.yml` の
  `changes` ジョブの `UNAFFECTED_BY_TESTS` が唯一の出典。手順は `open-pr` スキル。

## モデルと推論の強さ（effort）の使い分け

作業を渡す前に**複雑度**と**難易度**を別々に見積もり、下の表でモデルと effort を選ぶ。

- **複雑度** = 範囲の広さ。触る層・ファイルの数、手順の数、他の機能との絡み。
- **難易度** = 判断の難しさ。前例をなぞれば正解が決まるなら低い。次のどれかに当たれば高い: 集約の不変条件・出典の一元化
  （「同じ事実の出典を2つ作らない」の2つの例外を含む）・`WorldScope` の境界・打席からの逐次再生（自責点など）・既存データを書き換えるマイグレーション・
  性能・原因の分からないバグやフレーキー・要件が固まっていない。**誤りが例外にならず静かな不具合になる作業は1段上げる。**

| 難易度 ＼ 複雑度 | 小（数ファイル・1層） | 大（層をまたぐ・手順が多い） |
| --- | --- | --- |
| 低（コマンドを流して結果を読む・文言・依存の更新） | `haiku` / `low` | `sonnet` / `low` |
| 中（前例のある機能追加・普通のバグ修正） | `sonnet` / `medium` | `opus` で段に分ける → 各段を `sonnet` / `medium` |
| 高（上の条件に当たる） | `opus` / `high` | `feature-designer`（`opus`）で設計 → 段ごとに表を引き直して実装 → `opus` でレビュー |

- **切り替えはサブエージェントに渡すとき**、Agent ツールの `model` と `effort` で指定する（スキルの frontmatter に `model` / `effort` を書くと難易度に関係なく
  同じモデルになり、しかもそのターンの残りにしか効かないので、スキルには書かない）。セッションのモデルと同じ欄の作業や、数回のコマンドで済む作業は渡さずに自分でやる（渡す手間の方が高い）。
- **複雑度が大きい作業は、先に段に分けてから各段の難易度で引き直す。** 大きいまま1本で下のモデルに渡さない。
- 迷ったら1段上を選ぶ。渡した先で思ったより難しいと分かったら、下のモデルのまま決めずに報告させ、上のモデルで渡し直す。
- `xhigh` は難易度が高く、誤るとデータが消えるか戻せない作業だけ。`max` はユーザーが指示したときだけ使う。

## UI・設計方針

- **両立しない操作を同じ画面に並べない。** 片方を無効化して案内文で繕う前に、片方を消せないか考える。消す判断は選択肢としてユーザーに提示する。
- 書き込みの導線（登録フォーム・編集ボタン）は、書き込める人（ビューが `WorkspaceAccess` から渡すフラグが真）にだけ表示する。押しても弾かれるだけの導線を見せない。
- 読み書きが同じ URL に同居する画面は、GET はワークスペースを読める人を通し、POST だけログインと編集権を求める（画面ごと `login_required` にしない）。
- 並べ替えのキーと既定の向きはドメイン層が持つ。不正なソートキーはエラーにせず既定の並びに落とす。

## 既知の罠（踏み直さない）

- **性能**: SQLite の多段 `prefetch_related` は関連1000件超で落ちるか遅くなる。遅さは SQL ではなく Python 側（ORM のモデル生成と値オブジェクトの組み立て）に出る。データ投入後と遅いと言われたときは `manage.py measure_pages` で実測する（詳細は `.claude/rules/performance.md`）。
- **単発スクリプトの `django.test.Client`**: `Client(SERVER_NAME='localhost')` を指定する（既定の `testserver` は `ALLOWED_HOSTS` に無く 400 になる）。検証用に作ったデータは必ず後始末する。
- **JSON API の部分更新**: キーの欠落を「空リスト」と同じ扱いにすると既存データが全消去される。行は位置ではなく識別子で組み立てる。
- **`Team.add_player` などの年の既定は現実の今日**: `add_player(from_year=)`・`promote_player(year=)`・`retire_player(year=)`・`appoint_captain(year=)`・`remove_captain(year=)` は年を省くと `date.today().year` が入る。ペナントの世界の年で書くときは必ず年を渡す。

## 文言・命名

- **ユーザーの目に触れる文言はすべて日本語**で書く: ドメイン例外のメッセージ、`verbose_name`・`help_text`、画面・テンプレートの文言、フォームのエラーメッセージ。
- docstring・コード内コメントも日本語で書く。
- コードの識別子（クラス名・関数名・変数名・URL 名）は英語。

<!-- ブランチ・Issue・PR・セルフレビュー・worktree・epic の規則は docs/rules/git-workflow.md を唯一の出典とする（Antigravity の単一ルール上限 24,000 bytes に収めるため分割し、双方から読み込む） -->

@docs/rules/git-workflow.md

## ドキュメント

- **仕様の一次ドキュメントは Wiki。原稿はリポジトリの `docs/wiki/` が唯一の出典**で、main に入ると
  `.github/workflows/wiki-sync.yml` が GitHub Wiki へ丸ごと反映する。Wiki の画面では編集しない（次の反映で上書きされる）。
- 機能を追加・変更したら `docs/wiki/` の該当ページを**同じコミットで**更新する。README はセットアップと起動の手順だけを持ち、仕様は書かない。
- ページ間のリンクは `[表示名](ページ名)`（拡張子なし）、リポジトリ内のファイルへのリンクは
  `https://github.com/sumika157/baseball-league-manager/blob/main/...` の絶対 URL で書く（Wiki では相対パスがリポジトリを指さない）。
- ページを増やしたら `Home.md` と `_Sidebar.md` の目次にも足す。
