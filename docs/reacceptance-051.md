# Codexへの依頼：Personal Manager v0.5.1 独立再受入

検証サーバで下記を実施し、日本語で報告してください。対象SHAは依頼文で指定された値。ダウンロードした90件版の証拠ZIP（修正前80 PASS、7 FAIL、3 BLOCKED）を使用します。

1. ardnico/github_manager の origin/main を取得し、指定SHAの別の detached worktree を用意。HEAD・作業状態・Python/SQLite/Git/OS/TZ・ハッシュを記録。不一致なら対象試験をBLOCKEDとする。配置済みの旧パッチを重ねない。元のツリー、ZIP、実データは変更せず、非root、一時DB、架空入力、私有ディレクトリのみを使う。製品変更・push・常設ジョブ・外部書込み・実通知は禁止。
2. READMEデモと python3 -m unittest discover -s tests -v を実行。前回ZIPのスクリプトは内容と実行先を確認してから隔離環境で使う。元の replay.py は旧候補の再現専用。まず旧候補で40件中同じ7件が失敗するか見る。終了0は旧結果との一致であり新版の合格ではない。
3. 新しい試験用ルートに work/CONTROL-1/work/source としてZIP内の baseline、work/TEST-2/work/source として指定SHAの製品を配置。evidence/{scripts,logs,outputs,scenarios} を用意し、scripts の planning.py、independent.py、reliability.py、week.py のコピーを実行。reliability.py の停止位置は元の core.py 27/90/91 と __main__.py 167/171/175 に相当する現行のスキーマ版設定直前、出力直前、flush直後、execute直前、deliver直前、db.close直前へ合わせる。行番号は現物で確認し、SIGSTOP成立を記録。期待値は変えない。試験側の差分を保存。各 scenarios/*.json のID・statusで判定する。
4. R05-3 旧案拒否と確定状態保持、R03-04 稼働中設備と残立会いの保護、R03-05 全18条件の配置と制約、R06-05 1024バイト途中行からの完全な元ID再読込、R06-08 設備・立会い変更通知、R07-4 同一配列で改訂ゼロと承認成功、SEC-01 共有経路から外部ref除外を必須とする。追加で旧版の未配信通知再送、別情報源の同じref、許可外の完了根拠、同時実行、期限超過中の占有も確認する。
5. week.py のW-05原本は外部ref原文を期待する。原本結果を残した上で、既定出力のMarkdownとCSVで原文がなく対応する照合IDが存在することを確認。照合IDは obs- と、[情報源名, イベントID] を Python json.dumps(ensure_ascii=False) でUTF-8化したSHA-256の先頭20桁。別途、合成の公開可能なrefのみ public_refs の worklog 配列で許可し、金曜のreport全形式にその設定を渡して元の照合を実施。日付・完了・工数・翌週案の判定は維持。双方成功を必要とする。
6. 別の試験ルートで work/source に指定SHAのGit作業ツリー、evidence/scenarios に scripts/TEST-2 の acceptance.py と workweek.py を置き、evidence/{logs,reports,schedules} を用意し27件+S01を再実行。前回の残りの操作試験、Agent会話、性能、運用確認も再実施。Copilot CLI、VS Code、実際の表計算クライアントが使えなければBLOCKEDとする。
7. 旧90件とのID対応、追加試験、原本と変更後の差、対象SHA、コマンド・終了値・ログ・再現方法をREPORT.mdとevidence.zipにまとめる。機密値は除外しZIPの整合性とSHA-256を確認。未実行をPASSにしない。7件の未解消、重大退行、情報漏れ、通知消失、制約違反ならNO-GO。重要経路未確認ならGO不可。Codex限定の試験運用可否と正式運用可否を分けて報告する。
