#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
capex_cycle_monitor.py — 總體 CAPEX 週期監測（FRED）v2

核心：兩變數四階段（與庫存週期、消費週期同一套邏輯）
  領先變數：核心資本財新訂單 NEWORDER 的 YoY（預設 3 個月平均）
  實際變數：核心資本財出貨 ANXAVS 的 YoY（預設 3 個月平均）

  訂單YoY>0 且 出貨YoY>0   -> 擴張
  訂單YoY>0 且 出貨YoY<=0  -> 復甦（訂單先轉強）
  訂單YoY<=0 且 出貨YoY>0  -> 放緩（訂單先轉弱）
  訂單YoY<=0 且 出貨YoY<=0 -> 收縮
  預期順序：收縮 -> 復甦 -> 擴張 -> 放緩 -> 收縮

v2 變更：
  * hysteresis 預設 3（新階段連續 3 個月才確認，確認後起點回溯到第一個月）
  * 條件層：趨勢型序列改用 YoY 的 z 與歷史分位；季資料顯示為 2026Q3
  * 增加轉折觀察：訂單 YoY 近 3 個月變化、訂單−出貨差距的歷史分位、近 6 個月明細
  * 增加實質值對照（以 PPI 資本設備價格平減；新舊序列拼接以涵蓋 1999 年起）
  * 預設跑完寄信（--no-email 可關閉）

用法：
  python capex_cycle_monitor.py                 # 報告 + 寄信
  python capex_cycle_monitor.py --no-email      # 只在螢幕顯示
  python capex_cycle_monitor.py --history       # 另列所有階段變化
  python capex_cycle_monitor.py --hysteresis 1  # 關閉 hysteresis
  python capex_cycle_monitor.py --no-real       # 不做實質值對照

config.json（UTF-8，與本程式同資料夾或目前工作資料夾）：
  只讀 FRED_API_KEY 與 EMAIL_SETTINGS，其餘欄位忽略。
"""
import argparse
import json
import os
import smtplib
import sys
import time
import traceback
from datetime import datetime
from email.mime.text import MIMEText

import numpy as np
import pandas as pd
import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

FRED_URL = "https://api.stlouisfed.org/fred"
HERE = os.path.dirname(os.path.abspath(__file__))

CORE_ORDERS = "NEWORDER"   # 核心資本財新訂單（非國防、不含飛機）
CORE_SHIP = "ANXAVS"       # 核心資本財出貨
UNFILLED = "ANXAUO"        # 核心資本財未完成訂單（只用於 Backlog Coverage）
DEFLATOR = "WPSFD41312"    # PPI Final Demand: Private Capital Equipment（FRED 上自 1947 年起）
DEFLATOR_HIST = "PPICPE"   # 舊制 PPI（至 2015-12）；僅在現行序列起點晚於資料起點時才用來往前拼接

# (series_id, 顯示名稱, mode)
#   yoy  : 趨勢型水準序列 -> 顯示 YoY，z 與分位以 YoY 計算
#   level: 利率、利差、利用率等 -> 顯示水準與 12M 變動，z 與分位以水準計算
CONDITIONS = [
    ("TCU", "總產能利用率 %", "level"),
    ("MCUMFN", "製造業產能利用率 %", "level"),
    ("IPBUSEQ", "商業設備工業生產指數", "yoy"),
    ("CP", "稅後企業利潤（季）", "yoy"),
    ("PNFI", "民間非住宅固定投資（季）", "yoy"),
    ("Y033RC1Q027SBEA", "設備投資（季）", "yoy"),
    ("Y001RC1Q027SBEA", "智慧財產投資（季）", "yoy"),
    ("BAMLH0A0HYM2", "高收益債利差 OAS %", "level"),
    ("BAA10Y", "Baa 公司債對 10Y 利差 %", "level"),
    ("DRTSCILM", "SLOOS 大中型企業放款標準（淨緊縮 %）", "level"),
    ("FEDFUNDS", "聯邦基金利率 %", "level"),
    ("DGS10", "10 年期公債殖利率 %", "level"),
    ("CEFDFSA066MSFRBPHI", "費城聯儲 未來資本支出", "level"),
]

EXPECTED_NEXT = {"收縮": "復甦", "復甦": "擴張", "擴張": "放緩", "放緩": "收縮"}


# ══════════════════════════════════════════════════════════════
# 設定與 FRED
# ══════════════════════════════════════════════════════════════
def load_config():
    for base in (HERE, os.getcwd()):
        p = os.path.join(base, "config.json")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
    sys.exit("找不到 config.json（請放在程式同資料夾或目前工作資料夾）")


def _get(url, params, tries=4):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:120]}"
            if r.status_code in (400, 404):
                break
        except requests.RequestException as e:
            last = str(e)
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(last)


def fred_series(sid, key, start="1990-01-01"):
    j = _get(f"{FRED_URL}/series/observations",
             {"series_id": sid, "api_key": key, "file_type": "json",
              "observation_start": start})
    s = pd.Series({pd.Timestamp(o["date"]): pd.to_numeric(o["value"], errors="coerce")
                   for o in j["observations"]}).dropna().sort_index()
    if s.empty:
        raise RuntimeError("無資料")
    return s


def fred_title(sid, key):
    try:
        j = _get(f"{FRED_URL}/series", {"series_id": sid, "api_key": key, "file_type": "json"})
        return j["seriess"][0]["title"]
    except Exception:
        return "?"


# ══════════════════════════════════════════════════════════════
# 週期分類
# ══════════════════════════════════════════════════════════════
def raw_phase(oy, sy):
    if oy > 0 and sy > 0:
        return "擴張"
    if oy > 0:
        return "復甦"
    if sy > 0:
        return "放緩"
    return "收縮"


def apply_hysteresis(raw, k):
    """新階段需連續 k 個月才確認；確認後把起點回溯到第一個月。
    序列尾端尚未滿 k 個月的新階段不會被採用（報告會標示「待確認」）。"""
    if k <= 1:
        return raw.copy()
    out, cur, cand, cnt = [], raw.iloc[0], None, 0
    for p in raw:
        if p == cur:
            cand, cnt = None, 0
            out.append(cur)
            continue
        if p == cand:
            cnt += 1
        else:
            cand, cnt = p, 1
        if cnt >= k:
            for j in range(1, k):
                out[-j] = cand
            cur, cand, cnt = cand, None, 0
        out.append(cur)
    return pd.Series(out, index=raw.index)


def build_cycle(orders, ship, ma, start, hyst):
    df = pd.concat({"orders": orders, "ship": ship}, axis=1).dropna()
    if ma > 1:
        df = df.rolling(ma).mean()
    df["orders_yoy"] = df["orders"].pct_change(12) * 100
    df["ship_yoy"] = df["ship"].pct_change(12) * 100
    df = df.dropna()
    df = df[df.index >= pd.Timestamp(start)].copy()
    df["raw_phase"] = [raw_phase(a, b) for a, b in zip(df["orders_yoy"], df["ship_yoy"])]
    df["phase"] = apply_hysteresis(df["raw_phase"], hyst)
    df["gap"] = df["orders_yoy"] - df["ship_yoy"]
    return df


def make_segments(phase):
    grp = (phase != phase.shift()).cumsum()
    return [{"phase": g.iloc[0], "start": g.index[0], "end": g.index[-1], "months": len(g)}
            for _, g in phase.groupby(grp)]


def duration_stats(segs):
    """只用完整段落：排除第一段（起點被截斷）與最後一段（進行中）。"""
    done = segs[1:-1]
    rows = []
    for ph in ["擴張", "放緩", "收縮", "復甦"]:
        d = [s["months"] for s in done if s["phase"] == ph]
        if d:
            rows.append((ph, len(d), np.mean(d), np.median(d), min(d), max(d)))
    return rows


def next_phase_probs(segs):
    """回傳 (無條件, 條件)；各為 (n, {下一階段: 機率})。
    條件＝同階段且歷史持續月數 >= 目前已持續月數（首段起點被截斷，保守納入）。"""
    elapsed = segs[-1]["months"]
    cur_ph = segs[-1]["phase"]
    rows = [(segs[i]["phase"], segs[i]["months"], segs[i + 1]["phase"], i == 0)
            for i in range(len(segs) - 1) if segs[i]["phase"] == cur_ph]

    def tally(rr):
        n = len(rr)
        c = {}
        for r in rr:
            c[r[2]] = c.get(r[2], 0) + 1
        return n, {k: v / n for k, v in c.items()}

    return tally(rows), tally([r for r in rows if r[1] >= elapsed or r[3]])


def warning_flags(df, thr):
    """回傳 (布林旗標 DataFrame, 目前顯示用數值 DataFrame)。旗標為 True 表示「預警條件成立」。"""
    o3 = df["orders_yoy"] - df["orders_yoy"].shift(3)
    ann = ((df["orders"] / df["orders"].shift(3)) ** 4 - 1) * 100
    names = ["訂單YoY近3個月變化<0", "訂單−出貨差距<0", "訂單水準3個月年化<0",
             f"訂單YoY<{thr:g}%"]
    vals = pd.DataFrame({names[0]: o3, names[1]: df["gap"], names[2]: ann,
                         names[3]: df["orders_yoy"]})
    flags = pd.DataFrame({names[0]: o3 < 0, names[1]: df["gap"] < 0,
                          names[2]: ann < 0, names[3]: df["orders_yoy"] < thr})
    return flags, vals


def persistent_first(flag, k):
    """第一次連續 k 個月成立的月份；沒有則回傳 None。"""
    run = 0
    for dt, v in flag.items():
        run = run + 1 if bool(v) else 0
        if run >= k:
            return dt
    return None


def warning_section(df, segs, k, thr, label, P):
    """預警條件：目前狀態 + 歷史上在每段（已結束的）擴張結束前提早多久觸發。"""
    flags, vals = warning_flags(df, thr)
    done = [s for s in segs[:-1] if s["phase"] == "擴張"]
    P(f"\n【預警條件｜{label}】（需連續 {k} 個月成立才算觸發；僅作監測，不是預測）")
    cur_is_exp = segs[-1]["phase"] == "擴張"
    for col in flags.columns:
        run = 0
        for v in reversed(flags[col].tolist()):
            if v:
                run += 1
            else:
                break
        status = f"已連續 {run} 個月成立" + ("（已觸發）" if run >= k else "（未達觸發）") if run else "未成立"
        P(f"  - {col}｜目前 {fnum(vals[col].iloc[-1])}｜{status}")
        leads, early_t, early_n = [], 0, 0
        for s in done:
            sub = flags[col].loc[s["start"]:s["end"]]
            tr = persistent_first(sub, k)
            leads.append(None if tr is None else len(sub.loc[tr:]) - 1)
            early = sub.iloc[:-6]
            early_t += int(early.sum())
            early_n += len(early)
        hit = [x for x in leads if x is not None]
        txt = "、".join("未觸發" if x is None else f"{x}" for x in leads)
        med = f"{np.median(hit):.0f}" if hit else "n/a"
        too_early = sum(1 for x in hit if x > 12)
        share = f"{early_t / early_n * 100:.0f}%" if early_n else "n/a"
        P(f"      歷史 {len(done)} 段擴張：觸發 {len(hit)} 段｜觸發時距擴張結束（月）：{txt}")
        P(f"      中位提前 {med} 個月｜提前超過 12 個月 {too_early} 段｜"
          f"距結束 >6 個月時的成立占比 {share}（越高代表越常在擴張中途亮燈）")
    if not cur_is_exp:
        P("  ※ 目前不在擴張階段，以上條件的歷史檢驗以擴張段落為對象，現況僅供參考。")
    P("  ※ 樣本只有各口徑下已結束的擴張段落；短段落與雜訊會影響占比，請當作參考。")


def fmt_probs_exp(pp, exp):
    return "、".join(f"{k} {v*100:.0f}%" + ("" if k == exp else "（跳階）")
                    for k, v in sorted(pp.items(), key=lambda x: -x[1]))


def shorter_share(segs):
    """目前階段已持續月數，在同階段完整歷史段落中的相對位置（比它短的占比）。"""
    d = [s["months"] for s in segs[1:-1] if s["phase"] == segs[-1]["phase"]]
    if len(d) < 3:
        return None, len(d)
    return np.mean([x < segs[-1]["months"] for x in d]) * 100, len(d)


# ══════════════════════════════════════════════════════════════
# 條件層
# ══════════════════════════════════════════════════════════════
def fnum(x, nd=2):
    return "n/a" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{x:.{nd}f}"


def pctile(h, v):
    return float((h <= v).mean() * 100)


def period_label(date, sp):
    if sp < 20:
        return f"{date:%Y-%m-%d}"
    if sp > 60:
        return f"{date.year}Q{(date.month - 1) // 3 + 1}"
    return f"{date:%Y-%m}"


def series_stats(s, mode, start):
    """回傳 dict：latest、label、chg_text、z、pct、basis。"""
    sp = float(s.index.to_series().diff().dt.days.median()) if len(s) > 2 else 30.0
    if sp < 20:
        m, ppy = s.resample("MS").mean().dropna(), 12
    else:
        m, ppy = s, (4 if sp > 60 else 12)
    last_date = s.index[-1]
    if mode == "yoy":
        base = (m.pct_change(ppy) * 100).dropna()
        chg = f"YoY {fnum(base.iloc[-1])}%" if len(base) else "YoY n/a"
        basis = "YoY"
    else:
        base = m
        prev = s.asof(last_date - pd.DateOffset(years=1))
        chg = f"12M 變動 {fnum(s.iloc[-1] - prev) if pd.notna(prev) else 'n/a'}"
        basis = "水準"
    h = base[base.index >= pd.Timestamp(start)]
    if len(h) >= 20 and h.std() > 0:
        z = (base.iloc[-1] - h.mean()) / h.std()
        pc = pctile(h, base.iloc[-1])
    else:
        z, pc = np.nan, np.nan
    note = ""
    if len(h) and h.index[0] > pd.Timestamp(start) + pd.DateOffset(months=18):
        note = f"｜※FRED 歷史僅自 {h.index[0]:%Y-%m} 起，z／分位以此區間計算"
    return {"latest": s.iloc[-1], "label": period_label(last_date, sp),
            "chg": chg, "z": z, "pct": pc, "basis": basis, "note": note}


def get_deflator(a, key):
    """平減序列：現行 PPI（2010 年起）往前拼接舊制 PPI（至 2015-12），以重疊期最後 12 個月的
    平均比值接合。回傳 (序列, 說明文字)。"""
    new = fred_series(a.deflator, key)
    hist_id = (a.deflator_hist or "").strip()
    if not hist_id or hist_id.lower() == "none":
        return new, f"未拼接，價格序列自 {new.index[0]:%Y-%m} 起"
    try:
        old = fred_series(hist_id, key)
    except Exception as e:
        return new, f"舊制序列 {hist_id} 抓取失敗（{e}），價格序列自 {new.index[0]:%Y-%m} 起"
    ov = old.index.intersection(new.index)
    if len(ov) < 12:
        return new, f"與 {hist_id} 重疊不足 12 個月，未拼接；價格序列自 {new.index[0]:%Y-%m} 起"
    if new.index[0] <= old.index[0]:  # 現行序列起點不晚於舊制，直接用現行序列
        return new, f"{a.deflator} 已涵蓋全期，未拼接；價格序列自 {new.index[0]:%Y-%m} 起"
    old_raw = old[old.index < new.index[0]]
    if old_raw.empty:  # 現行序列已涵蓋全期，不需要拼接
        return new, f"{a.deflator} 已涵蓋全期，未拼接；價格序列自 {new.index[0]:%Y-%m} 起"
    ratio = float((new[ov] / old[ov]).tail(12).mean())
    old_part = old_raw * ratio
    price = pd.concat([old_part, new]).sort_index()
    return price, (f"拼接：{hist_id}（×{ratio:.3f}）至 {old_part.index[-1]:%Y-%m}，其後接 {a.deflator}；"
                   f"價格序列自 {price.index[0]:%Y-%m} 起")


# ══════════════════════════════════════════════════════════════
# 寄信
# ══════════════════════════════════════════════════════════════
def send_email(subject, body, cfg):
    em = cfg.get("EMAIL_SETTINGS", {})
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = em["SENDER_EMAIL"]
    msg["To"] = em["ALERT_EMAIL"]
    with smtplib.SMTP(em["SMTP_SERVER"], int(em["SMTP_PORT"]), timeout=60) as s:
        s.starttls()
        s.login(em["SMTP_USERNAME"], em["SMTP_PASSWORD"])
        s.send_message(msg)


# ══════════════════════════════════════════════════════════════
# 主程式
# ══════════════════════════════════════════════════════════════
def main():
    ap = argparse.ArgumentParser(description="總體 CAPEX 週期監測（FRED）")
    ap.add_argument("--start", default="1999-01-01", help="分析起點（預設 1999-01-01）")
    ap.add_argument("--ma", type=int, default=3, help="水準的移動平均月數，1=不平滑（預設 3）")
    ap.add_argument("--hysteresis", type=int, default=3,
                    help="新階段需連續幾個月才確認（預設 3；1=關閉）")
    ap.add_argument("--history", action="store_true", help="另列所有階段變化")
    ap.add_argument("--warn-persist", type=int, default=2,
                    help="預警條件需連續幾個月成立才算觸發（預設 2）")
    ap.add_argument("--warn-thr", type=float, default=5.0,
                    help="預警條件「訂單 YoY 低於」的門檻，單位 %%（預設 5）")
    ap.add_argument("--no-real", action="store_true", help="不做實質值對照")
    ap.add_argument("--deflator", default=DEFLATOR, help=f"實質值平減序列（預設 {DEFLATOR}）")
    ap.add_argument("--deflator-hist", default=DEFLATOR_HIST,
                    help=f"平減序列的舊制歷史，用來往前拼接（預設 {DEFLATOR_HIST}；填 none 不拼接）")
    ap.add_argument("--no-email", action="store_true", help="不寄信（預設會寄到 ALERT_EMAIL）")
    ap.add_argument("--outdir", default=HERE, help="CSV 與報告輸出資料夾")
    a = ap.parse_args()

    cfg = load_config()
    key = cfg["FRED_API_KEY"]
    L = []
    P = L.append

    try:
        orders = fred_series(CORE_ORDERS, key)
        ship = fred_series(CORE_SHIP, key)
    except Exception as e:
        sys.exit(f"核心序列抓取失敗（{CORE_ORDERS} / {CORE_SHIP}）：{e}")

    df = build_cycle(orders, ship, a.ma, a.start, a.hysteresis)
    segs = make_segments(df["phase"])
    cur = segs[-1]
    last = df.iloc[-1]

    P("=" * 66)
    P(f"CAPEX 週期監測 v2　{datetime.now():%Y-%m-%d %H:%M}")
    P(f"設定：起點 {a.start[:7]}｜水準 {a.ma} 個月平均｜hysteresis={a.hysteresis}（名目值為主）")
    P("=" * 66)

    P("\n【資料新鮮度】")
    P(f"  {CORE_ORDERS} 新訂單：最新 {orders.index[-1]:%Y-%m}")
    P(f"  {CORE_SHIP} 出貨　：最新 {ship.index[-1]:%Y-%m}")
    P(f"  週期判定使用到：{df.index[-1]:%Y-%m}（兩者共同最新月份）")

    P("\n【目前階段】")
    P(f"  {cur['phase']}（自 {cur['start']:%Y-%m} 起，已持續 {cur['months']} 個月）")
    P(f"  訂單 YoY {fnum(last['orders_yoy'])}%｜出貨 YoY {fnum(last['ship_yoy'])}%｜"
      f"訂單−出貨差距 {fnum(last['gap'])} pp")
    if last["raw_phase"] != last["phase"]:
        n_pend = 0
        for p in reversed(df["raw_phase"].tolist()):
            if p == last["raw_phase"]:
                n_pend += 1
            else:
                break
        P(f"  ※ 原始判定已轉為「{last['raw_phase']}」，連續 {n_pend} 個月，"
          f"需滿 {a.hysteresis} 個月才確認（待確認）")

    P("\n【轉折觀察】（訂單領先出貨）")
    o3 = last["orders_yoy"] - df["orders_yoy"].iloc[-4] if len(df) > 4 else np.nan
    g3 = last["gap"] - df["gap"].iloc[-4] if len(df) > 4 else np.nan
    P(f"  訂單 YoY 近 3 個月變化：{fnum(o3)} pp｜差距近 3 個月變化：{fnum(g3)} pp")
    P(f"  訂單 YoY 歷史分位：{fnum(pctile(df['orders_yoy'], last['orders_yoy']), 0)}%｜"
      f"差距歷史分位：{fnum(pctile(df['gap'], last['gap']), 0)}%")
    P("  近 6 個月：月份 | 訂單YoY | 出貨YoY | 差距")
    for dt, r in df.tail(6).iterrows():
        P(f"    {dt:%Y-%m} | {r['orders_yoy']:.1f}% | {r['ship_yoy']:.1f}% | {r['gap']:+.1f}")

    P("\n【最近六個階段】")
    for s in segs[-6:]:
        tag = "（進行中）" if s is segs[-1] else ""
        tag2 = "（起點被截斷）" if s is segs[0] else ""
        P(f"  {s['start']:%Y-%m} ~ {s['end']:%Y-%m}　{s['phase']}　{s['months']} 個月{tag}{tag2}")
    n_short = sum(1 for s in segs[1:-1] if s["months"] <= 2)
    P(f"  （全歷史共 {len(segs)} 段；其中 ≤2 個月的短段落 {n_short} 段）")

    P("\n【各階段平均持續月數】（完整段落；不含首段與進行中）")
    for ph, n, mean, med, mn, mx in duration_stats(segs):
        P(f"  {ph}：n={n}｜平均 {mean:.1f}｜中位 {med:.0f}｜最短 {mn}｜最長 {mx}")

    P("\n【下一階段（歷史經驗頻率）】")
    (n_u, p_u), (n_c, p_c) = next_phase_probs(segs)
    exp = EXPECTED_NEXT[cur["phase"]]
    P(f"  目前為「{cur['phase']}」，順序上的下一階段為「{exp}」")

    def fmt_probs(pp):
        return "、".join(f"{k} {v*100:.0f}%" + ("" if k == exp else "（跳階）")
                        for k, v in sorted(pp.items(), key=lambda x: -x[1]))
    if n_u:
        P(f"  無條件（歷史 {n_u} 次「{cur['phase']}」之後）：{fmt_probs(p_u)}")
    if n_c >= 3:
        P(f"  條件（同階段且已持續 ≥{cur['months']} 個月，n={n_c}）：{fmt_probs(p_c)}")
    else:
        P(f"  條件機率樣本不足（n={n_c}），不提供")
    ss, n_d = shorter_share(segs)
    if ss is not None:
        P(f"  目前已持續 {cur['months']} 個月；同階段 {n_d} 段完整歷史中有 {ss:.0f}% 比這更短")
    P("  ※ 以上只說明「轉向哪一階段」與持續時間的相對位置，不含轉折時點；樣本很小。")

    warning_section(df, segs, a.warn_persist, a.warn_thr, "名目", P)

    # ── 訂單簿（只供觀察，不參與階段判定與預警）──
    P("\n【訂單簿】（不參與階段判定）")
    df["b2b"] = df["orders"] / df["ship"]
    P(f"  Book-to-Bill {fnum(df['b2b'].iloc[-1], 3)}（{df.index[-1]:%Y-%m}）｜"
      f"分位 {fnum(pctile(df['b2b'], df['b2b'].iloc[-1]), 0)}%")
    try:
        uo = fred_series(UNFILLED, key)
        df["coverage"] = uo.reindex(df.index) / df["ship"]
        c = df["coverage"].dropna()
        P(f"  Backlog Coverage {fnum(c.iloc[-1])} 個月（{c.index[-1]:%Y-%m}）｜"
          f"12M 變動 {fnum(c.iloc[-1] - c.iloc[-13])}｜分位 {fnum(pctile(c, c.iloc[-1]), 0)}%")
    except Exception as e:
        P(f"  Backlog Coverage 略過（{e}）")

    # ── 實質值對照 ──
    real_df = None
    if not a.no_real:
        P("\n【實質值對照】（訂單、出貨以 PPI 資本設備價格平減，價格序列為近似）")
        try:
            price, pnote = get_deflator(a, key)
            ptitle = fred_title(a.deflator, key)
            if "DISCONTINUED" in ptitle.upper():
                raise RuntimeError(f"{a.deflator} 已停編（{ptitle}），請改用現行序列")
            lag = (orders.index[-1].year - price.index[-1].year) * 12 + \
                  (orders.index[-1].month - price.index[-1].month)
            if lag > 3:
                raise RuntimeError(f"平減序列最新只到 {price.index[-1]:%Y-%m}，"
                                   f"落後訂單 {lag} 個月，不做實質值對照")

            def deflate(x):
                pr = price.reindex(x.index.union(price.index)).ffill(limit=2).reindex(x.index)
                return (x / pr).dropna()
            ro, rs = deflate(orders), deflate(ship)
            real_df = build_cycle(ro, rs, a.ma, a.start, a.hysteresis)
            rsegs = make_segments(real_df["phase"])
            rl, rc = real_df.iloc[-1], rsegs[-1]
            P(f"  平減序列 {a.deflator}：{ptitle}（最新 {price.index[-1]:%Y-%m}）")
            P(f"  {pnote}")
            P(f"  實質版階段：{rc['phase']}（自 {rc['start']:%Y-%m} 起，{rc['months']} 個月）｜"
              f"實質訂單 YoY {fnum(rl['orders_yoy'])}%｜實質出貨 YoY {fnum(rl['ship_yoy'])}%"
              f"｜差距 {fnum(rl['gap'])} pp")
            common = df.index.intersection(real_df.index)
            diff = int((df.loc[common, "phase"] != real_df.loc[common, "phase"]).sum())
            P(f"  名目與實質階段不同的月份：{diff} / {len(common)}")
            P("  實質版最近三個階段：" + "；".join(
                f"{s['start']:%Y-%m}~{s['end']:%Y-%m} {s['phase']}" for s in rsegs[-3:]))
            P(f"  年齡對照：名目版「{cur['phase']}」已 {cur['months']} 個月｜"
              f"實質版「{rc['phase']}」已 {rc['months']} 個月")
            P(f"  實質版全歷史共 {len(rsegs)} 段；各階段平均持續月數（完整段落）：")
            for ph, n, mean, med, mn, mx in duration_stats(rsegs):
                P(f"    {ph}：n={n}｜平均 {mean:.1f}｜中位 {med:.0f}｜最短 {mn}｜最長 {mx}")
            (rn_u, rp_u), (rn_c, rp_c) = next_phase_probs(rsegs)
            rexp = EXPECTED_NEXT[rc["phase"]]
            P(f"  實質版下一階段（順序上為「{rexp}」）：")
            if rn_u:
                P(f"    無條件（歷史 {rn_u} 次「{rc['phase']}」之後）：{fmt_probs_exp(rp_u, rexp)}")
            if rn_c >= 3:
                P(f"    條件（同階段且已持續 ≥{rc['months']} 個月，n={rn_c}）：{fmt_probs_exp(rp_c, rexp)}")
            else:
                P(f"    條件機率樣本不足（n={rn_c}），不提供")
            rss, rn_d = shorter_share(rsegs)
            if rss is not None:
                P(f"    目前已持續 {rc['months']} 個月；同階段 {rn_d} 段完整歷史中有 {rss:.0f}% 比這更短")
            warning_section(real_df, rsegs, a.warn_persist, a.warn_thr, "實質", P)
        except Exception as e:
            real_df = None
            fr = traceback.extract_tb(e.__traceback__)[-1]
            P(f"  略過：{type(e).__name__}: {e}（{fr.name}，第 {fr.lineno} 行）")

    # ── 條件層 ──
    P("\n【條件層】（原始數值，不做綜合分數；z／分位為 1999~現在的歷史位置）")
    P("  趨勢型序列（YoY 標示）的 z 與分位以 YoY 計算；其餘以水準計算")
    for sid, label, mode in CONDITIONS:
        try:
            s = fred_series(sid, key)
            st = series_stats(s, mode, a.start)
        except Exception as e:
            P(f"  - {sid} {label}：略過（{e}）")
            continue
        title = fred_title(sid, key)
        P(f"  - {sid} {label}｜{fnum(st['latest'])}（{st['label']}）｜{st['chg']}｜"
          f"{st['basis']} z={fnum(st['z'])}、分位={fnum(st['pct'], 0)}%{st['note']}｜{title}")

    if a.history:
        P("\n【全部階段變化】")
        for s in segs:
            P(f"  {s['start']:%Y-%m} ~ {s['end']:%Y-%m}　{s['phase']}　{s['months']} 個月")

    P("\n註：")
    P("  1. NEWORDER/ANXAVS 會被修正，各序列公布時間不同；季資料更新較慢。")
    P("  2. 2020~2021 年的 YoY 受疫情基期影響，該段階段判定僅供參考。")
    P("  3. hysteresis 會把歷史階段起點回溯到第一個月，但最新幾個月的轉折需等確認。")
    report = "\n".join(L)
    print(report)

    os.makedirs(a.outdir, exist_ok=True)
    df.to_csv(os.path.join(a.outdir, "capex_cycle.csv"), encoding="utf-8-sig")
    pd.DataFrame(segs).to_csv(os.path.join(a.outdir, "capex_cycle_segments.csv"),
                              index=False, encoding="utf-8-sig")
    if real_df is not None:
        real_df.to_csv(os.path.join(a.outdir, "capex_cycle_real.csv"), encoding="utf-8-sig")
    with open(os.path.join(a.outdir, "capex_cycle_report.txt"), "w", encoding="utf-8") as fh:
        fh.write(report)

    if not a.no_email:
        try:
            send_email(f"[CAPEX 週期] 目前：{cur['phase']}（{cur['months']} 個月）｜"
                       f"訂單 YoY {fnum(last['orders_yoy'], 1)}%", report, cfg)
            print("\n已寄出 email。")
        except Exception as e:
            print(f"\nemail 寄送失敗：{e}")


if __name__ == "__main__":
    main()
