#!/usr/bin/env python3
"""スタート展示（展示ST・展示進入コース・展示タイム）を Open API から取り込む。

## なぜ

壁（内側艇のSTが外からのまくりを止める）に使うSTとして、
「通算平均ST」「今節ST」「展示ST」のどれが効くかを比べたい。
通算と今節は結果CSVから作れるが、**展示STはどこにも持っていなかった**。

実測（通算 vs 今節、116,794件）では通算平均が主で、今節は同方向だが約1/3の強さ:

    3コース 1着率   内側の今節ST→  速     中   やや遅    遅
      内側の通算ST 速(〜.150)     9.2%  8.4%  10.6%  11.0%
      内側の通算ST 遅(.166〜)    14.3% 14.8%  14.9%  17.0%
      （縦=通算は強く単調 / 横=今節はほぼ平坦）

展示STは本番直前の状態を映すので、今節より効く可能性がある。

## 何が入っているか

`racer_start_timing` は**符号付き**（例 -0.04 = 展示でフライング相当に早い）。
`racer_course_number` は**展示の進入コース**で、本番の進入予想に直結する。
枠なり前提で course=waku としている現行の弱点を埋められる。

## 出力

  data/previews/{YYYYMMDD}.json
  {"02": {"1": {"1": {"c": 1, "st": 0.01, "ex": 6.74}, ...}}}
       会場   R    艇番       進入  展示ST  展示タイム

生のレスポンスは1日200KBあり、全期間だと100MB超になる。
使う3項目だけに絞って1日30-50KBに落としてある。

## 制約

非公式の有志プロジェクト。値の正しさは保証されない。
results/v2 と同じく2022年から遡れる（README の記述を鵜呑みにせず実際に叩いて確認）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = BASE_DIR / "data" / "previews"
API = "https://boatraceopenapi.github.io/previews/v2/{y}/{d}.json"
UA = {"User-Agent": "boat-import/1.0 (personal research; contact: ask11nl@gmail.com)"}


# race_weather_number の対応。公式表示に合わせる。
WEATHER_NAME = {1: "晴", 2: "曇り", 3: "雨", 4: "雪", 5: "霧"}
# race_wind_direction_number は1-16（北から時計回り）。表示用に十六方位へ。
WIND_DIR_NAME = ["北", "北北東", "北東", "東北東", "東", "東南東", "南東", "南南東",
                 "南", "南南西", "南西", "西南西", "西", "西北西", "北西", "北北西"]


def write_weather(payload: dict, date_str: str, weather_dir: Path) -> int:
    """気象を data/weather/{date}/{jcd}_R{nn}.json に書く。

    **boatrace.jp が Akamai のボット保護で 403 になった（2026-11-19頃）ため、
    気象の出所をここに移した。** previews/v2 は race_wind(m) / race_wave(cm) /
    race_weather_number / race_temperature を持っている。

    predictor.get_wind_speed / get_wave_height が読むキー名（風速・波高）に
    合わせる。値は数値で入れる（公式スクレイプは "4m" のような単位付き文字列で、
    それが safe_float を通らず0になる事故があった）。
    """
    n = 0
    for p in payload.get("previews") or []:
        try:
            jcd = f"{int(p['race_stadium_number']):02d}"
            rno = int(p["race_number"])
        except (KeyError, TypeError, ValueError):
            continue
        w: dict = {"venue_code": jcd, "date": date_str, "race_no": rno,
                   "_source": "boatraceopenapi/previews/v2"}
        if isinstance(p.get("race_wind"), (int, float)):
            w["風速"] = p["race_wind"]
        if isinstance(p.get("race_wave"), (int, float)):
            w["波高"] = p["race_wave"]
        if isinstance(p.get("race_temperature"), (int, float)):
            w["気温"] = p["race_temperature"]
        if isinstance(p.get("race_water_temperature"), (int, float)):
            w["水温"] = p["race_water_temperature"]
        wn = p.get("race_weather_number")
        if isinstance(wn, int) and wn in WEATHER_NAME:
            w["天候"] = WEATHER_NAME[wn]
        dn = p.get("race_wind_direction_number")
        if isinstance(dn, int) and 1 <= dn <= 16:
            w["風向"] = WIND_DIR_NAME[dn - 1]
        if "風速" not in w and "波高" not in w:
            continue          # 使える値が無いなら書かない（有るように見せない）
        out = weather_dir / date_str
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{jcd}_R{rno:02d}.json").write_text(
            json.dumps(w, ensure_ascii=False, indent=1), encoding="utf-8")
        n += 1
    return n


def write_exhibition(payload: dict, date_str: str, raw_dir: Path) -> int:
    """展示を data/raw/{date}/{jcd}_R{nn}_exhibition.json に書く。

    predictor.load_exhibition が読む形に合わせる。
    **boatrace.jp の展示スクレイプが 403 になったため出所をここに移した。**
    previews/v2 は展示タイム・展示ST・展示進入コース・チルトを持っている。

    展示タイムが 0 の艇しかないレースは**まだ公開されていない**ので書かない。
    空のファイルを置くと has_exhibition が True になり、
    「展示を見た予想」と区別がつかなくなる。
    """
    n = 0
    for p in payload.get("previews") or []:
        try:
            jcd = f"{int(p['race_stadium_number']):02d}"
            rno = int(p["race_number"])
        except (KeyError, TypeError, ValueError):
            continue
        rows = []
        for b in p.get("boats") or []:
            try:
                waku = int(b["racer_boat_number"])
            except (KeyError, TypeError, ValueError):
                continue
            ex = b.get("racer_exhibition_time")
            st = b.get("racer_start_timing")
            c = b.get("racer_course_number")
            tilt = b.get("racer_tilt_adjustment")
            rows.append({
                "waku": waku,
                "exhibition_time": f"{ex:.2f}" if isinstance(ex, (int, float)) and ex else "",
                "tilt": f"{tilt:.1f}" if isinstance(tilt, (int, float)) else "",
                "entry_course": str(int(c)) if isinstance(c, (int, float)) and c else "",
                "start_timing": f"{st:.2f}" if isinstance(st, (int, float)) else "",
            })
        if not any(r["exhibition_time"] for r in rows):
            continue          # 未公開。空を置かない
        out = raw_dir / date_str
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{jcd}_R{rno:02d}_exhibition.json").write_text(
            json.dumps({"venue_code": jcd, "date": date_str, "race_no": rno,
                        "_source": "boatraceopenapi/previews/v2",
                        "exhibition": rows}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        n += 1
    return n


def slim(payload: dict) -> dict:
    out: dict = {}
    for p in payload.get("previews") or []:
        try:
            jcd = f"{int(p['race_stadium_number']):02d}"
            rno = str(int(p["race_number"]))
        except (KeyError, TypeError, ValueError):
            continue
        boats = {}
        for b in p.get("boats") or []:
            try:
                bn = str(int(b["racer_boat_number"]))
            except (KeyError, TypeError, ValueError):
                continue
            e = {}
            c = b.get("racer_course_number")
            st = b.get("racer_start_timing")
            ex = b.get("racer_exhibition_time")
            if isinstance(c, (int, float)):
                e["c"] = int(c)
            if isinstance(st, (int, float)):
                e["st"] = round(float(st), 3)
            if isinstance(ex, (int, float)):
                e["ex"] = round(float(ex), 2)
            if e:
                boats[bn] = e
        if boats:
            out.setdefault(jcd, {})[rno] = boats
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="date_from", required=True)
    ap.add_argument("--to", dest="date_to", required=True)
    ap.add_argument("--sleep", type=float, default=0.5)
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    d = datetime.datetime.strptime(args.date_from, "%Y%m%d").date()
    end = datetime.datetime.strptime(args.date_to, "%Y%m%d").date()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    ok = skip = miss = 0
    while d <= end:
        ds = d.strftime("%Y%m%d")
        out = OUT_DIR / f"{ds}.json"
        if out.exists() and not args.overwrite:
            skip += 1
            d += datetime.timedelta(days=1)
            continue
        try:
            r = requests.get(API.format(y=d.year, d=ds), headers=UA, timeout=30)
            if r.status_code == 404:
                miss += 1          # 非開催日
            else:
                r.raise_for_status()
                payload = r.json()
                nw = write_weather(payload, ds, BASE_DIR / "data" / "weather")
                ne = write_exhibition(payload, ds, BASE_DIR / "data" / "raw")
                if nw or ne:
                    print(f"  {ds}: 気象 {nw}レース / 展示 {ne}レース")
                data = slim(payload)
                if data:
                    out.write_text(json.dumps(data, ensure_ascii=False,
                                              separators=(",", ":")), encoding="utf-8")
                    ok += 1
                else:
                    miss += 1
        except Exception as e:
            print(f"[WARN] {ds}: {e}", file=sys.stderr)
        time.sleep(args.sleep)
        d += datetime.timedelta(days=1)

    print(f"取得 {ok}日 / 既存スキップ {skip}日 / データ無し {miss}日")
    if ok:
        files = list(OUT_DIR.glob("*.json"))
        tot = sum(p.stat().st_size for p in files)
        print(f"合計 {len(files)}ファイル {tot/1024/1024:.1f}MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
