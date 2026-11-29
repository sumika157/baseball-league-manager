# Antigravity 向けプロジェクトガイド

このリポジトリの規則・スキル・サブエージェントは **Claude Code と単一出典で共有**している。
ここには Antigravity 固有の読み込み構成・用語の読み替え・実行環境上の注意点だけを書く。

## 規則・スキル・サブエージェントの出典

| 種別 | 唯一の出典 | Antigravity での読み込み |
| --- | --- | --- |
| プロジェクト規則 | [CLAUDE.md](CLAUDE.md) | `.agents/rules/project-rules.md`（`always_on`） |
| ブランチ・Issue・PR 規則 | [docs/rules/git-workflow.md](docs/rules/git-workflow.md) | `.agents/rules/git-workflow.md`（`always_on`） |
| パス別規則（6件） | `.claude/rules/*.md` | `.agents/rules/*.md`（`trigger: glob` で参照） |
| スキル（10件） | `.claude/skills/*/SKILL.md` | `.agents/skills.json` から直接読み込み |
| サブエージェント（3件） | `.claude/agents/*.md` | `.agents/plugins/project-agents/agents/*.md`（frontmatter を変換済み） |

- Antigravity の単一ルールファイル上限は **24,000 bytes**（`@[...](...)` 展開後）。`CLAUDE.md` を更新するときは 24,000 bytes 未満に収めること（超えそうなら `docs/rules/` へ分割し、`.agents/rules/` に `always_on` ラッパーを足す）。
- `.claude/agents/*.md` の本文を変更したら、`.agents/plugins/project-agents/agents/*.md` の対応する本文も合わせて更新する。

## Claude Code 用語からの読み替え

`CLAUDE.md` や `.claude/skills/` 内に書かれた Claude Code 固有の用語は、Antigravity では次のように読み替える。

| `CLAUDE.md`・スキル内の表記 | Antigravity での対応 |
| --- | --- |
| `Bash` / `PowerShell` ツール | `run_command`（Windows では常に PowerShell セッション。Git Bash の MSYS パス変換罠は起きないため `MSYS_NO_PATHCONV=1` は不要） |
| `Read` / `Edit` / `Write` | `read_file` / `edit_file` / `write_file` |
| `Agent` ツールの `model` / `effort`（`haiku`・`sonnet`・`opus` の表） | `invoke_subagent` の `Model`（低: `flash_lite` / `flash`、中: `inherit` / `flash`、高: `pro` / `inherit`） |
| `/code-review` | `git diff` による差分レビュー＋ `ddd-boundary-reviewer` サブエージェント |
| スクラッチパッド | `<appDataDir>/brain/<conversation-id>/scratch/`（リポジトリ内に一時ファイルを置かない） |
| PR 本文末尾の帰属行 | Antigravity で作成した PR は `Generated with Antigravity` とする |

## Antigravity サンドボックス実行時の注意

このリポジトリの実体は WSL2 内（Windows からは `U:\home\sumika\work\develop\my_django_project` → `//wsl.localhost/Ubuntu/...`）にある。
`run_command` は既定でサンドボックス内で実行されるが、以下の操作はサンドボックス境界により失敗する（まず通常実行し、権限・接続・ファイルシステムエラーが出た単一コマンドだけ `BypassSandbox: true` で再実行する）。

- **`docker` / `docker compose`**: `~/.docker/config.json` へのアクセスや Docker デーモン接続で `Access is denied` になる。
- **`gh`**: `AppData\Roaming\GitHub CLI\config.yml` の読み込みや GitHub API 通信で `Access is denied` になる。
- **`wsl`**: WSL2 プロセス起動のためホスト側実行が必要。
- **`U:\` 上の `git` 書き込み操作**（`worktree add/remove`・`commit`・`push`・`fetch` 等）: `//wsl.localhost/...` への reflog 追記がサンドボックス内で `Function not implemented` になる。

## worktree の共用

並行作業の worktree は既存の **`.claude/worktrees/<名前>`** をそのまま共用する（`Makefile`・`.gitignore`・`scripts/cleanup.ps1`・`myapp/tests/integration/test_makefile.py` がこのパスを前提にしているため、別ディレクトリを作らない）。
