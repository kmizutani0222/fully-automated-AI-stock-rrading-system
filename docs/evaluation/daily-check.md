# Phase 5A 日次点検

米国取引日の終了後、最後の5分足が揃ってから実行する。評価状態が `RUNNING` でない日は記録しない。未確認のままでは営業日番号を付けない。

1. 稼働中コンテナは再起動しない。ホスト側で `python -m app.evaluation.host` が、稼働中のComposeサービス `app` を1件に特定し、running、`TRADING_MODE=PAPER`、`LIVE_TRADING_ENABLED=false`、DBホスト `db`、ポート `5432`、DB名 `asts`、DBサービスと同じネットワークを確認する。証拠が古い、複数コンテナ、ホスト未確認の日は確定しない。評価コンテナへDockerソケットは渡さない。
2. ホストで次を実行し、標準出力と終了コードを点検ファイルへ入れる。確認時刻はタイムゾーン付きで、その営業日の米東時間の日付と一致させる。6時間より古い出力は未確認になる。

```bash
curl -sS --max-time 10 -w '\n%{http_code}' http://127.0.0.1:8088/health
echo "exit:$?"
```

`checklist.json` の `api_ok` は次の形にする。`value` はコマンド結果と一致していなければならない。終了コードが0でない、HTTPが200でない、`status` または `database` が `ok` でない、`trading_mode` が `PAPER` でない、`live_trading_enabled` が false でない場合は、`value` を true にしてはならない。認証失敗や応答異常もこの条件を満たさない。

```json
{
  "api_ok": {
    "value": true,
    "source": "COMMAND_OUTPUT",
    "checked_at": "2026-11-16T21:10:00+00:00",
    "command": "curl -sS --max-time 10 -w '\\n%{http_code}' http://127.0.0.1:8088/health",
    "exit_code": 0,
    "output": "{\"status\":\"ok\",\"database\":\"ok\",\"trading_mode\":\"PAPER\",\"live_trading_enabled\":false,\"trading_enabled\":false}\n200"
  }
}
```

3. その他の必須項目はDBとコンテナから `AUTOMATED` として埋める。運用者の宣言だけでは確定しない。台帳を読んでいない日は「一致」と出さない。保護注文の件数を読んでいない日は「停滞なし」と出さない。DBホスト未確認は「未確認」、ホスト不一致は「不一致」と出す。
4. 日次記録は、ホスト側スクリプトが一回限りのコンテナを既存ネットワークへ接続して実行する。`docker compose run` と、稼働中appコンテナの再起動は使わない。entrypointはPythonへ置き換え、マイグレーションを走らせない。接続文字列はモード600の一時ファイルから `--env-file` で渡し、コマンド行と標準出力には出さない。一時ファイルは終了時に削除する。

点検が不正、または安全上の中断理由が無い未確認の場合、コマンドは失敗し、評価ファイルは変えない。

ファイルロックはPOSIXの `flock` である。対象はmacOSのローカルAPFSで、NFSでは使わない。同時実行で保存が競合した場合は失敗するので、読み直してから再実行する。
