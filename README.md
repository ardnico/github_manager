# github_manager — Personal Manager v0.5.2

開発・保守を並行する個人向けのタスク管理キット。Python CLI が予定と実績を SQLite に記録し、本人の空き枠、無人実行、設備、依存関係を考慮して計画を作る。Copilot / Codex の `personal-manager` が、着手順の理由、割り込みへの対応、調整依頼、週報の文案をまとめる。

v0.5.2ではDBスキーマ2を使う。スキーマ1のDBは初回アクセスで移行する。旧版へ戻す可能性がある場合は旧DBを保存し、試行はコピーか新規DBで行う。収集先の許可範囲、観測本文の扱い、通知の再送は[運用ガイド](docs/operations.md)を参照。

旧版の未承認案は使えない。移行後は状態を確認し、再度 plan を実行する。外部の参照先は既定で照合IDに置き換える。過去の通知を再送するときはその帳票を省き、`report_withheld` で明示する。現在の帳票には実行時に読み込んだ公開設定を適用する。

## 5分で試す

Python 3.11 以上、標準ライブラリのみ。Git 履歴の収集には Git が必要。以下は Linux / macOS でリポジトリのルートから実行する。架空の火曜日を再現するため日時を固定している。通常運用では `--at` を省略する。

```sh
git clone https://github.com/ardnico/github_manager.git
cd github_manager
umask 077
demo_dir=$(mktemp -d)
db="$demo_dir/manager.sqlite3"
morning=2026-12-08T08:50+09:00
evening=2026-12-08T16:30+09:00
python3 -m manager --db "$db" --at "$morning" import examples/day.json
python3 -m manager --db "$db" --at "$morning" plan
python3 -m manager --db "$db" --at "$morning" interrupt examples/interrupt.json
python3 -m manager --db "$db" --at "$evening" --config examples/config.json run
python3 -m manager --db "$db" --at "$evening" --format markdown report
python3 -m manager --db "$db" --at "$evening" --config examples/config.json --format csv report > "$demo_dir/schedule.csv"
```

朝の計画は利用可能180分、本人実働150分、予備30分。割り込み試算は立会い追加を朝の時点に戻って比較する。予備を守る `protect` では DEV-3 が当日枠から外れ、予備を使う `consume` では16時に移る。夕方の収集で保守と試験準備の完了条件が揃い、実機試験は C の回答待ちになる。前日や翌日も割り当てる場合はその日の空き枠を入力に含める。

## Agentを使う

VS Code でこのリポジトリを開き、Copilot Chat で [personal-manager](.github/agents/personal-manager.agent.md) を選ぶ。Codex ではリポジトリのルートから「personal-manager として」と指定する。読み取り・検索・コマンド実行に対応するホストを想定。CLI は単独でも利用可能。実行権限を持たない環境では JSON の結果を渡して対話できる。

```text
personal-managerとして、指定した私有DBのstatusを確認し、planを作成して。
最初に着手する理由、上限見積もりで間に合わないもの、次の判断時刻を教えて。
DBは <絶対パス>。計画は提案まで。
```

対話のみの試行には [入力テンプレート](templates/manager-input.md) と [架空のケース](examples/pilot.md) を使える。実際の台帳と認証情報は公開リポジトリ外の私有ディレクトリで管理する。業務資料は利用を認められたホスト・モデルに限定する。

## 運用と開発

- [CLI・入力仕様・cronによる定期収集](docs/operations.md)
- [開発計画と実装範囲](docs/development-plan.md)
- [受入評価](docs/evaluation.md)

`python3 -m unittest discover -s tests -v` で単体・CLI結合試験を実行する。Copilot / Codex の各製品での選択・権限と、実業務の5営業日試行は利用先での確認項目。定期実行の出力はローカルの JSON、週報は Markdown、工程表は CSV。共有・提出の判断は利用者が行う。
