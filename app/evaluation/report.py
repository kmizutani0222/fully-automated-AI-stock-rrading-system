"""Markdown reports. Rendering does not read or write the trading database."""

from __future__ import annotations

from decimal import Decimal


def _line(label: str, value) -> str:
    shown = "未算出" if value is None else value
    return f"- {label}：{shown}"


def render_daily(record: dict, day: dict) -> str:
    stats = day.get("stats") or {}
    pnl = day.get("pnl") or {}
    findings = day.get("findings") or []
    number = day.get("number")
    return "\n".join(
        [
            "## Phase 5A Daily Report",
            "",
            "### 基本情報",
            _line("評価営業日番号", "未確定" if number is None else number),
            _line("米国営業日", day.get("trading_day")),
            _line("基準SHA", record.get("baseline_sha")),
            _line("評価状態", record.get("state")),
            _line("市場区分", day.get("kind")),
            "",
            "### 稼働状況",
            _line("API", _item(stats, "api_ok")),
            _line("Docker", _item(stats, "docker_ok")),
            _line("Scheduler", _item(stats, "scheduler_ok")),
            _line("Heartbeat", _item(stats, "heartbeat_ok")),
            _line("成功サイクル", stats.get("succeeded_cycles")),
            _line("SKIPPED", stats.get("skipped_cycles")),
            _line("FAILED", stats.get("failed_cycles")),
            "",
            "### 市場データ",
            _line("期待足数", stats.get("expected_bars")),
            _line("取得足数", stats.get("fetched_bars")),
            _line("欠足数", stats.get("missing_bars")),
            _line("遅延足数", stats.get("delayed_bars")),
            _line("データ品質判定", "欠足なし" if not stats.get("missing_bars") else "欠足あり"),
            "",
            "### 取引",
            _line("BUY注文", stats.get("buy_orders")),
            _line("SELL注文", stats.get("sell_orders")),
            _line("約定", stats.get("fills")),
            _line("未約定", stats.get("open_orders")),
            _line("新規ポジション", stats.get("positions_opened")),
            _line("決済ポジション", stats.get("positions_closed")),
            _line("未決済ポジション", stats.get("positions_open")),
            "",
            "### 損益",
            _line("当日実現損益", pnl.get("daily_evaluation_realized")),
            _line("累積実現損益", pnl.get("cumulative_evaluation_realized")),
            _line("当日評価対象外損益", pnl.get("daily_excluded")),
            _line("未算出ポジション数", pnl.get("uncalculated_positions")),
            _line("コスト控除後損益", pnl.get("pnl_after_costs")),
            _line("含み損益", stats.get("unrealized_pnl")),
            _line("USD残高", stats.get("usd_balance")),
            _line("JPY残高", stats.get("jpy_balance")),
            "",
            "### 安全性",
            _line("PAPER確認", _item(stats, "trading_mode_paper")),
            _line("LIVE無効確認", _item(stats, "live_trading_disabled")),
            _line("DB接続先", _database(stats)),
            _line("台帳整合性", _ledger(stats)),
            _line("注文冪等性", "未確認" if stats.get("duplicate_orders") is None else ("重複なし" if stats.get("duplicate_orders") == 0 else f"重複 {stats.get('duplicate_orders')} 件")),
            _line("ポジション保護", _protection(stats)),
            _line("異常通知", "なし" if not findings else ", ".join(findings)),
            "",
            "### 総合判定",
            f"- `{day.get('verdict')}`",
            "",
            "### コメント",
            day.get("comment") or _comment(day),
            "",
        ]
    )


def render_progress(record: dict) -> str:
    body = _summary(record)
    return "\n".join(["# Phase 5A 途中経過", "", "この文書は正式な最終評価ではありません。", "", *body])


def render_final(record: dict) -> str:
    return "\n".join(["# Phase 5A 20営業日 総合評価", "", *_summary(record)])


def _summary(record: dict) -> list[str]:
    qualified = [day for day in record.get("days") or [] if day.get("counts")]
    latest = qualified[-1]["pnl"] if qualified and qualified[-1].get("pnl") else {}
    succeeded = sum(int((day.get("stats") or {}).get("succeeded_cycles") or 0) for day in qualified)
    failed = sum(int((day.get("stats") or {}).get("failed_cycles") or 0) for day in qualified)
    skipped = sum(int((day.get("stats") or {}).get("skipped_cycles") or 0) for day in qualified)
    cycles = succeeded + skipped + failed
    expected = sum(int((day.get("stats") or {}).get("expected_bars") or 0) for day in qualified)
    missing = sum(int((day.get("stats") or {}).get("missing_bars") or 0) for day in qualified)
    closed = sum(int((day.get("stats") or {}).get("positions_closed") or 0) for day in qualified)
    sample = "統計的に十分な件数です。" if closed >= 30 else "決済件数が30件未満です。統計的に十分な評価ではありません。勝率や利益率で戦略の優劣は断定しません。"
    return [
        f"- 評価状態：{record.get('state')}",
        f"- 確定営業日：{len(qualified)} / 20",
        f"- 基準SHA：{record.get('baseline_sha')}",
        "",
        "## システム品質",
        _line("正常サイクル率", None if cycles == 0 else f"{succeeded / cycles:.4f}"),
        _line("FAILEDサイクル数", failed),
        _line("データ欠足率", None if expected == 0 else f"{missing / expected:.4f}"),
        "",
        "## 損益",
        _line("累積実現損益", latest.get("cumulative_evaluation_realized")),
        _line("コスト控除後損益", latest.get("pnl_after_costs")),
        _line("含み損益", None),
        "",
        "## コスト",
        "- スプレッドとスリッページは約定価格に含まれます。手数料は実現損益に一度だけ含まれ、初期設定では0です。これらの別列は再控除しません。税金項目はありません。",
        "",
        "## 判定の限界",
        f"- {sample}",
        "- 開始前ポジションの時価が無い損益は未算出です。推測した含み損益は入れていません。",
        "",
    ]


def _item(stats: dict, name: str) -> str:
    item = ((stats.get("checklist") or {}).get(name))
    if not isinstance(item, dict) or type(item.get("value")) is not bool:
        return "未確認"
    if item.get("source") not in {"AUTOMATED", "COMMAND_OUTPUT"}:
        return "未確認"
    return "正常" if item["value"] is True else "異常"


def _database(stats: dict) -> str:
    if stats.get("database_host_mismatch") is True:
        return "不一致"
    if stats.get("database_host_verified") is not True or stats.get("current_database") != "asts":
        return "未確認"
    return "asts"


def _ledger(stats: dict) -> str:
    if stats.get("ledger_observed") is not True:
        return "未確認"
    breaks = stats.get("ledger_breaks")
    if breaks == 0:
        return "一致"
    return f"不整合 {breaks} 件"


def _protection(stats: dict) -> str:
    if stats.get("protective_observed") is not True:
        return "未確認"
    if stats.get("protective_stuck"):
        return "要確認"
    return "未約定保護の停滞なし"


def _check(value) -> str:
    if value is True:
        return "正常"
    if value is False:
        return "異常"
    return "未確認"


def _comment(day: dict) -> str:
    if day.get("counts"):
        return "この営業日は評価日数に加算しました。翌営業日はheartbeat、欠足、台帳連続性、PAPER設定を確認します。"
    if day.get("suspend"):
        return "この営業日は評価日数に加算していません。原因の解消と、CRITICALの場合は明示的な承認まで再開しません。ポジションと設定は変更していません。"
    return "観測が揃っていないため、この営業日は評価日数に加算していません。過去の記録は正常日へ書き換えません。"


def format_decimal(value: Decimal | None) -> str:
    if value is None:
        return "未算出"
    return format(value, "f")
