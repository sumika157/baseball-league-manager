---
name: worktree
description: 並行作業のために git worktree を作り、その中のコードを検査・テストし、終わったら片付ける。ブランチを切るときに他の worktree がある・ユーザーが並行作業だと言った・未コミットの無関係な変更があるとき、または「worktree で作業して」「worktree を消して」と頼まれたときに使う。
---

worktree での作業手順。**worktree を使う条件は `docs/rules/git-workflow.md`「並行作業は2本まで、分けるときは worktree」が出典**で、
ここには Claude Code から実際に叩くコマンドと、この構成の罠とその理由を書く。以下、`<名前>` は `.claude/worktrees/` の下のディレクトリ名、
`<ブランチ>` はブランチ名。

## この構成の罠（どれもエラーにならないか、原因が分かりにくい形で出る）

- **`make` と `docker compose` は main の作業ツリーから実行し、対象の worktree を明示する。** バインドマウントが `.:/app` なので
  worktree も同じコンテナから見えるが、`-w` を省くと main のコードを検査・テストして「通ったのに直っていない」形になる。
  `make ... WT=<名前>` はユーザーの WSL ターミナル用で、**`make` は Windows 側に無い**。Claude Code からは手順2の `docker compose exec -w` を直接叩く。
- **worktree の中で `docker compose` を叩かない。** worktree 側の `docker-compose.yml` と、gitignore で存在しない `.env` を読み、
  別プロジェクト＝別コンテナを作りにいって失敗する。
- **worktree を作ったら `safe.directory` に登録する。** `//wsl.localhost/...` は所有者チェックに引っかかり、登録前は worktree 内で git が
  一切動かない（`fatal: detected dubious ownership`）。worktree ごとに1行必要で、末尾 `/*` のグロブは `%(prefix)///` と併用すると効かない。

## 1. 作る

ブランチは `issue-plan` スキルの手順4（`gh issue develop`）でリモートに作ってある前提。main の作業ツリーで（Bash から）:

```bash
cd "U:/home/sumika/work/develop/my_django_project"
git log --oneline origin/main..main     # 何か出たらユーザーに push を促す（先行分が抜けたブランチになる）
git fetch origin <ブランチ>
git worktree add -b <ブランチ> .claude/worktrees/<名前> origin/<ブランチ>
git config --global --add safe.directory '%(prefix)///wsl.localhost/Ubuntu/home/sumika/work/develop/my_django_project/.claude/worktrees/<名前>'
git -C .claude/worktrees/<名前> status -sb   # dubious ownership が出なければよい
```

- `EnterWorktree` ツールは使えない。cwd は main の作業ツリーに置いたまま、Read / Edit / Write には
  `U:\home\sumika\work\develop\my_django_project\.claude\worktrees\<名前>\...` の絶対パスを渡す。
- **main の作業ツリーのファイルを編集しない。** パスの打ち間違いで main 側を直すと、別セッションの作業に混ざる。
  編集したら `git -C .claude/worktrees/<名前> status --short` に出ることを確かめる。

## 2. 中で検査・テストする

コンテナは main の作業ツリーから叩き、**`-w` で worktree を指す**（省くと main のコードを検査して「通ったのに直っていない」になる）。
`-e` の3つは Makefile の `CACHE_ENV` と同じ（省くと root 所有のキャッシュが worktree に残り、片付けで消せなくなる）。

PowerShell から（パス変換が起きないのでこちらを使う）:

```powershell
$wt = "/app/.claude/worktrees/<名前>"; $ce = @("-e","PYTHONPYCACHEPREFIX=/tmp/pycache","-e","RUFF_CACHE_DIR=/tmp/ruff-cache","-e","MYPY_CACHE_DIR=/tmp/mypy-cache")
docker compose exec -w $wt @ce web sh -c "ruff check . && ruff format --check . && mypy ."            # lint（コミット前に必須）
docker compose exec -w $wt @ce web python manage.py test myapp.tests.domain myapp.tests.integration --parallel 4   # フルスイート（1/2）
docker compose exec -w $wt @ce web python manage.py test myapp.tests.e2e                             # フルスイート（2/2。先に frontend-build）
docker compose exec -w $wt @ce -e DJANGO_SETTINGS_MODULE= web python -m unittest discover -s myapp/tests/domain -t .   # domain だけ
```

- Bash ツールから叩くときは先頭に `MSYS_NO_PATHCONV=1` を付ける（無いと `-w /app/...` が Windows パスに化けて
  `Cwd must be an absolute path` で失敗する）。
- 個別のテストの指定や結果の読み方は `run-tests` スキル。
- 対象を取り違えていないかは、テストの出力からは分からない。迷ったら `docker compose exec -w $wt web pwd` で
  `/app/.claude/worktrees/<名前>` が出ることを確かめる（コンテナに git は入っていない）。

### e2e・TypeScript の型検査の前に

gitignore された `node_modules`・`dist` は worktree に無い。ビルドはコンテナを新しく作る操作なので **WSL 側から**:

```powershell
wsl -e bash -c "cd /home/sumika/work/develop/my_django_project && make frontend-build WT=<名前>"
wsl -e bash -c "cd /home/sumika/work/develop/my_django_project && make frontend-check WT=<名前>"   # tsc
```

`db.sqlite3` はテストが作るので integration までは不要。

### ブラウザで見たいとき

`runserver`（localhost:8000）が配信するのは main の作業ツリー。worktree の変更は、8001〜8009 番のプレビューで見る
（使い方と DB・ログインの扱いは Wiki「開発環境」の「worktree の画面を見る」）。Claude Code からは:

```powershell
docker compose exec -T -w $wt web python /app/scripts/preview.py start   # URL が出る。先に frontend-build
docker compose exec -T -w $wt web python /app/scripts/preview.py stop
```

画面を変える PR では、プレビューの URL を PR 本文の「確認したこと」に書き、ユーザーが触って確かめられるようにする。

## 3. git 操作

worktree の中の git は Windows 側（Claude Code）から行う（worktree の `.git` に Windows のパスが入るため、WSL のターミナルでは動かない）。

```bash
git -C .claude/worktrees/<名前> add -A
git -C .claude/worktrees/<名前> commit -F <メッセージのファイル>
```

コミットメッセージは複数行になるのでファイルに書いて `-F` で渡す（Bash で PowerShell の here-string を使わない）。
push と PR は `open-pr` スキル。

## 4. 片付ける

PR がマージされたら（`gh pr view <番号> --json state` が `MERGED`）片付ける。マージ前に消さない。

プレビューを立てていたら先に止める（`preview.py stop`。動いたままだと消した後もポートを握り続ける）。

```bash
git -C .claude/worktrees/<名前> status --short   # 何も出ないこと。出たら消す前にユーザーに確かめる
git worktree remove .claude/worktrees/<名前>
git branch -D <ブランチ>                          # スカッシュマージなので -d では消えない
```

- **`Directory not empty` で失敗したら**、コンテナ（root）が作った生成物が残っている。WSL の `sudo` はパスワードを
  要求するので、コンテナ経由で消してからやり直す:
  ```powershell
  docker compose exec web sh -c "cd /app/.claude/worktrees/<名前> && rm -rf db.sqlite3 .mypy_cache .ruff_cache && find . -name __pycache__ -type d -prune -exec rm -rf {} +"
  ```
- `git worktree remove --force` は中途半端に成功することがある（追跡ファイルだけ消えて登録が残る）。使ったら
  `git worktree list` と `ls .claude/worktrees/` で残骸が無いことを確かめ、登録だけ残っていたら `git worktree prune`。
- **他のセッションの worktree は消さない。** `git worktree list` には並行中の作業も並ぶ。自分が作ったものだけを片付ける。
- 片付け忘れは、タスクスケジューラが1時間ごとに走らせる `scripts/cleanup.ps1` が拾う（PR がマージ済みかクローズ済みで、
  HEAD が PR の先端と一致し、未コミットの変更が無いものだけを消す。`safe.directory` の登録も外す。条件は Wiki「開発環境」）。
  そのため**マージ済みの worktree は、手で消さなくても1時間以内に消えうる。** マージ後に続きをやるなら、
  その worktree を使い回さず新しいブランチと worktree を切る（マージ済みのブランチに積んで push しても
  main には届かず、エラーにもならない）。何が消えたかは `%LOCALAPPDATA%\baseball-cleanup\cleanup.log`。
