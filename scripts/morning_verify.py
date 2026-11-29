#!/usr/bin/env python3
"""
前日 verify 自動実行スクリプト
===============================
朝のスケジュールタスクから呼ばれ、前日（または指定日）の
全予測対象会場の結果を取得して verify を実行する。

処理フロー:
  1. 対象日の data/logs/{date}/ を検索し、予測済み JCD を列挙
  2. 並列リクエストで boatrace.jp から全レース結果を取得
  3. results_csv/{date}.csv に追記（--replace で既存行を置換）
  4. 各 JCD について verify.py を実行
  5. verify_history.json / verify_log.html を更新

使い方:
  # 昨日分（デフォルト）
  python3 scripts/morning_verify.py

  # 日付を指定
  python3 scripts/morning_verify.py --date 20260323

  # 結果CSV取得のみ（verify実行しない）
  python3 scripts/morning_verify.py --fetch-only

  # verify実行のみ（結果CSVは既存を使う）
  python3 scripts/morning_verify.py --verify-only
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import json
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_DIR     = Path(__file__).parent.parent
DATA_DIR     = BASE_DIR / "data"
LOG_DIR      = DATA_DIR / "logs"
CSV_DIR      = DATA_DIR / "results_csv"
SCRIPTS_DIR  = BASE_DIR / "scripts"
PENDING_FILE = DATA_DIR / "pending_tasks.json"

# fetch_results_official のユーティリティを再利用
sys.path.insert(0, str(SCRIPTS_DIR))
from fetch_results_official import (
    parse_result_page,
    write_day_csv,
    JCD_TO_VENUE,
    RACERESULT_URL,
    RESULTLIST_URL,
    CSV_HEADER as OFFICIAL_CSV_HEADER,
)
from fetch_results import fetch_text as fetch_lzh_text, parse_text as parse_lzh_text

VENUE_TO_JCD = {v: k for k, v in JCD_TO_VENUE.items()}

MAX_WORKERS  = 8    # 並列リクエスト数
REQ_TIMEOUT  = 30   # 1リクエストあたりのタイムアウト（秒）


def yesterday() -> str:
    return (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y%m%d")


def cleanup_old_pending_tasks() -> None:
    """pending_tasks.json から前日以前の積み残しを削除する。

    morning 定期タスクの先頭で呼ばれる。本日以降の date を持つタスクだけを残し、
    それ以前のタスクは deadline 有無にかかわらず一律で破棄する。
    """
    if not PENDING_FILE.exists():
        return
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            tasks = json.load(f)
    except Exception as e:
        print(f"  [WARN] pending_tasks.json 読込失敗: {e}")
        return

    today_str = datetime.date.today().strftime("%Y%m%d")
    keep, dropped = [], []
    for t in tasks:
        d = str(t.get("date", ""))
        if d and d < today_str:
            dropped.append(t.get("id", "?"))
        else:
            keep.append(t)

    if not dropped:
        print(f"  積み残しクリーンアップ: 削除対象なし（残 {len(keep)}件）")
        return

    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(keep, f, ensure_ascii=False, indent=2)

    # output/pending_tasks.md も同時更新（run_pending の _update_md を再利用）
    try:
        sys.path.insert(0, str(SCRIPTS_DIR))
        import run_pending as rp_mod
        rp_mod._update_md(keep)
    except Exception as e:
        print(f"  [WARN] pending_tasks.md 更新失敗: {e}")

    print(f"  積み残しクリーンアップ: {len(dropped)}件削除 / 残 {len(keep)}件")
    for tid in dropped[:10]:
        print(f"    - {tid}")
    if len(dropped) > 10:
        print(f"    ... 他 {len(dropped) - 10}件")


def publish_review_to_wordpress(jcd: str, date_str: str) -> None:
    """verify 完了後に review_summary 入り payload を WordPress へ再送信する。

    WP_SYNC_URL / WP_SYNC_TOKEN が未設定ならスキップ。送信失敗は警告扱いで verify 結果には影響させない。
    run_pending.py の同名ヘルパーと同じ挙動。
    """
    sync_url = os.getenv("WP_SYNC_URL", "")
    token    = os.getenv("WP_SYNC_TOKEN", "")
    if not sync_url or not token:
        print("  [WP] WP_SYNC_URL / WP_SYNC_TOKEN 未設定 → WordPress 再送信スキップ")
        return
    try:
        import importlib
        sys.path.insert(0, str(SCRIPTS_DIR))
        import publish_wordpress as pw_mod
        importlib.reload(pw_mod)
        timeout  = float(os.getenv("WP_SYNC_TIMEOUT", "10"))
        payload  = pw_mod.build_request_payload(jcd, date_str)
        pw_mod.write_payload_file(jcd, date_str, payload)
        response = pw_mod.publish_payload(payload, sync_url, token, timeout)
        post_id  = response.get("id", "?")
        print(f"  [WP] 振り返り反映完了 jcd={jcd} (post_id={post_id})")
    except Exception as e:
        print(f"  [WP] WordPress 再送信失敗 jcd={jcd}（verify 結果は保存済み）: {e}")


def find_predicted_jcds(date_str: str) -> list[str]:
    """data/logs/{date}/ の pred.json から予測済み JCD を返す"""
    day_dir = LOG_DIR / date_str
    if not day_dir.exists():
        return []
    jcds = sorted({f.name.split("_")[0] for f in day_dir.glob("*_pred.json")})
    return jcds


def fetch_via_lzh(date_str: str, jcds: list[str]) -> dict[str, list]:
    """公式LZH（mbrace.or.jp）から date_str 当日の全会場結果を一括取得し、
    予測対象 jcds に絞った {jcd: [rows]} を返す。

    LZH が未公開 / 解凍失敗 / 当該会場がアーカイブに含まれない 場合は、
    その jcd は結果dict に含まれない（呼び出し側で HTML フォールバック）。

    LZHの row には公式HTMLスキーマ外の列が含まれる場合があるため、
    write_day_csv に渡せるよう OFFICIAL_CSV_HEADER の列に絞って返す。
    """
    text = fetch_lzh_text(date_str)
    if not text:
        return {}

    try:
        records = parse_lzh_text(text, date_str)
    except Exception as e:
        print(f"  [WARN] LZH パース失敗: {e}")
        return {}

    target = set(jcds)
    grouped: dict[str, list] = {}
    for rec in records:
        jcd = VENUE_TO_JCD.get(rec.get("venue_name", ""))
        if not jcd or jcd not in target:
            continue
        slim = {k: rec.get(k, "") for k in OFFICIAL_CSV_HEADER}
        grouped.setdefault(jcd, []).append(slim)
    return grouped


def fetch_race_result(session: requests.Session, jcd: str, race_no: int, date_str: str):
    url = RACERESULT_URL.format(date=date_str, jcd=jcd, rno=race_no)
    r = session.get(url, timeout=REQ_TIMEOUT)
    rows = parse_result_page(r.text, date_str, jcd, race_no)
    return jcd, race_no, rows


def fetch_results_parallel(date_str: str, jcds: list[str]) -> dict[str, list]:
    """全 JCD × 全レースを並列取得。{jcd: [rows]} を返す"""
    session = requests.Session()

    # タスクリストを構築（全 JCD × R1〜R12）
    tasks = [(jcd, rno) for jcd in jcds for rno in range(1, 13)]
    print(f"  {len(tasks)} リクエストを並列取得（workers={MAX_WORKERS}）")

    all_rows: dict[str, list] = {jcd: [] for jcd in jcds}
    done = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {
            ex.submit(fetch_race_result, session, jcd, rno, date_str): (jcd, rno)
            for jcd, rno in tasks
        }
        for fut in as_completed(futures):
            jcd, rno = futures[fut]
            try:
                _, _, rows = fut.result()
                all_rows[jcd].extend(rows)
                done += 1
                venue = JCD_TO_VENUE.get(jcd, jcd)
                if rows:
                    print(f"    [{done:2d}/{len(tasks)}] {venue}(JCD:{jcd}) R{rno:2d} → {len(rows)}行")
                else:
                    print(f"    [{done:2d}/{len(tasks)}] {venue}(JCD:{jcd}) R{rno:2d} → データなし")
            except Exception as e:
                done += 1
                print(f"    [{done:2d}/{len(tasks)}] JCD:{jcd} R{rno} → エラー: {e}")

    return all_rows


def save_results_csv(date_str: str, all_rows: dict[str, list]) -> list[str]:
    """結果を CSV に保存。成功した JCD リストを返す"""
    saved = []
    for jcd, rows in all_rows.items():
        venue = JCD_TO_VENUE.get(jcd, jcd)
        if rows:
            path = write_day_csv(date_str, jcd, rows, replace=True)
            print(f"  ✓ {venue}({jcd})  {len(rows)}行 → {path.name}")
            saved.append(jcd)
        else:
            print(f"  ✗ {venue}({jcd})  結果なし（当日開催なし or データ未公開）")
    return saved


def run_integrity_check(date_str: str) -> bool:
    """結果CSVを書き出した直後に整合性チェックを走らせる。

    2026-08-16 の会場ズレ事故（LZHパーサの flush() タイミング誤りで各会場の最終レースが
    隣の会場の成績として記録されていた）を1年半見逃した反省から常設したゲート。
    検査内容は scripts/check_results_integrity.py を参照。

    ⚠️ 違反があっても verify は止めない。夜間バッチが1つの警告で全部止まると
    かえって運用が壊れるため、ここは「目立つ警告を出す」までに徹する。
    戻り値は ERROR が無ければ True。
    """
    print(f"\n【整合性チェック】{date_str}")
    try:
        from check_results_integrity import check_day, format_report
        report = check_day(date_str)
        lines = format_report(report, limit=10, show_info=False)
    except Exception as e:
        # チェッカー側の不具合で verify を落とさない
        print(f"  [WARN] 整合性チェックを実行できませんでした: {e}")
        return True

    for line in lines:
        print(line)

    if report.error_count:
        bar = "!" * 64
        print(f"\n{bar}")
        print(f"  [ERROR] 結果データの整合性違反 {report.error_count}件: {date_str}")
        print( "  取り込みが壊れている可能性が高い。verify・回収率・build_stats の")
        print( "  すべてがこのCSVを土台にしているため、放置すると下流が静かに壊れる。")
        print(f"  詳細: python3 scripts/check_results_integrity.py --date {date_str}")
        print(f"{bar}\n")
        print("  ※ verify は続行する（バッチは止めない）")
        return False

    if report.warn_count:
        print(f"  [WARN] 要確認 {report.warn_count}件（中止・順延・不成立なら正常）")
    else:
        print("  ✓ 整合性チェック OK")
    return True


def run_verify(date_str: str, jcds: list[str]):
    """各 JCD について verify.py を実行し、成功した JCD は WordPress へ振り返りを再送信する"""
    for jcd in jcds:
        venue = JCD_TO_VENUE.get(jcd, jcd)
        print(f"\n  --- verify: {venue}({jcd}) {date_str} ---")
        cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "verify.py"),
            "--jcd", jcd,
            "--from", date_str,
            "--to",   date_str,
        ]
        result = subprocess.run(cmd, capture_output=False, text=True, cwd=str(BASE_DIR))
        if result.returncode != 0:
            print(f"  [WARN] verify.py が異常終了 (exit={result.returncode})")
            continue
        publish_review_to_wordpress(jcd, date_str)


def main():
    ap = argparse.ArgumentParser(description="前日 verify 自動実行")
    ap.add_argument("--date",        default=None, help="対象日 YYYYMMDD（デフォルト: 昨日）")
    ap.add_argument("--fetch-only",  action="store_true", help="結果CSV取得のみ（verify なし）")
    ap.add_argument("--verify-only", action="store_true", help="verify のみ（結果取得なし）")
    args = ap.parse_args()

    date_str = args.date or yesterday()
    print(f"\n{'='*60}")
    print(f"  前日 verify 実行: {date_str}")
    print(f"{'='*60}")

    # 前日以前の積み残しタスクを一括削除（morning 定期タスクのクリーンアップ）
    print(f"\n【pending_tasks クリーンアップ】")
    cleanup_old_pending_tasks()

    # 予測済み JCD を特定
    jcds = find_predicted_jcds(date_str)
    if not jcds:
        print(f"  data/logs/{date_str}/ に予測ログなし。終了します。")
        return

    venues = [f"{JCD_TO_VENUE.get(j, j)}({j})" for j in jcds]
    print(f"  対象会場: {', '.join(venues)}")

    # ① 結果取得
    #
    # ⚠️ 2026-11-19 頃から **mbrace.or.jp の LZH も boatrace.jp の HTML も 403**
    #    （Akamai のボット保護）。両方とも使えないので Open API を先頭に置く。
    #    結果CSVが2026-11-17で凍結し、verify・build_stats・各種検証が
    #    11日間すべて空回りしていた。
    #    LZH/HTML は復活したときのために残してあるが、API で取れたらスキップする。
    if not args.verify_only:
        csv_path = BASE_DIR / "data" / "results_csv" / f"{date_str}.csv"
        print(f"\n【結果取得 STEP 0】Open API から取得")
        rc = subprocess.run(
            [sys.executable, str(BASE_DIR / "scripts" / "import_results_openapi.py"),
             "--date", date_str, "--overwrite"],
            cwd=str(BASE_DIR)).returncode
        if rc == 0 and csv_path.exists() and csv_path.stat().st_size > 0:
            print(f"  Open API から結果CSVを作成: {csv_path.name}")
            run_integrity_check(date_str)
            saved_jcds = jcds
            if not args.fetch_only:
                print(f"\n【verify 実行】{date_str}")
                run_verify(date_str, saved_jcds)
            return
        print(f"  [WARN] Open API で取れなかったので LZH/HTML を試す")

    if not args.verify_only:
        print(f"\n【結果取得 STEP 1/2】LZH 一括取得を試行 (mbrace.or.jp)")
        lzh_rows = fetch_via_lzh(date_str, jcds)
        missing = [j for j in jcds if not lzh_rows.get(j)]
        if lzh_rows:
            got = sorted(lzh_rows.keys())
            print(f"  LZH 取得成功: {len(got)} 会場 → "
                  + ", ".join(f"{JCD_TO_VENUE.get(j, j)}({j})" for j in got))
        else:
            print(f"  LZH 未公開 or 取得失敗（全会場を HTML フォールバック）")

        if missing:
            print(f"\n【結果取得 STEP 2/2】HTML フォールバック: "
                  + ", ".join(f"{JCD_TO_VENUE.get(j, j)}({j})" for j in missing))
            html_rows = fetch_results_parallel(date_str, missing)
        else:
            html_rows = {}

        all_rows: dict[str, list] = {jcd: [] for jcd in jcds}
        all_rows.update(lzh_rows)
        for jcd, rows in html_rows.items():
            all_rows[jcd] = rows
        saved_jcds = save_results_csv(date_str, all_rows)

        # 書き出した結果CSVの不変条件チェック（違反しても verify は止めない）
        run_integrity_check(date_str)
    else:
        # verify-only の場合は CSV 既存前提で全 JCD を対象にする
        saved_jcds = jcds

    # ② verify 実行
    if not args.fetch_only:
        print(f"\n【verify 実行】{date_str}")
        run_verify(date_str, saved_jcds)

    print(f"\n{'='*60}")
    print(f"  完了: {date_str}  対象={len(saved_jcds)} 会場")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    main()
