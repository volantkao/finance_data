# -*- coding: utf-8 -*-
"""
inventory_cycle_monitor.py
美國庫存週期四階段辨識（被動去庫存 / 主動加庫存 / 被動加庫存 / 主動去庫存）

方法（經典四象限）：
    需求方向 = 銷售 YoY 的 3 個月變化方向（平滑後）
    庫存方向 = 庫存 YoY 的 3 個月變化方向（平滑後）

    需求↑ 庫存↓  → 被動去庫存（需求回升、庫存被消化）
    需求↑ 庫存↑  → 主動加庫存（企業看好，主動補貨）
    需求↓ 庫存↑  → 被動加庫存（需求轉弱、貨賣不掉堆起來）
    需求↓ 庫存↓  → 主動去庫存（企業主動砍單清庫）
    （典型順序：被動去 → 主動加 → 被動加 → 主動去 → 被動去 ...）

資料：FRED（config.json 的 FRED_API_KEY），月頻、約落後 6 週。
      主判斷用 Total Business（BUSINV / TOTBUSSMSA），
      製造 / 零售 / 批發三個分項只做對照，不混成合成分數。

設計原則：
    - 只輸出原始指標與方向，不做合成分數
    - 方向判斷的死區門檻取自序列自己的歷史波動（expanding std，無前視），
      不是手調數字
    - 「確認階段」需連續 N 個月同一階段才切換，並同時顯示 raw 與 confirmed
    - FRED 給的是「最新修訂版」資料，歷史階段不等於當時即時看到的階段

用法：
    python inventory_cycle_monitor.py
    python inventory_cycle_monitor.py --outdir output --no-chart --no-email
    python inventory_cycle_monitor.py --full-history
    python inventory_cycle_monitor.py --check-flip
    python inventory_cycle_monitor.py --asof 2000-03 2008/May 2015-07 2020-03 2025-06
"""
import os
import re
import sys
import json
import argparse
import smtplib
from email.mime.text import MIMEText
from datetime import datetime

import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------- 設定
# 序列 ID 若在 FRED 上有變動，缺的序列會被略過並提示（不會中斷）
SERIES = {
    "inv_total":   "BUSINV",        # Total Business Inventories (SA)
    "sales_total": "TOTBUSSMSA",    # Total Business Sales (SA)
    "inv_mfg":     "MNFCTRIMSA",    # Manufacturers inventories
    "sales_mfg":   "MNFCTRSMSA",    # Manufacturers sales
    "inv_ret":     "RETAILIMSA",    # Retailers inventories
    "sales_ret":   "RETAILSMSA",    # Retailers sales
    "inv_whl":     "WHLSLRIMSA",    # Merchant wholesalers inventories
    "sales_whl":   "WHLSLRSMSA",    # Merchant wholesalers sales
    "is_ratio":    "ISRATIO",       # Total business inventories/sales ratio
    # 以下僅作參考對照，不參與階段判斷
    "real_sales":  "CMRMTSPL",      # Real Manufacturing & Trade Industries Sales
    "new_orders":  "AMTMNO",        # Manufacturers New Orders: Total
    "unfilled":    "AMTMUO",        # Manufacturers Unfilled Orders: Total
    "retail_sales": "RSAFS",        # Advance Retail Sales (較 Total 早約 30 天)
    # Advance 庫存（FRED 目前筆數很少，無法回測；每次執行存檔累積樣本）
    "adv_whl":     "AMINVTS",       # Advance Merchant Wholesalers Inventories
    "adv_ret":     "ARINVTS",       # Advance Retailers Inventories (SA)
}
REFS = [("實質銷售(製造+貿易)", "real_sales"),
        ("零售銷售(Advance)", "retail_sales"),
        ("製造業新訂單", "new_orders"),
        ("製造業未交貨訂單", "unfilled")]
SEGMENTS = [("製造業", "mfg"), ("零售業", "ret"), ("批發業", "whl")]

PHASES = {
    (True, False):  "被動去庫存",   # 需求↑ 庫存↓
    (True, True):   "主動加庫存",   # 需求↑ 庫存↑
    (False, True):  "被動加庫存",   # 需求↓ 庫存↑
    (False, False): "主動去庫存",   # 需求↓ 庫存↓
}
NEXT_PHASE = {  # 典型順序
    "被動去庫存": "主動加庫存",
    "主動加庫存": "被動加庫存",
    "被動加庫存": "主動去庫存",
    "主動去庫存": "被動去庫存",
}
COLORS = {
    "被動去庫存": "rgba(66,133,244,0.18)",
    "主動加庫存": "rgba(52,168,83,0.18)",
    "被動加庫存": "rgba(251,188,4,0.18)",
    "主動去庫存": "rgba(234,67,53,0.18)",
}

SMOOTH = 3        # YoY 平滑月數
LOOKBACK = 3      # 方向 = YoY 的 N 個月變化
CONFIRM = 2       # 連續 N 個月同階段才確認切換
DEADBAND_K = 0.25  # 死區 = K × 變化量的 expanding std
DEADBAND_MIN_PERIODS = 24  # 死區至少需要幾個月的變化量樣本才開始判斷（越小，階段越早開始，但早期門檻越不穩）
RELIABLE_PERIODS = 60      # 樣本達此月數視為門檻穩定；未達的早期區段在列表中標 *
START = "1990-01-01"
HISTORY_START = "1993-01-01"  # 階段紀錄列表的起點（資料本身最早約 1993 年中才有方向）


# ---------------------------------------------------------------- 資料
def load_config():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "config.json"), r"C:\FedMonitor\config.json"):
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
    return {}


def fetch_fred(series_id, api_key):
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {"series_id": series_id, "api_key": api_key, "file_type": "json",
              "observation_start": START}
    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    obs = r.json()["observations"]
    s = pd.Series(
        {pd.Timestamp(o["date"]): pd.to_numeric(o["value"], errors="coerce") for o in obs}
    ).dropna()
    s.index = s.index.to_period("M").to_timestamp()
    return s.sort_index()


def load_all(api_key):
    data, failed = {}, []
    for key, sid in SERIES.items():
        try:
            data[key] = fetch_fred(sid, api_key)
        except Exception as e:  # noqa: BLE001
            failed.append((sid, str(e)[:80]))
    return data, failed


# ---------------------------------------------------------------- 核心
def _direction(delta, thr):
    """回傳 +1 / -1 / 0（死區內）/ NaN"""
    out = pd.Series(np.nan, index=delta.index)
    ok = delta.notna() & thr.notna()
    out[ok & (delta > thr)] = 1
    out[ok & (delta < -thr)] = -1
    out[ok & (delta.abs() <= thr)] = 0
    return out


def classify(inv, sales, smooth=SMOOTH, lookback=LOOKBACK, confirm=CONFIRM):
    df = pd.DataFrame({"inv": inv, "sales": sales}).dropna()
    df["inv_yoy"] = df["inv"].pct_change(12) * 100
    df["sales_yoy"] = df["sales"].pct_change(12) * 100
    df["inv_yoy_s"] = df["inv_yoy"].rolling(smooth).mean()
    df["sales_yoy_s"] = df["sales_yoy"].rolling(smooth).mean()
    df["d_inv"] = df["inv_yoy_s"].diff(lookback)
    df["d_sales"] = df["sales_yoy_s"].diff(lookback)

    thr_i = DEADBAND_K * df["d_inv"].expanding(min_periods=DEADBAND_MIN_PERIODS).std()
    thr_s = DEADBAND_K * df["d_sales"].expanding(min_periods=DEADBAND_MIN_PERIODS).std()
    df["thr_inv"], df["thr_sales"] = thr_i, thr_s
    df["inv_dir"] = _direction(df["d_inv"], thr_i)
    df["sales_dir"] = _direction(df["d_sales"], thr_s)

    raw = []
    for sd, idr in zip(df["sales_dir"], df["inv_dir"]):
        if np.isnan(sd) or np.isnan(idr):
            raw.append("")
        elif sd == 0 or idr == 0:
            raw.append("不明確")
        else:
            raw.append(PHASES[(sd > 0, idr > 0)])
    df["phase_raw"] = raw

    conf, cur, sp, streak = [], "", None, 0
    for p in raw:
        if p == "":
            conf.append(cur)
            continue
        if p == "不明確":
            sp, streak = None, 0
            conf.append(cur)
            continue
        if p == sp:
            streak += 1
        else:
            sp, streak = p, 1
        if streak >= confirm:
            cur = p
        conf.append(cur)
    df["phase"] = conf
    return df


def phase_runs(df):
    """確認階段的連續區段 [(phase, start, end, months)]"""
    runs, cur, start, prev_idx = [], "", None, None
    for idx, p in df["phase"].items():
        if not p:
            continue
        if p != cur:
            if cur:
                runs.append((cur, start, prev_idx))
            cur, start = p, idx
        prev_idx = idx
    if cur:
        runs.append((cur, start, prev_idx))
    out = []
    for p, s, e in runs:
        months = (e.year - s.year) * 12 + (e.month - s.month) + 1
        out.append((p, s, e, months))
    return out


def run_stats(runs):
    if len(runs) < 2:
        return {}
    n_trans = len(runs) - 1
    canon = sum(1 for a, b in zip(runs[:-1], runs[1:]) if NEXT_PHASE[a[0]] == b[0])
    span_years = ((runs[-1][2].year - runs[0][1].year) * 12
                  + runs[-1][2].month - runs[0][1].month + 1) / 12
    dur = {}
    for p, _, _, m in runs[:-1]:  # 最後一段尚未結束，不計入平均
        dur.setdefault(p, []).append(m)
    trans = {}
    for a, b in zip(runs[:-1], runs[1:]):
        trans.setdefault(a[0], {}).setdefault(b[0], 0)
        trans[a[0]][b[0]] += 1
    return {
        "trans": trans,
        "dur_lists": dur,
        "n_trans": n_trans,
        "canon_pct": canon / n_trans * 100,
        "flips_per_year": n_trans / span_years if span_years else np.nan,
        "dur": {p: (np.mean(v), np.median(v), len(v)) for p, v in dur.items()},
    }


# ---------------------------------------------------------------- 輸出
def fmt_sign(x):
    return "—" if pd.isna(x) else ("↑" if x > 0 else "↓" if x < 0 else "→")


def _dir_txt(x):
    if pd.isna(x):
        return "—"
    return "↑" if x > 0 else "↓" if x < 0 else "→(死區內)"


def yoy_ref(s):
    """參考序列：(資料月, YoY%, YoY 的 3 個月變化 pp)"""
    y = s.pct_change(12).dropna() * 100
    if len(y) < 4:
        return None
    return y.index[-1], y.iloc[-1], y.iloc[-1] - y.iloc[-4]


def sensitivity(inv, sales):
    rows = []
    for sm, lb in [(1, 3), (3, 3), (3, 6), (6, 3), (6, 6)]:
        r = classify(inv, sales, sm, lb)
        rows.append((sm, lb, r["phase"].iloc[-1] or "尚無", r["phase_raw"].iloc[-1] or "N/A"))
    return rows


def build_report(main_df, runs, stats, seg_res, is_ratio, failed, refs, sens, change_note,
                 flips=None, months=None, adv=None, full_history=False):
    last = main_df.dropna(subset=["inv_yoy", "sales_yoy"]).iloc[-1]
    d = main_df.index[-1]
    raw_now = main_df["phase_raw"].iloc[-1] or "N/A"
    tail = 0
    for p in reversed(main_df["phase_raw"].tolist()):
        if (p or "N/A") == raw_now:
            tail += 1
        else:
            break
    L = []
    L.append("=" * 60)
    L.append(f"美國庫存週期監測  資料截至 {d:%Y-%m}  （執行於 {datetime.now():%Y-%m-%d %H:%M}）")
    L.append("=" * 60)
    L.append(f"確認階段：{main_df['phase'].iloc[-1] or '尚無'}")
    if runs:
        p, s, e, m = runs[-1]
        sig = s - pd.DateOffset(months=CONFIRM - 1)
        L.append(f"  自 {s:%Y-%m} 起（raw 訊號首次出現約在 {sig:%Y-%m}），已持續 {m} 個月")
    L.append(f"當月 raw 判斷：{raw_now}（已連續 {tail} 個月）")
    if change_note:
        L.append(change_note)
    L.append("")
    L.append("【Total Business 原始指標】")
    L.append(f"  銷售 YoY : {last['sales_yoy']:+.2f}%  (3M平滑 {last['sales_yoy_s']:+.2f}%)")
    L.append(f"  庫存 YoY : {last['inv_yoy']:+.2f}%  (3M平滑 {last['inv_yoy_s']:+.2f}%)")
    L.append(f"  銷售-庫存 YoY 差 : {last['sales_yoy'] - last['inv_yoy']:+.2f}pp")
    L.append(f"  需求方向 : {_dir_txt(last['sales_dir'])}  ({LOOKBACK}M變化 {last['d_sales']:+.2f}pp, 死區 ±{last['thr_sales']:.2f}pp)")
    L.append(f"  庫存方向 : {_dir_txt(last['inv_dir'])}  ({LOOKBACK}M變化 {last['d_inv']:+.2f}pp, 死區 ±{last['thr_inv']:.2f}pp)")
    if is_ratio is not None and len(is_ratio) > 24:
        cur = is_ratio.iloc[-1]
        pct = (is_ratio <= cur).mean() * 100
        L.append(f"  庫存/銷售比 : {cur:.2f}  ({is_ratio.index[0]:%Y} 年以來百分位 {pct:.0f}%, 12M前 {is_ratio.iloc[-13]:.2f})")
    L.append(f"  水準描述 : 銷售 YoY 為{'正（高於去年同期）' if last['sales_yoy'] > 0 else '負（低於去年同期）'}；"
             f"庫存 YoY 為{'正（高於去年同期）' if last['inv_yoy'] > 0 else '負（低於去年同期）'}")
    L.append("  註：方向 ↑/↓ 是 YoY 成長率的加速/減速，不是金額增減；"
             "階段名稱沿用傳統四象限，庫存 YoY 為正時標示『去庫存』僅代表庫存成長在減速")
    L.append("")
    if flips:
        L.extend(flips)
    L.append("【分項對照（同一套規則）】")
    for name, res in seg_res:
        l = res.dropna(subset=["inv_yoy", "sales_yoy"]).iloc[-1]
        L.append(f"  {name}: 確認={res['phase'].iloc[-1] or '尚無'}  raw={res['phase_raw'].iloc[-1] or 'N/A'}"
                 f"  銷售YoY {l['sales_yoy']:+.1f}%{_dir_txt(l['sales_dir'])}"
                 f"  庫存YoY {l['inv_yoy']:+.1f}%{_dir_txt(l['inv_dir'])}")
    L.append("")
    if refs:
        L.append("【參考序列（較 Total 早出現的資料點；經驗證未顯示可靠領先性，不參與判斷）】")
        for name, r in refs:
            L.append(f"  {name}: 資料月 {r[0]:%Y-%m}  YoY {r[1]:+.2f}%  (3M變化 {r[2]:+.2f}pp)")
        rs = [r for n, r in refs if n.startswith("實質銷售")]
        if rs and rs[0][0] == main_df.index[-1]:
            L.append(f"  名目銷售 YoY 減實質銷售 YoY：{last['sales_yoy'] - rs[0][1]:+.2f}pp"
                     "（階段判斷用名目值，含價格效果）")
        L.append("")
    if adv:
        L.extend(adv)
    if months:
        L.extend(months)
    if full_history:
        shown = [r for r in runs if r[2] >= pd.Timestamp(HISTORY_START)]
        L.append(f"【階段紀錄（確認階段，自 {HISTORY_START} 起累積）】")
    else:
        shown = runs[-6:]
        L.append("【近期階段紀錄（確認階段，最近 6 段；加 --full-history 顯示完整歷史）】")
    cs = main_df["d_sales"].notna().cumsum()
    ci = main_df["d_inv"].notna().cumsum()
    ok = main_df.index[(cs >= RELIABLE_PERIODS) & (ci >= RELIABLE_PERIODS)]
    reliable_from = ok[0] if len(ok) else None
    early = 0
    for p, s, e, m in shown:
        tag = "（進行中）" if (p, s, e, m) == runs[-1] else ""
        star = ""
        if reliable_from is not None and s < reliable_from:
            star, early = " *", early + 1
        L.append(f"  {s:%Y-%m} ~ {e:%Y-%m}  {p}  {m} 個月{tag}{star}")
    if early:
        L.append(f"  * 起於 {reliable_from:%Y-%m} 之前：死區樣本未滿 {RELIABLE_PERIODS} 個月，門檻較不穩定，請保守看待")
    L.append(f"  （起始月為確認月；raw 訊號約早 {CONFIRM - 1} 個月出現）")
    L.append("")
    L.append("【參數敏感度（同一份資料換參數，最新一期結果）】")
    L.append("  平滑月數 變化月數  確認階段      raw")
    for sm, lb, ph, rw in sens:
        mark = "  <- 預設" if (sm, lb) == (SMOOTH, LOOKBACK) else ""
        L.append(f"  {sm:>6}  {lb:>6}    {ph}  {rw}{mark}")
    L.append("")
    if stats and runs:
        cur_p, _, _, cur_m = runs[-1]
        tr = stats["trans"].get(cur_p, {})
        n = sum(tr.values())
        L.append("【下一階段傾向（歷史經驗頻率，非預測模型）】")
        L.append(f"  歷史上接在「{cur_p}」之後的確認階段（共 {n} 次）：")
        for ph, c in sorted(tr.items(), key=lambda x: -x[1]):
            tag = "（典型順序）" if NEXT_PHASE[cur_p] == ph else ""
            L.append(f"    -> {ph}: {c}/{n} ({c / n * 100:.0f}%){tag}")
        dl = stats["dur_lists"].get(cur_p, [])
        if dl:
            L.append(f"  該階段歷史持續月數：最短 {min(dl)} / 中位數 {np.median(dl):.0f} / 最長 {max(dl)}；"
                     f"目前已 {cur_m} 個月")
        L.append("  轉換條件：由需求方向翻轉或庫存方向翻轉其中之一觸發；"
                 "目前需求變化 "
                 f"{last['d_sales']:+.2f}pp（死區 ±{last['thr_sales']:.2f}），"
                 f"庫存變化 {last['d_inv']:+.2f}pp（死區 ±{last['thr_inv']:.2f}）")
        L.append("  樣本數少，只代表這份資料上的歷史頻率")
        L.append("")
    if stats:
        L.append("【這套規則在歷史上的表現（框架健檢）】")
        L.append(f"  階段切換 {stats['n_trans']} 次，平均 {stats['flips_per_year']:.2f} 次/年")
        L.append(f"  符合典型順序的切換占比：{stats['canon_pct']:.0f}%")
        for p, (mean, med, n) in stats["dur"].items():
            L.append(f"  {p}: 平均 {mean:.1f} 個月 / 中位數 {med:.0f} 個月 （已結束 {n} 段）")
        inph = main_df["phase"] != ""
        if inph.sum():
            amb = ((main_df["phase_raw"] == "不明確") & inph).sum() / inph.sum() * 100
            agree = ((main_df["phase_raw"] == main_df["phase"]) & inph).sum() / inph.sum() * 100
            L.append(f"  確認階段期間：raw 與確認階段一致的月份占 {agree:.0f}%，raw 為不明確（沿用前階段）占 {amb:.0f}%")
        L.append("")
    L.append("【資料說明】")
    L.append("  - 月資料約落後 6 週，FRED 為修訂後版本，歷史階段非當時即時可見")
    L.append("  - 方向看 YoY 的斜率，變化落在死區內視為不明確；確認階段需連續 "
             f"{CONFIRM} 個月同一 raw 階段才切換；不明確月份沿用前一個確認階段")
    L.append("  - 階段判斷使用名目金額；2026-11 領先指標實驗中，所有候選指標均未通過領先性採用標準")
    L.append("  - 本報告為現況標籤；下一階段傾向僅為歷史轉換頻率，未做預測力驗證")
    if failed:
        L.append("  - 以下序列抓取失敗已略過：" + "; ".join(f"{s}({e})" for s, e in failed))
    return "\n".join(L)


# ---------------------------------------------------------------- 翻轉門檻
def _arrays(level):
    """由水準序列算出 (水準, YoY, 平滑YoY, 3M變化) 陣列；全部只用到當期為止的資料"""
    s = pd.Series(level).dropna().astype(float)
    yoy = s.pct_change(12) * 100
    yoy_s = yoy.rolling(SMOOTH).mean()
    d = yoy_s.diff(LOOKBACK)
    return s.values, yoy.values, yoy_s.values, d.values


def _dir_for_g(arr, k, g):
    """第 k 個月（0 起算）若環比為 g（小數），方向會是什麼。
    門檻用「含該月本身」的 expanding std，與 classify() 的算法一致。"""
    s, yoy, yoy_s, d = arr
    x = s[k - 1] * (1 + g)
    yoy_new = (x / s[k - 12] - 1) * 100
    ys_new = (yoy[k - SMOOTH + 1:k].sum() + yoy_new) / SMOOTH
    dn = ys_new - yoy_s[k - LOOKBACK]
    hist = d[:k]
    hist = hist[~np.isnan(hist)]
    if np.isnan(dn) or len(hist) + 1 < DEADBAND_MIN_PERIODS:
        return np.nan, dn, np.nan
    thr = DEADBAND_K * np.std(np.append(hist, dn), ddof=1)
    return (1 if dn > thr else -1 if dn < -thr else 0), dn, thr


def _solve(arr, k, which):
    """二分搜尋環比門檻（百分比）。up: 判上升的最小環比；down: 判下降的最大環比。
    找不到（±50% 內不會達成）回傳 None。"""
    f = lambda g: _dir_for_g(arr, k, g)[0]  # noqa: E731
    lo, hi = -0.5, 0.5
    if which == "up":
        if f(hi) != 1:
            return None
        if f(lo) == 1:
            return lo * 100
        for _ in range(60):
            mid = (lo + hi) / 2
            if f(mid) == 1:
                hi = mid
            else:
                lo = mid
        return hi * 100
    if f(lo) != -1:
        return None
    if f(hi) == -1:
        return hi * 100
    for _ in range(60):
        mid = (lo + hi) / 2
        if f(mid) == -1:
            lo = mid
        else:
            hi = mid
    return lo * 100


def flip_lines(main_df):
    nxt = main_df.index[-1] + pd.offsets.MonthBegin(1)
    L = [f"【下一個資料月（{nxt:%Y-%m}）的方向門檻】（純機械運算，不是預測）"]
    for name, col in (("銷售", "sales"), ("庫存", "inv")):
        arr = _arrays(main_df[col])
        n = len(arr[0])
        gu, gd = _solve(arr, n, "up"), _solve(arr, n, "down")
        mom = main_df[col].pct_change().dropna() * 100
        p5, p95 = np.percentile(mom, [5, 95])
        up = f"≥ {gu:+.2f}%" if gu is not None else "±50% 內無法達成"
        dn = f"≤ {gd:+.2f}%" if gd is not None else "±50% 內無法達成"
        L.append(f"  {name}環比 {up} → 方向判上升；{dn} → 判下降；其間為不明確")
        L.append(f"    （上月實際環比 {mom.iloc[-1]:+.2f}%；歷史環比 5%~95% 區間 {p5:+.2f}% ~ {p95:+.2f}%）")
    L.append("  方向指 YoY 的斜率；門檻是該月數值要達到的環比，基期（去年同月）已知，故可直接反推")
    L.append("")
    return L


def check_flip(main_df):
    """回測翻轉門檻：(a) 重算方向 vs classify() 的方向；(b) 用 t-1 資料解出的門檻預測 t 月方向 vs 實際"""
    out = ["【翻轉門檻回測】"]
    for name, col in (("銷售", "sales"), ("庫存", "inv")):
        arr = _arrays(main_df[col])
        s = arr[0]
        dirs = main_df[f"{col}_dir"].values
        idx = main_df.index
        tested = mis_a = mis_b = direct = direct_ok = 0
        bad = []
        for k in range(30, len(s)):
            if np.isnan(dirs[k]):
                continue
            g = s[k] / s[k - 1] - 1
            da, dn, thr = _dir_for_g(arr, k, g)
            gu, gd = _solve(arr, k, "up"), _solve(arr, k, "down")
            gp = g * 100
            pb = 1 if (gu is not None and gp >= gu) else (-1 if (gd is not None and gp <= gd) else 0)
            tested += 1
            if da != dirs[k]:
                mis_a += 1
                bad.append(f"{idx[k]:%Y-%m} 重算={da} 實際={int(dirs[k])}")
            if pb != dirs[k]:
                mis_b += 1
                bad.append(f"{idx[k]:%Y-%m} 門檻預測={pb} 實際={int(dirs[k])} "
                           f"(環比 {gp:+.3f}%, 上門檻 {gu}, 下門檻 {gd}, d={dn:+.3f}, thr={thr:.3f})")
            if k > 0 and not np.isnan(dirs[k - 1]) and dirs[k - 1] * dirs[k] == -1:
                direct += 1
                direct_ok += int(pb == dirs[k])
        out.append(f"  {name}: 檢查 {tested} 個月；重算與 classify 不一致 {mis_a} 次；"
                   f"門檻預測與實際不一致 {mis_b} 次；直接翻轉（上↔下）{direct} 次，其中門檻預測正確 {direct_ok} 次")
        out.extend("    " + b for b in bad[:20])
    return "\n".join(out)


def month_lines(data, total_last):
    items = sorted(((v.index[-1], k) for k, v in data.items()), reverse=True)
    L = ["【各序列資料月】"]
    for last, k in items:
        flag = "  <- 比 Total 更新" if last > total_last else ""
        L.append(f"  {SERIES.get(k, k):<20} {last:%Y-%m}{flag}")
    L.append("")
    return L


def archive_advance(data, path):
    """Advance 批發 / 零售庫存：每次執行把 FRED 目前看到的值存檔（保留最早看到的日期，值有修正則新增一列）"""
    rows = []
    today = datetime.now().strftime("%Y-%m-%d")
    for key in ("adv_whl", "adv_ret"):
        s = data.get(key)
        if s is None:
            continue
        for d, v in s.items():
            rows.append({"ref_month": f"{d:%Y-%m}", "series": SERIES[key], "value": float(v), "first_seen": today})
    if not rows:
        return None
    new = pd.DataFrame(rows)
    if os.path.exists(path):
        try:
            new = pd.concat([pd.read_csv(path, encoding="utf-8-sig"), new])
        except Exception:  # noqa: BLE001
            pass
    new = new.drop_duplicates(["ref_month", "series", "value"], keep="first").sort_values(["series", "ref_month"])
    try:
        new.to_csv(path, index=False, encoding="utf-8-sig")
    except PermissionError:
        print(f"[警告] {path} 被占用，跳過寫入")
    return new


def advance_lines(data, archive):
    L = []
    for key, name in (("adv_whl", "批發"), ("adv_ret", "零售")):
        s = data.get(key)
        if s is None:
            continue
        tail = s.tail(2)
        txt = "  →  ".join(f"{d:%Y-%m} {v:,.0f}" for d, v in tail.items())
        mom = f"（環比 {(tail.iloc[-1] / tail.iloc[-2] - 1) * 100:+.2f}%）" if len(tail) == 2 else ""
        n = int((archive["series"] == SERIES[key]).sum()) if archive is not None else 0
        L.append(f"  {name}庫存 Advance ({SERIES[key]}): {txt} {mom}  存檔 {n} 筆")
    if L:
        L = ["【Advance 庫存原始值（不參與判斷）】"] + L + [
            "  目前 FRED 筆數太少，無法回測；每次執行累積存檔，供日後驗證", ""]
    return L


MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def parse_asof(txt):
    """接受 2008-05 / 2008/5 / 2008/May / 2008 May"""
    m = re.match(r"^\s*(\d{4})\s*[/\-\s]\s*(\d{1,2}|[A-Za-z]+)\s*$", txt)
    if not m:
        raise ValueError(txt)
    mo = m.group(2)
    mo = int(mo) if mo.isdigit() else MONTHS.get(mo[:3].lower())
    if not mo or not 1 <= mo <= 12:
        raise ValueError(txt)
    return pd.Timestamp(year=int(m.group(1)), month=mo, day=1)


def asof_report(ts, main_df, runs, seg_res, data):
    """歷史某月的狀態。所有指標只用到該月為止的資料（無前視），
    但數值是 FRED 目前的修訂版，不一定是當時即時看到的。"""
    L = ["-" * 60, f"【歷史查詢 {ts:%Y-%m}】"]
    if ts not in main_df.index:
        L.append(f"  超出資料範圍（{main_df.index[0]:%Y-%m} ~ {main_df.index[-1]:%Y-%m}）")
        return "\n".join(L)
    r = main_df.loc[ts]
    ph, raw = r["phase"] or "尚無", r["phase_raw"] or "尚無"
    L.append(f"  確認階段：{ph}    raw：{raw}")
    for p, s0, e0, m in runs:
        if s0 <= ts <= e0:
            so_far = (ts.year - s0.year) * 12 + ts.month - s0.month + 1
            L.append(f"  該階段起於 {s0:%Y-%m}，查詢當月為第 {so_far} 個月")
            break
    if ph == "尚無":
        L.append("  （此時點資料不足：需累積足夠歷史才能算出死區與方向）")
    L.append(f"  銷售 YoY {r['sales_yoy']:+.2f}%  庫存 YoY {r['inv_yoy']:+.2f}%  "
             f"差 {r['sales_yoy'] - r['inv_yoy']:+.2f}pp")
    L.append(f"  需求方向 {_dir_txt(r['sales_dir'])} ({LOOKBACK}M變化 {r['d_sales']:+.2f}pp, 死區 ±{r['thr_sales']:.2f})  "
             f"庫存方向 {_dir_txt(r['inv_dir'])} ({LOOKBACK}M變化 {r['d_inv']:+.2f}pp, 死區 ±{r['thr_inv']:.2f})")
    ir = data.get("is_ratio")
    if ir is not None:
        h = ir[:ts]
        if len(h) > 24:
            L.append(f"  庫存/銷售比 {h.iloc[-1]:.2f}（至該月為止百分位 {(h <= h.iloc[-1]).mean() * 100:.0f}%）")
    for name, res in seg_res:
        if ts in res.index:
            x = res.loc[ts]
            L.append(f"  {name}: 確認={x['phase'] or '尚無'} raw={x['phase_raw'] or '尚無'}  "
                     f"銷售YoY {x['sales_yoy']:+.1f}%{_dir_txt(x['sales_dir'])}  庫存YoY {x['inv_yoy']:+.1f}%{_dir_txt(x['inv_dir'])}")
    for name, k in REFS:
        if k in data:
            rr = yoy_ref(data[k][:ts])
            if rr:
                L.append(f"  [參考] {name}: 資料月 {rr[0]:%Y-%m}  YoY {rr[1]:+.2f}%  (3M變化 {rr[2]:+.2f}pp)")
    for i, (p, s0, e0, m) in enumerate(runs):
        if s0 <= ts <= e0:
            if i == len(runs) - 1:
                L.append(f"  [事後] 該階段持續至今（{s0:%Y-%m} 起）")
            else:
                L.append(f"  [事後] 該階段實際持續到 {e0:%Y-%m}（共 {m} 個月），之後為 {runs[i + 1][0]}")
            break
    return "\n".join(L)


def send_email(subject, body, cfg):
    em = cfg.get("EMAIL_SETTINGS", {})
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = em["SENDER_EMAIL"]
        msg["To"] = em["ALERT_EMAIL"]
        with smtplib.SMTP(em["SMTP_SERVER"], int(em["SMTP_PORT"]), timeout=30) as srv:
            srv.starttls()
            srv.login(em["SMTP_USERNAME"], str(em["SMTP_PASSWORD"]).replace(" ", ""))
            srv.send_message(msg)
        print("[Email] 已寄出")
    except Exception as e:  # noqa: BLE001
        print(f"[Email] 寄送失敗：{e}")


def check_change(phase, data_month, path):
    """與上次執行的確認階段比較，回傳一行事實說明"""
    note = ""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f)
            if old.get("phase") != phase:
                note = f"【階段變更】上次（資料月 {old.get('data_month')}）為 {old.get('phase')}，本次為 {phase}"
            else:
                note = f"（與上次執行相同，上次資料月 {old.get('data_month')}）"
        except Exception:  # noqa: BLE001
            pass
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"phase": phase, "data_month": data_month}, f, ensure_ascii=False)
    except PermissionError:
        pass
    return note


def save_csv(df, path):
    out = df[["inv_yoy", "sales_yoy", "inv_yoy_s", "sales_yoy_s", "d_inv", "d_sales",
              "inv_dir", "sales_dir", "phase_raw", "phase"]].copy()
    out.index.name = "date"
    out = out.reset_index()
    out["date"] = out["date"].dt.strftime("%Y-%m-%d")
    if os.path.exists(path):
        try:
            old = pd.read_csv(path, encoding="utf-8-sig")
            out = pd.concat([old, out]).drop_duplicates("date", keep="last")
        except Exception:  # noqa: BLE001
            pass
    out = out.sort_values("date")
    try:
        out.to_csv(path, index=False, encoding="utf-8-sig")
    except PermissionError:
        print(f"[警告] {path} 被占用，跳過寫入")


def save_chart(df, runs, is_ratio, path):
    try:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
    except ImportError:
        print("[提示] 未安裝 plotly，略過圖表")
        return
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.68, 0.32],
                        vertical_spacing=0.05,
                        subplot_titles=("銷售 YoY vs 庫存 YoY（3M 平滑）與確認階段", "庫存/銷售比 (ISRATIO)"))
    d = df.dropna(subset=["inv_yoy_s", "sales_yoy_s"])
    fig.add_trace(go.Scatter(x=d.index, y=d["sales_yoy_s"], name="銷售 YoY",
                             line=dict(color="#1565c0")), row=1, col=1)
    fig.add_trace(go.Scatter(x=d.index, y=d["inv_yoy_s"], name="庫存 YoY",
                             line=dict(color="#e65100")), row=1, col=1)
    for p, s, e, _ in runs:
        fig.add_vrect(x0=s, x1=e + pd.offsets.MonthEnd(0), fillcolor=COLORS[p],
                      line_width=0, layer="below", row=1, col=1)
    for p, c in COLORS.items():  # 圖例
        fig.add_trace(go.Scatter(x=[None], y=[None], mode="markers", name=p,
                                 marker=dict(size=12, color=c.replace("0.18", "0.8"), symbol="square")),
                      row=1, col=1)
    if is_ratio is not None:
        fig.add_trace(go.Scatter(x=is_ratio.index, y=is_ratio.values, name="庫存/銷售比",
                                 line=dict(color="#7b1fa2")), row=2, col=1)
    fig.update_layout(template="plotly_white", height=760, title="美國庫存週期四階段",
                      legend=dict(orientation="h", y=-0.08))
    fig.update_yaxes(title_text="%", row=1, col=1)
    try:
        fig.write_html(path)
    except PermissionError:
        print(f"[警告] {path} 被占用，跳過寫入")


# ---------------------------------------------------------------- main
def main(argv=None, fetcher=None):
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default="output")
    ap.add_argument("--no-chart", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--full-history", action="store_true",
                    help=f"階段紀錄顯示自 {HISTORY_START[:7]} 起的完整歷史（預設只顯示最近 6 段）")
    ap.add_argument("--check-flip", action="store_true",
                    help="回測翻轉門檻與 classify() 是否一致（只印出）")
    ap.add_argument("--asof", nargs="+", metavar="YYYY-MM",
                    help="查詢歷史月份，例：--asof 2000-03 2008/May 2020-03（只印出，不寄信、不寫檔）")
    args = ap.parse_args(argv)
    os.makedirs(args.outdir, exist_ok=True)

    cfg = load_config()
    if fetcher is None:
        key = cfg.get("FRED_API_KEY")
        if not key:
            sys.exit("找不到 config.json 裡的 FRED_API_KEY")
        data, failed = load_all(key)
    else:
        data, failed = fetcher()

    if "inv_total" not in data or "sales_total" not in data:
        sys.exit("Total Business 庫存或銷售抓取失敗，無法判斷。失敗清單：" + str(failed))

    main_df = classify(data["inv_total"], data["sales_total"])
    runs = phase_runs(main_df)
    stats = run_stats(runs)

    seg_res = []
    for name, tag in SEGMENTS:
        if f"inv_{tag}" in data and f"sales_{tag}" in data:
            seg_res.append((name, classify(data[f"inv_{tag}"], data[f"sales_{tag}"])))

    if args.check_flip:
        print(check_flip(main_df))
        return main_df

    if args.asof:
        out = []
        for t in args.asof:
            try:
                out.append(asof_report(parse_asof(t), main_df, runs, seg_res, data))
            except ValueError:
                out.append("-" * 60 + f"\n無法解析日期：{t}（格式例：2008-05、2008/May）")
        print("\n".join(out))
        print("-" * 60)
        print("註：各指標只用到查詢月份為止的資料；數值為 FRED 目前的修訂版，非當時即時值。"
              "標示 [事後] 的行是事後資訊。")
        return main_df

    refs = []
    for name, k in REFS:
        if k in data:
            r = yoy_ref(data[k])
            if r:
                refs.append((name, r))
    sens = sensitivity(data["inv_total"], data["sales_total"])

    is_ratio = data.get("is_ratio")
    phase_now = main_df["phase"].iloc[-1] or "尚無"
    change_note = check_change(phase_now, f"{main_df.index[-1]:%Y-%m}",
                               os.path.join(args.outdir, "inventory_cycle_state.json"))
    archive = archive_advance(data, os.path.join(args.outdir, "advance_inventory_archive.csv"))
    report = build_report(main_df, runs, stats, seg_res, is_ratio, failed, refs, sens, change_note,
                          flips=flip_lines(main_df),
                          months=month_lines(data, main_df.index[-1]),
                          adv=advance_lines(data, archive),
                          full_history=args.full_history)
    print(report)

    with open(os.path.join(args.outdir, "inventory_cycle_report.txt"), "w", encoding="utf-8") as f:
        f.write(report)
    save_csv(main_df, os.path.join(args.outdir, "inventory_cycle.csv"))
    if not args.no_chart:
        save_chart(main_df, runs, is_ratio, os.path.join(args.outdir, "inventory_cycle.html"))

    if not args.no_email and fetcher is None:
        subj = f"[庫存週期] {main_df.index[-1]:%Y-%m} 確認階段：{phase_now}"
        if change_note.startswith("【階段變更】"):
            subj += "（階段變更）"
        send_email(subj, report, cfg)
    return main_df


if __name__ == "__main__":
    main()
