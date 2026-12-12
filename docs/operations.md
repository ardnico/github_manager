# 運用ガイド

## 台帳

`python3 -m manager --db 私有DB [共通オプション] サブコマンド` の順で使う。実行環境のローカル時刻を基準にし、再現試験では `--at 2026-12-08T08:50+09:00` と指定する。日時は分精度、UTCオフセット必須。営業時間・休日は対象日の空き枠で表す。絶対パスを推奨。実行中のDBを外部から直接編集しない。

| コマンド | 処理 |
|---|---|
| `import day.json` | 台帳全体を登録。[入力例](../examples/day.json)。初回以降は status の revision を共通オプション `--revision N` に渡す。既存のIDを維持し、初回の baseline は保存する |
| `status` / `history` | 現行入力、確定計画、観測、収集状態と版を確認 / 全変更履歴を確認 |
| `estimate DEV-1 25 30 40 --basis "類似試験3件"` | 共通オプション `--revision N` で指定した版に下限・通常・上限の分数と判断根拠を登録 |
| `observe events.json` | 手動イベントを登録。再取得時にも同じIDを使う |
| `plan` / `approve ID` | 計画案とIDを保存 / 指定した計画案を台帳内で確定。元の版が変わった場合は再計算する |
| `interrupt scenario.json` | 変更後の全入力を渡す。確定計画があればそれを基準に、なければ現在の通常計画を基準に2案を比較。採用する場合は変更後の台帳を import し plan を再実行。予備を開放する場合は共通オプション `--use-reserve` |
| `run` | 共通オプション `--config 設定.json` を指定して差分収集・計画・通知判定・報告を1回実行して保存 |
| `report` | 現在の台帳と観測で下書きを再生成。`--days 5` なら基準日を含む直近5暦日。既定7日。出力は JSON、`--format markdown` または `--format csv` で帳票だけを標準出力へ |

### 入力と計算

- windows は本人の空き枠、reserve はその内側の予備、resources は設備名から利用可能枠への対応。各枠は開始を含み終了を含まない2日時の配列。重複不可。締切は due、努力目標は target、当初計画完了は baseline。各タスクには一意な id、title、完了条件の配列 criteria、経過分数 minutes（下限・通常・上限）を指定する。
- hands は開始からの相対分で本人立会い区間を列挙。省略時は全時間が実働。空配列なら設備の無人実行。resource は作業中に専有する設備1つ。開始固定は start、着手可能時刻は release、先行IDは after。実行中の固定作業は active を true とし、過去の立会いを残工数から外す。waiting は待ちの理由、check は確認時刻。解除や再測定時は必要に応じて予約枠・残作業量も更新する。
- 計画は分単位の前詰め近似。先行作業へ期限を伝播し、着手できる候補から urgent、固定開始、期限余裕、unblocks（後続への影響）、goal（週目標）、target、active、ID の順で配置。フラグは真偽値。各タスクは連続した経過枠に置く。分割したい場合は工程ごとにIDを分ける。配置失敗は今回の候補で収まらないという意味で、全組合せの探索は行わない。上限シナリオで外れる仕事は upper_missed を確認する。
- 計画の時間軸は指定した空き枠に従う。翌日の枠がなければ翌日の完了見込みは未定となる。過去の判断を監査する場合は history の保存済み版を参照する。`--at` は観測の日時を絞るが、タスク定義を過去版に巻き戻す機能は持たない。

## 収集と補正

[設定例](../examples/config.json) の sources に情報源名と定義を記載。manual は手入力専用。パスの基準は実行時のカレントディレクトリ。追加例は次の通り。

```json
{
  "sources": {
    "dev": {"type": "git", "path": "/private/dev"},
    "ops": {"type": "json", "path": "/private/ops-events.json"}
  },
  "template": "# 作業報告 {period}\n{evidence}\n## 判断依頼\n{issues}\n## 次回\n{next}",
  "columns": {"id":"管理番号","title":"工程","baseline":"計画日","forecast":"見込み","delta":"差","actual":"実績","reason":"理由","refs":"証拠"}
}
```

- Git はローカルの HEAD 履歴を初回に走査し、次回から保存済みコミット以後を取得する。件名に `[DEV-1]` のようなIDを付ける。コミットは観測の根拠として記録し、完了条件は個別に確認する。情報源名はリポジトリ・ブランチごとに固定する。
- JSON は [イベント例](../examples/events.json) に従う配列。id、task、at、ref、text は必須。情報源とイベントIDが同じものは改訂として保存し、最新版を集計する。ファイルから消えたイベントも履歴に残る。別経路に同じ実績を二重投入しない。met は満たした条件、reopened は再確認が必要な条件。waiting と check で待機状態を更新し、解除には新しいイベントで waiting に空文字を指定する。
- actual は本人実績分、estimate は当初の通常見積もり分。差異理由 reason のうち interrupt（割り込み）、wait（待ち）、scope（範囲変更）を補正から除外。同じ category の実績が3件以上あれば実績/見積もりの中央値を通常の本人作業の3点見積もりに乗じる。固定立会いの作業は対象外。補正前の見積もりを入力し、二重補正を避ける。予備の参考値は割り込みが記録された日ごとの合計の中央値。実績がない場合は未算定。
- report の current / previous で当期と直前の同日数の記録件数・判明した実働・未記録件数・平均絶対誤差（分）を比較する。CSV 列には例のほか due、remaining、next、check が使える。Markdown のテンプレートは例の4項目を利用できる。根拠の文章は引用データとして扱い、報告前に確認する。

## 定期実行

例は Linux のユーザー crontab。パスを設置先に合わせ、私有ディレクトリは事前に権限0700で用意する。実運用の入力を import してから手動で run の結果を確認する。

```cron
*/30 8-17 * * 1-5 umask 077 && cd /opt/github_manager && /usr/bin/python3 -m manager --db /private/manager.db --config /private/config.json --notify-only run >> /private/manager.jsonl 2>> /private/manager.err
```

ジョブはモデル呼び出し不要。通知は JSONL への追記。読み取り側は notify と sources、plan.actions、changes を確認する。通常の run は毎回出力し、--notify-only は着手順・主要制約・要調整事項・確認期限・完了状態・取得失敗元の変化で出力する。前回の通知判定は通常の run でも更新される。通知履歴と実行結果は history で追跡できる。出力先の管理とローテーションは運用側で行う。

SQLite の書込みトランザクションで同時実行を直列化する。ロック待ち10秒を超えた場合は再実行する。終了コードは0が正常、1が実行失敗、2が部分的な取得失敗または引数エラー。部分失敗時は該当情報源のみ変更を戻し、前回のカーソルと最終成功時刻を保持する。報告の確定前に status で取得状況を確認する。
