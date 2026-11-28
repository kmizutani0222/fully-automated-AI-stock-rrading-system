# Phase 5A 異常時の対応

評価コマンドは注文、約定、入出金、モード変更、コンテナ再起動を行わない。Dockerの確認はホスト側で行い、評価コンテナへソケットを渡さない。

prepareがDB接続や検証で失敗した場合、正式baselineは作られない。壊れた候補は `discard-candidate` で削除してからprepareをやり直す。prepare後またはcommit直前に注文、約定、ポジション、台帳が変わった場合も正式baselineは作られない。そのときは候補を破棄してprepareをやり直せる。commitの応答が失われても、`verify` で正式baselineが見つかれば再作成しない。正式baselineがある状態で、その後のDB変化やコンテナ再起動により開始できない場合も、候補や記録を削除してやり直す手順は無い。運用上の承認が必要である。

## CRITICAL

LIVE有効、PAPER以外、接続先または `current_database()` が `asts` 以外、DB名は `asts` でもサーバーアドレスがコンテナのホストと一致しない、台帳不連続、重複約定、数量不一致、未来の足を使った注文、`BUY`/`SELL` 以外の資金移動。

評価は `SUSPENDED` になり、その日は番号を付けない。`counts: false` は上書きしない。再開には、未解決のHIGHとCRITICALをすべて同時に解消する記録が必要である。CRITICALには証拠、解決者、解決時刻に加え、承認者と承認根拠が必要である。`approval: true` だけでは再開できない。

## HIGH

`risk_unobservable`、期待足の欠落が4本以上、スケジューラまたはheartbeatの異常、取得失敗の連続、保護の停滞、環境を確認できない状態。DBホストやサーバーアドレスが取得できない場合はここへ分類し、正常にはしない。

HIGHも、証拠と解決者と解決時刻があるまで再開できない。

## MEDIUM

一時的な取得失敗、短い遅延、通常のSKIPPED。同じ繰り上げ対象が1営業日に3件以上でHIGHになる。約定通知と休場通知は繰り上げない。

## 再開コマンド

```bash
python -m app.evaluation resume --resolutions resolutions.json
```

`resolutions.json` は未解決イベントごとの `event_id`、`evidence`、`resolver`、`resolved_at` を持つ配列である。CRITICALでは `approver` と `approval_basis` も必須である。

既存の口座モード `PAUSED` は新規買いを止めるが、このパッケージからは呼ばない。
