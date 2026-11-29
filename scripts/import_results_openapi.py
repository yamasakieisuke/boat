#!/usr/bin/env python3
"""結果CSVを Boatrace Open API から作る（LZH帳票の代替）。

## なぜ

`fetch_results.py` が読んでいた `www1.mbrace.or.jp` の LZH 帳票が **403** を返す
ようになった（boatrace.jp も同時期に Akamai のボット保護で全URL 403）。
その結果 `data/results_csv/` が 2026-11-17 で凍結し、

  - verify が評価できない（的中率・回収率が止まる）
  - build_stats が選手統計・モーター統計を更新できない
  - 決まり手・壁・展開の検証材料が増えない

という形で**精度の feedback loop が丸ごと止まっていた**。

Open API の `api/v1` は1ファイルに出走表・展示・結果・払戻を持っているので
そこから同じ CSV を組み立てる。列は `fetch_results.py` の CSV_HEADER と同一。

## 取れない列（空で埋める）

    won3_pop / won2_pop / trio_pop / pair_pop   人気順。APIに無い
    race_time                                   着順タイム。APIに無い
    lap_time / turn_time / straight_time        福岡オリジナル展示。公式サイト由来
    lap_rank / turn_rank / straight_rank        同上
    exhibition_eval                             同上

人気順が無いので「人気薄での的中」の分析はできなくなる。回収率は払戻から出せる。
福岡オリジナル展示は `data/raw/*_original_exhibition.json` から別途結合される
（fetch_results.py と同じ扱い。ここでは空にしておく）。

## 使い方

    python3 scripts/import_results_openapi.py --from 20261118 --to 20261129
    python3 scripts/import_results_openapi.py --date 20261128        # 1日だけ
"""
from __future__ import annotations

import argparse
import csv
import datetime
import json
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = BASE_DIR / "data" / "results_csv"
API = "https://boatraceopenapi.github.io/api/v1/{y}/{d}.json"
UA = {"User-Agent": "boat-import/1.0 (personal research)"}

CSV_HEADER = [
    "date", "venue_name", "race_no", "race_type",
    "weather", "wind_dir", "wind_ms", "wave_cm",
    "rank", "waku", "reg_no", "name",
    "motor_no", "boat_no", "exhibition_time", "course_enter", "st_timing", "race_time",
    "won3", "won3_pay", "won3_pop",
    "won2", "won2_pay", "won2_pop",
    "trio", "trio_pay", "trio_pop",
    "pair", "pair_pay", "pair_pop",
    "lap_time", "turn_time", "straight_time",
    "lap_rank", "turn_rank", "straight_rank",
    "exhibition_eval",
]

VENUE_NAME = {
    1: "桐生", 2: "戸田", 3: "江戸川", 4: "平和島", 5: "多摩川", 6: "浜名湖",
    7: "蒲郡", 8: "常滑", 9: "津", 10: "三国", 11: "びわこ", 12: "住之江",
    13: "尼崎", 14: "鳴門", 15: "丸亀", 16: "児島", 17: "宮島", 18: "徳山",
    19: "下関", 20: "若松", 21: "芦屋", 22: "福岡", 23: "唐津", 24: "大村",
}


# API は着順欄に原因を日本語で入れる（転覆/落水/エンスト…）が、LZH 帳票は
# コード（S0/S1/S2=失格系, F=フライング, L0/L1=出遅れ, K0/K1=欠場）だった。
# **既存539日ぶんの履歴と語彙を揃える**。揃えないと
#   build_stats.started_rows()  … 欠場(K0/K1)だけを分母から除く
#   fetch_results の非完走行の扱い
# が新旧で食い違う。細分（S0/S1/S2）は API から判別できないので S1 に寄せる。
# 未知の値はそのまま通す（audit_dead_logic で分布を見て気づけるようにする）。
RANK_CODE = {
    "F": "F", "Ｆ": "F",
    "L": "L0", "Ｌ": "L0",
    "欠": "K0",
    "転": "S1", "落": "S1", "エ": "S1", "沈": "S1",
    "不": "S1", "妨": "S1", "失": "S1",
}


def _rank(src) -> str:
    """API の着順表記を LZH 帳票の語彙に寄せる。"""
    v = str(src or "").strip()
    if not v or v.isdigit():
        return v
    return RANK_CODE.get(v[0], v)


def _st(v) -> str:
    """ST。負値（フライング）は LZH と同じ F 接頭表記にする。

    ⚠️ そのまま "-0.03" で入れると、`float(st)` で読む分析が
       フライングを「-0.03秒のスタート」として平均に混ぜてしまう。
       build_stats は `^[0-9.]+$` で弾くので影響しないが、
       boat.db を直接読む分析（壁の検証など）が食い違う。
    """
    if not isinstance(v, (int, float)):
        return ""
    return f"F{abs(v):.2f}" if v < 0 else f"{v:.2f}"


def _payout(payouts: dict, key: str, unordered: bool = False) -> tuple[str, str]:
    """(組み合わせ, 払戻金) を返す。無ければ ("", "")。

    ⚠️ API は3連複・2連複を "1=2=3" / "1=2" と書くが、**LZH 帳票は "1-2-3" /
       "1-2"（ハイフン・昇順）**。揃えないと check_results_integrity.py の
       「won3 と trio/pair が整合するか」が全レースで誤検知する（実測252件/日）。
    """
    rows = (payouts or {}).get(key) or []
    if not rows:
        return "", ""
    r = rows[0] or {}
    combo = str(r.get("combination") or "")
    if unordered and combo:
        parts = [x for x in combo.replace("=", "-").split("-") if x]
        combo = "-".join(sorted(parts))
    amt = r.get("amount")
    return combo, (str(int(amt)) if isinstance(amt, (int, float)) else "")


def _fmt(v, nd: int = 2) -> str:
    return f"{v:.{nd}f}" if isinstance(v, (int, float)) else ""


def build_rows(date_str: str, payload: dict) -> list[dict]:
    rows: list[dict] = []
    stadiums = (payload.get("programs") or {}).get("stadiums") or {}
    for jcd_raw, st in stadiums.items():
        try:
            jcd_i = int(jcd_raw)
        except (TypeError, ValueError):
            continue
        vname = VENUE_NAME.get(jcd_i, "")
        for rno_raw, race in (st.get("races") or {}).items():
            try:
                rno = int(rno_raw)
            except (TypeError, ValueError):
                continue
            res = race.get("result")
            rres = (res or {}).get("racers") or {}
            if not res or not rres:
                continue        # まだ結果が出ていない
            # ⚠️ racers のキーは有るのに中身が全部 null のことがある（未確定・中止）。
            #    そのまま書くと rank が空の行が入り、check_results_integrity が
            #    ERROR を出し、verify の母数も狂う。**着順が1つも無いレースは書かない。**
            if not any(str((rres.get(k) or {}).get("place_number_source") or "").strip()
                       for k in rres):
                continue
            card = race.get("racers") or {}
            prev = (race.get("preview") or {}).get("racers") or {}
            pay = res.get("payouts") or {}

            won3, won3_pay = _payout(pay, "trifecta")
            won2, won2_pay = _payout(pay, "exacta")
            trio, trio_pay = _payout(pay, "trio", unordered=True)
            pair, pair_pay = _payout(pay, "quinella", unordered=True)

            common = {
                "date": date_str,
                "venue_name": vname,
                "race_no": str(rno),
                "race_type": (race.get("subtitle") or "").strip(),
                "weather": res.get("weather_number_source") or "",
                "wind_dir": res.get("wind_direction_number_source") or "",
                "wind_ms": res.get("wind_speed") if isinstance(res.get("wind_speed"), int) else "",
                "wave_cm": res.get("wave_height") if isinstance(res.get("wave_height"), int) else "",
                "won3": won3, "won3_pay": won3_pay, "won3_pop": "",
                "won2": won2, "won2_pay": won2_pay, "won2_pop": "",
                "trio": trio, "trio_pay": trio_pay, "trio_pop": "",
                "pair": pair, "pair_pay": pair_pay, "pair_pop": "",
                "race_time": "",
                "lap_time": "", "turn_time": "", "straight_time": "",
                "lap_rank": "", "turn_rank": "", "straight_rank": "",
                "exhibition_eval": "",
            }

            for k in sorted((res.get("racers") or {}), key=lambda x: int(x)):
                a = (res["racers"].get(k) or {})
                c = (card.get(k) or {})
                pv = (prev.get(k) or {})
                waku = a.get("entry_number") or c.get("entry_number") or k
                # 失格・欠場は place_number_source に F / L0 等が入る
                rank = _rank(a.get("place_number_source"))
                rows.append({
                    **common,
                    "rank": rank,
                    "waku": str(int(waku)),
                    "reg_no": str(a.get("number") or c.get("number") or ""),
                    "name": (a.get("name") or c.get("name") or "").strip(),
                    "motor_no": str(c.get("motor_number") or ""),
                    "boat_no": str(c.get("boat_number") or ""),
                    "exhibition_time": _fmt(pv.get("exhibition_time")),
                    "course_enter": (str(int(a["course_number"]))
                                     if isinstance(a.get("course_number"), int) else ""),
                    "st_timing": _st(a.get("start_timing")),
                })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="date_from", default="")
    ap.add_argument("--to", dest="date_to", default="")
    ap.add_argument("--date", default="", help="1日だけ（--from/--to の代わり）")
    ap.add_argument("--sleep", type=float, default=0.6)
    ap.add_argument("--overwrite", action="store_true",
                    help="既存CSVがあっても作り直す")
    args = ap.parse_args()

    if args.date:
        args.date_from = args.date_to = args.date
    if not args.date_from or not args.date_to:
        print("--from/--to もしくは --date が必要", file=sys.stderr)
        return 2

    d = datetime.datetime.strptime(args.date_from, "%Y%m%d").date()
    end = datetime.datetime.strptime(args.date_to, "%Y%m%d").date()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    wrote = skipped = empty = 0
    while d <= end:
        ds = d.strftime("%Y%m%d")
        out = OUT_DIR / f"{ds}.csv"
        if out.exists() and not args.overwrite:
            skipped += 1
            d += datetime.timedelta(days=1)
            continue
        try:
            r = requests.get(API.format(y=ds[:4], d=ds), headers=UA, timeout=40)
            if r.status_code != 200:
                print(f"  {ds}: HTTP {r.status_code}（開催なし or 未提供）")
                empty += 1
            else:
                rows = build_rows(ds, r.json())
                # 福岡オリジナル展示（一周/まわり足/直線）を結合する。
                # fetch_results.py と同じ処理を使い回す。公式サイト由来の
                # data/raw/*_original_exhibition.json が元データで、
                # これを忘れると該当7列が全部空になる（過去に実際に起きている）。
                if rows:
                    try:
                        sys.path.insert(0, str(BASE_DIR / "scripts"))
                        from fetch_results import _attach_fukuoka_original_exhibition
                        _attach_fukuoka_original_exhibition(rows, ds)
                    except Exception as fe:
                        print(f"  [WARN] 福岡オリジナル展示の結合に失敗（続行）: {fe}")
                if rows:
                    with open(out, "w", encoding="utf-8", newline="") as f:
                        w = csv.DictWriter(f, fieldnames=CSV_HEADER, extrasaction="ignore")
                        w.writeheader()
                        w.writerows(rows)
                    races = len({(x["venue_name"], x["race_no"]) for x in rows})
                    print(f"  {ds}: {races}レース / {len(rows)}行")
                    wrote += 1
                else:
                    print(f"  {ds}: 結果がまだ無い")
                    empty += 1
        except Exception as e:
            print(f"[WARN] {ds}: {e}", file=sys.stderr)
        time.sleep(args.sleep)
        d += datetime.timedelta(days=1)

    print(f"\n完了: 作成 {wrote}日 / 既存スキップ {skipped}日 / データ無し {empty}日")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
