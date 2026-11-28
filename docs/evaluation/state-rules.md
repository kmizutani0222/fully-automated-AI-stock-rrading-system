# 評価状態と営業日カウント

状態は `NOT_STARTED`、`RUNNING`、`SUSPENDED`、`COMPLETED`、`FAILED`。

- `init` はローカルファイルを作る。DBには接続しない。
- `prepare` は候補ファイルだけを書く。同じ読み取り専用スナップショットで、注文、約定、ポジション、現金台帳の内容ハッシュを候補に入れる。
- 正式baselineは、その後のホストinspectがコンテナID、起動時刻、イメージID、restart count、環境、ネットワーク、DB接続先のすべてで一致し、内容ハッシュの再読取が二回とも候補と一致した `commit-baseline` だけで保存する。
- 未約定注文があるprepareは候補を残さない。正式baselineにもできない。prepare後の新規注文、状態変更、約定、ポジション数量、台帳追加、UPDATE、DELETEはcommitを拒否する。
- 正式baselineの保存後は削除も再作成もしない。応答を失ったときは `verify` で保存済みかを見て、保存済みなら再実行しない。
- 候補だけの失敗、または正式baselineが無い状態でcommitがDB変化を検出した失敗は、`discard-candidate` で候補を削除してprepareをやり直せる。一時の接続ファイルも削除する。
- `confirm-start` は、10分以内のホスト証拠がbaselineのコンテナと一致し、PAPER、LIVE無効、`db:5432/asts`、検証済みbaseline、未約定注文なし、内容ハッシュがbaselineと一致し、口座モード `RULE_BASED`、`--at` を米東時間へ変換した日が2026-11-16以降の取引日、その日のその時刻以前の `SUCCEEDED` サイクル、口座と銘柄と戦略の一致、がすべて揃ったときだけ `RUNNING` にする。証拠または台帳が不一致なら `NOT_STARTED` のままである。正式baselineは残す。
- `evaluation_start_at` と `started_at_utc` は、最後のDB読取の `statement_timestamp()` である。同じ読取の `pg_current_snapshot()` を `evaluation_snapshot` に残す。ファイルを保存した時刻は開始時刻にしない。`--at` は `start_requested_at` に残す。32ビットの `xmin` は、保存したスナップショットのエポックへ置いてから比較する。経済データの書き込みが通知用 `SAVEPOINT` の外にあるとき、`xmax` 以上を開始後とする。親XIDと異なると確認できた行、またはその書き順が崩れた場合は未算出にする。
- 正式baselineの保存後に台帳が変わった、またはコンテナが再起動した記録は開始できない。削除して作り直す手順は無く、運用上の承認が必要である。
- 証拠が足りない開始は `NOT_STARTED` のままである。DB名が `asts` でも接続先が未確認なら開始しない。
- 同じ営業日の再登録は拒否する。異常日の `counts: false` は変えない。
- 点検不足だけで危険が無い日は、ファイルを変えずにコマンドを失敗させる。やり直せる。
- HIGHまたはCRITICALを記録した日は `SUSPENDED` になり、番号を付けない。
- 未解決イベントが1件でもある再開は拒否する。
- 番号が1から20まで連続し、未確定日が無く、未解決のHIGHとCRITICALが無いときだけ `COMPLETED` になる。
- 保存は排他ロック、改訂番号、内容ハッシュを使う。改訂が合わない書き込みは失敗する。
- ロックはmacOSのローカルAPFSで確認するPOSIXの `flock` である。NFSでは使わない。

`progress-report` は途中経過を新しいファイル名で書く。正式な `final` ではない。
