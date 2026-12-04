#!/usr/bin/env python3
"""3連単の組番ごとの「経験的オッズ」を払戻履歴から作る。

## なぜ

boatrace.jp が Akamai のボット保護を入れてから、**実オッズの取得先が無くなった**。
Open API にオッズは1項目も入っておらず（2026-12-04 実測、`odds` の出現 0件）、
第三者APIの mizuhanome はデータ系エンドポイントが停止している。

オッズが無いと止まるのは次の3つ:

    _calc_bet_ev        期待値 = P(combo) × odds
    _find_value_bets    妥当買い目の表示
    _build_budget_plan  オッズ逆数での予算配分

ここで**自分のモデル確率からオッズを逆算してはいけない**。
odds = 0.75/P_model と置くと EV = P_model × 0.75/P_model = 0.75 で定数になり、
買い目の順位が一切つかない。循環するので情報がゼロになる。

そこで**モデルとは独立な外部基準**として、自分が持っている払戻履歴を使う。
92,292レース・120組番すべてで、最少の組番でも65件ある。

## 測って分かったこと（2026-12-04）

控除率25%なので、市場が各組番を正しく値付けしていれば
**どの組番を買い続けても回収率は75%**になるはず。実際はそうならない:

    的中率の層     平均的中率   回収率
      1位- 20位      2.89%     71.6%
     21位- 40位      0.85%     64.4%
     41位- 60位      0.53%     62.6%
     61位- 80位      0.37%     59.6%
     81位-100位      0.24%     57.0%
    101位-120位      0.13%     45.2%

人気薄ほど回収率が落ちる（最下層は45%＝上位層の2/3以下）。
客が人気薄に入れすぎている、つまり**人気薄のオッズは見た目より割に合わない**。
実オッズが取れなくても、この構造は買い目選定に直接使える。

## 期待値の定義

実オッズが無いので「市場より割安か」は測れない。代わりに
**ベース率に対する自分のモデルの上乗せ**を測る:

    EV(C) = ( P_model(C) / base_rate(C) ) × roi(C)

  P_model/base_rate … その組番を平均より何倍強く見ているか（モデルの主張）
  roi(C)            … その組番を盲打ちしたときの回収率（市場の値付け）

モデルに情報が無ければ P_model≈base_rate なので EV≈roi となり、
「控除率のぶん負ける」という正しい結論に落ちる。循環しない。

## roi の縮小

人気薄は件数が少なく払戻の分散も大きいので、生の roi は暴れる
（6-5-3 は65件しかない）。的中率の対数に対する回帰直線へ縮小する。
weight = n/(n+K) で、件数が少ない組番ほど直線側に寄せる。

## 使い方

    python3 scripts/build_combo_odds_prior.py
    → data/stats/combo_odds_prior.json
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
OUT = BASE_DIR / "data" / "stats" / "combo_odds_prior.json"

# 件数がこれだけあれば生の roi をそのまま信じる、という目安。
# 中央値420件の組番で weight=0.68、65件で weight=0.25。
K_SHRINK = 200.0

TAKEOUT = 0.25          # 3連単の控除率。参考値として meta に入れる


def collect(pattern: str) -> tuple[int, dict[str, list[int]]]:
    """(総レース数, 組番→払戻金のリスト) を返す。"""
    pay: dict[str, list[int]] = defaultdict(list)
    races = 0
    for f in sorted(glob.glob(pattern)):
        with open(f, encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                # 1レース1行だけ数えたい。waku==1 の行を代表にする
                if r.get("waku") != "1":
                    continue
                combo = (r.get("won3") or "").strip()
                amt = (r.get("won3_pay") or "").strip()
                if not combo or not amt.isdigit():
                    continue        # 不成立・中止・未確定
                races += 1
                pay[combo].append(int(amt))
    return races, pay


def fit_loglinear(points: list[tuple[float, float, int]]) -> tuple[float, float]:
    """roi ≈ a + b*log10(base_rate) を件数で重み付けして当てる。"""
    sw = sum(n for _p, _r, n in points)
    mx = sum(math.log10(p) * n for p, _r, n in points) / sw
    my = sum(r * n for _p, r, n in points) / sw
    num = sum((math.log10(p) - mx) * (r - my) * n for p, r, n in points)
    den = sum((math.log10(p) - mx) ** 2 * n for p, _r, n in points)
    b = num / den if den else 0.0
    return my - b * mx, b


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-races", type=int, default=20000,
                    help="これ未満しか集まらなければ書かない（事故防止）")
    args = ap.parse_args()

    races, pay = collect(str(BASE_DIR / "data" / "results_csv" / "*.csv"))
    if races < args.min_races:
        print(f"レース数が少なすぎる（{races:,} < {args.min_races:,}）。書かない")
        return 1

    raw = []
    for combo, v in pay.items():
        base = len(v) / races
        roi = sum(v) / races / 100.0
        raw.append((combo, base, roi, len(v), statistics.median(v)))

    a, b = fit_loglinear([(p, r, n) for _c, p, r, n, _m in raw])

    out: dict[str, dict] = {}
    for combo, base, roi, n, med in sorted(raw):
        w = n / (n + K_SHRINK)
        fitted = a + b * math.log10(base)
        roi_s = w * roi + (1 - w) * fitted
        out[combo] = {
            "base_rate": round(base, 6),
            "roi": round(roi_s, 4),
            "roi_raw": round(roi, 4),
            "pay_median": int(med),
            # 参考: 市場が公正なら odds=(1-控除率)/base_rate になるはずの値。
            # 実測 roi との差が、その組番がどれだけ買われすぎているかを表す。
            "odds_fair": round((1 - TAKEOUT) / base, 1) if base else None,
            "n": n,
        }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "meta": {
            "races": races,
            "combos": len(out),
            "takeout": TAKEOUT,
            "k_shrink": K_SHRINK,
            "roi_fit": {"a": round(a, 4), "b": round(b, 4)},
            "note": "実オッズの代替。EV = (P_model/base_rate) * roi",
        },
        "combos": out,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"{races:,}レース / {len(out)}組番 → {OUT.relative_to(BASE_DIR)}")
    print(f"回収率の回帰: roi = {a:.3f} + {b:.3f}*log10(base_rate)")
    print(f"\n{'組番':<8}{'的中率':>8}{'回収率(生)':>11}{'回収率(縮小)':>13}{'件数':>7}")
    for c in ("1-2-3", "1-2-4", "2-1-3", "4-5-6", "6-5-3", "6-3-5"):
        d = out[c]
        print(f"{c:<8}{d['base_rate']*100:>7.2f}%{d['roi_raw']*100:>10.1f}%"
              f"{d['roi']*100:>12.1f}%{d['n']:>7}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
