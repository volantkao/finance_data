#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dashboard_export.py — 產生給 Cloudflare Worker 讀的 CSV

輸出（與本程式同資料夾）：
  dashboard_latest.csv   每個指標一列：id,name,value,unit,prev,data_date,light,status,text,updated_at
  dashboard_history.csv  id,date,value（走勢圖用）

計算邏輯直接呼叫既有程式的函式（放同一資料夾即可）：
  capex_cycle_monitor / inventory_cycle_monitor / margin_monitor / gasm_mail_v3 /
  Net_Liquidity_Radar / GrayRhino_Backtest_1990 / monitor_leading_indicator

FRED key：環境變數 FRED_API_KEY（GitHub Secrets），或本機的 config.json。
不寄信、不輸出持股部位。單一指標失敗時沿用上次數值並標記 stale。

light: green / yellow / red / gray    status: ok / stale / missing
"""
import importlib.util
import io
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LATEST_CSV = os.path.join(HERE, "dashboard_latest.csv")
HISTORY_CSV = os.path.join(HERE, "dashboard_history.csv")
COLUMNS = ["id", "name", "value", "unit", "prev", "data_date", "light", "status", "text", "updated_at"]
TZ = timezone(timedelta(hours=8))

# ── 燈號門檻（要調整改這裡）──────────────────────────────
SOFR_NEAR_ZERO_BPS = -2.0     # 「接近 0」的定義
SOFR_LONG_DAYS = 4            # 連續正值幾天以上亮紅燈
SRF_ALERT_BN = 5.0
MARGIN_HIGH, MARGIN_LOW, MARGIN_CHEAP = 5.0, 3.0, 2.5
GASM_CAUTION, GASM_DANGER = 50, 65

NDC_PAGE = "https://data.gov.tw/dataset/6099"
NDC_ZIP = ("https://ws.ndc.gov.tw/Download.ashx?u=LzAwMS9hZG1pbmlzdHJhdG9yLzEwL3JlbGZpbGUvNTc4MS82MzkyL2VhMjM1"
           "YmQ5LWQwNTItNGE2OS1hYmZjLWQ1Yzc4NWQzZDBlMi56aXA%3d&n=5pmv5rCj5oyH5qiZ5Y%2bK54eI6JmfLnppcA%3d%3d&icon=.zip")


# ── 共用 ────────────────────────────────────────────────
def load_module(name):
    """依檔名載入；容許檔名前面帶 # 或 _。"""
    for prefix in ("", "#", "_"):
        path = os.path.join(HERE, f"{prefix}{name}.py")
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise FileNotFoundError(f"找不到 {name}.py")


def fred_key():
    """取得 FRED key，並確保只讀 config.json 的模組也拿得到（環境變數優先）。"""
    env = (os.environ.get("FRED_API_KEY") or "").strip()
    path = os.path.join(HERE, "config.json")
    cfg = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            print("⚠️ config.json 無法讀取")
    if env and cfg.get("FRED_API_KEY") != env:
        # 只有在有設環境變數（GitHub Actions）時才寫入；保留其他欄位
        cfg["FRED_API_KEY"] = env
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
    return env or cfg.get("FRED_API_KEY")


def row(id_, name, value, unit, prev, date, light, text):
    def num(x):
        return round(float(x), 3) if isinstance(x, (int, float)) or hasattr(x, "dtype") else x
    return {"id": id_, "name": name, "value": num(value), "unit": unit,
            "prev": "" if prev is None else num(prev),
            "data_date": pd.Timestamp(date).strftime("%Y-%m-%d"), "light": light, "text": text}


def hist(id_, series, n):
    s = series.dropna().tail(n)
    return [{"id": id_, "date": d.strftime("%Y-%m-%d"), "value": round(float(v), 3)} for d, v in s.items()]


def avg_text(runs, phase):
    """runs=[(階段, 月數)]；排除第一段（起點被截斷）與進行中的最後一段。"""
    d = [m for p, m in runs[1:-1] if p == phase]
    if not d:
        return "歷史上沒有完整段落可算平均"
    return f"歷史上「{phase}」平均 {sum(d) / len(d):.1f} 個月（共 {len(d)} 次，最短 {min(d)}、最長 {max(d)}）"


INVENTORY_LOOP = ["被動去庫存", "主動加庫存", "被動加庫存", "主動去庫存"]
CAPEX_LOOP = ["收縮", "復甦", "擴張", "放緩"]


def cycle_text(runs, loop, phase, start, months):
    """循環順序、各階段平均月數、按平均推估本階段結束月份。"""
    avg = {}
    for p in loop:
        d = [m for x, m in runs[1:-1] if x == p]
        if d:
            avg[p] = sum(d) / len(d)
    steps = [f"{'【' + p + '】' if p == phase else p}" + (f" {avg[p]:.0f}個月" if p in avg else "") for p in loop]
    out = "循環（各階段平均）：" + " → ".join(steps) + " → 再回到開頭"
    if phase not in loop or phase not in avg:
        return out
    nxt = loop[(loop.index(phase) + 1) % len(loop)]
    length = int(avg[phase] + 0.5)
    if months >= length:
        out += f"\n本階段已超過平均長度，隨時可能轉換；照循環下一階段是「{nxt}」"
    else:
        end = start + pd.DateOffset(months=length - 1)
        out += f"\n按平均概估本階段到 {end:%Y-%m} 前後結束；照循環下一階段是「{nxt}」"
    return out + "（只是概估，實際長短與順序常有出入）"


def streak(flags):
    n = 0
    for f in reversed(list(flags)):
        if not f:
            break
        n += 1
    return n


# ── 1. 台灣領先指標 ─────────────────────────────────────
def _pick(columns, *must, without=None):
    for c in columns:
        if all(m in c for m in must) and not (without and without in c):
            return c
    raise KeyError("找不到欄位: " + "/".join(must))


def _leading_from_dgbas():
    out = os.path.join(HERE, "leading_index_history_clean.csv")
    started = time.time()
    load_module("monitor_leading_indicator").fetch_and_save_data()
    if not os.path.isfile(out) or os.path.getmtime(out) < started - 2:
        raise RuntimeError("主計總處沒有回傳新資料")
    df = pd.read_csv(out, encoding="utf-8-sig", index_col=0, parse_dates=True)
    return pd.DataFrame({
        "detrend": df[_pick(df.columns, "領先指標", "不含趨勢")],
        "total": df[_pick(df.columns, "領先指標", "綜合指數", without="不含")],
    })


def _leading_from_ndc():
    url = NDC_ZIP
    try:  # 優先用資料集頁面上的現行連結
        m = re.search(r"https://ws\.ndc\.gov\.tw/Download\.ashx\?[^\"'\s<>]+icon=\.zip",
                      requests.get(NDC_PAGE, timeout=30).text)
        if m:
            url = m.group(0).replace("&amp;", "&")
    except requests.RequestException:
        pass
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for name in z.namelist():
            if not name.lower().endswith(".csv"):
                continue
            df = pd.read_csv(io.BytesIO(z.read(name)), encoding="utf-8-sig", dtype=str)
            try:
                d = _pick(df.columns, "領先指標", "不含趨勢")
                t = _pick(df.columns, "領先指標", "綜合指數", without="不含")
            except KeyError:
                continue
            ym = df.iloc[:, 0].str.extract(r"^\s*(\d{4})\D?(\d{1,2})")
            idx = pd.to_datetime(dict(year=pd.to_numeric(ym[0]), month=pd.to_numeric(ym[1]), day=1),
                                 errors="coerce")
            out = pd.DataFrame({"detrend": pd.to_numeric(df[d], errors="coerce").values,
                                "total": pd.to_numeric(df[t], errors="coerce").values}, index=idx.values)
            return out[out.index.notna()].sort_index()
    raise RuntimeError("ZIP 裡找不到領先指標欄位")


def ind_leading(key):
    errors = []
    for src, fn in (("主計總處", _leading_from_dgbas), ("國發會", _leading_from_ndc)):
        try:
            df = fn().dropna()
            if len(df) >= 13 and (datetime.now() - df.index[-1]).days < 130:
                break
            errors.append(f"{src}: 資料過舊或不足")
        except Exception as e:
            errors.append(f"{src}: {type(e).__name__} {e}")
    else:
        raise RuntimeError("；".join(errors))
    s = df["detrend"]
    diff = s.diff().dropna()
    up = diff.iloc[-1] > 0
    turned = (diff.iloc[-2] > 0) != up
    months = streak((diff > 0) == up)
    mom = (s.iloc[-1] / s.iloc[-2] - 1) * 100
    yoy = (s.iloc[-1] / s.iloc[-13] - 1) * 100
    light = "yellow" if turned else ("green" if up else "red")
    note = "本月剛轉向，需其他指標確認" if turned else f"連續{'上升' if up else '下降'} {months} 個月"
    text = f"不含趨勢指數{note}；月增 {mom:+.2f}%、年增 {yoy:+.2f}%、近6月變化 {s.iloc[-1] - s.iloc[-7]:+.2f} 點。歷史值每月會回溯修正"
    advice = "趨勢剛轉向，先等其他指標確認" if turned else ("趨勢向上，不作空" if up else "趨勢向下，不作多")
    text = f"{advice}\n{text}"
    rows = [row("leading", "台灣領先指標（不含趨勢）", s.iloc[-1], "點", s.iloc[-2], s.index[-1], light, text),
            row("leading_total", "台灣領先指標綜合指數", df["total"].iloc[-1], "點", df["total"].iloc[-2],
                df.index[-1], "gray", "對照用，不參與燈號")]
    return rows, hist("leading", s, 120) + hist("leading_total", df["total"], 120)


# ── 2、3. SOFR−IORB 與 SRF ──────────────────────────────
def ind_sofr(key):
    m = load_module("Net_Liquidity_Radar")
    d = m.get_sofr_iorb_spread(key)
    s = d["SOFR_IORB_bps"].round(2)
    days = streak(s > 0)
    v = s.iloc[-1]
    if days:
        odds = "影響通常有限" if days == 1 else (
            "未來下跌機率約 30～40%" if days <= 3 else (
                "未來下跌機率約 60%" if days <= 6 else "未來下跌機率約 80～88%"))
        light = "red" if days >= SOFR_LONG_DAYS else "yellow"
        text = (f"已連續 {days} 個交易日高於 0，{odds}\n"
                "機率是個人歷史觀察，未經統計驗證；月底、季底常有短暫尖峰")
    elif v >= SOFR_NEAR_ZERO_BPS:
        light, text = "yellow", "接近 0，開始警戒"
    else:
        light, text = "green", "低於 0，隔夜資金正常"
    return [row("sofr_iorb", "SOFR − IORB", v, "bp", s.iloc[-2], s.index[-1], light, text)], hist("sofr_iorb", s, 500)


def ind_srf(key):
    m = load_module("Net_Liquidity_Radar")
    df = m.get_fred_data("RPONTTLD", key)
    s = df["RPONTTLD"]
    v = s.iloc[-1]
    used = int((s.tail(20) > 0).sum())
    light = "red" if v > SRF_ALERT_BN else ("yellow" if v > 0 else "green")
    text = {"red": f"超過 {SRF_ALERT_BN:g}B，提高警戒", "yellow": "有使用，開始注意", "green": "目前沒有使用"}[light]
    text += f"；近20日有 {used} 天使用。月底、季底可能是正常調度"
    return [row("srf", "聯準會常備回購 SRF", v, "十億美元", s.iloc[-2], s.index[-1], light, text)], hist("srf", s, 500)


# ── 4. 庫存週期 ─────────────────────────────────────────
def ind_inventory(key):
    m = load_module("inventory_cycle_monitor")
    data, failed = m.load_all(key)
    df = m.classify(data["inv_total"], data["sales_total"])
    phase, start, _, months = m.phase_runs(df)[-1]
    light = "red" if "被動加" in phase else ("yellow" if "主動去" in phase else "green")
    last = df.iloc[-1]
    runs = m.phase_runs(df)
    text = (f"目前已 {months} 個月（{start:%Y-%m} 起）\n"
            f"{avg_text([(r[0], r[3]) for r in runs], phase)}；統計自 {runs[0][1]:%Y} 年\n"
            f"{cycle_text([(r[0], r[3]) for r in runs], INVENTORY_LOOP, phase, start, months)}\n"
            f"銷售年增 {last['sales_yoy']:+.1f}%、庫存年增 {last['inv_yoy']:+.1f}%（美國）")
    return ([row("inventory", "庫存週期", phase, "", None, df.index[-1], light, text)],
            hist("inventory_inv_yoy", df["inv_yoy"], 120) + hist("inventory_sales_yoy", df["sales_yoy"], 120))


# ── 5. CapEx 週期 ───────────────────────────────────────
def ind_capex(key):
    m = load_module("capex_cycle_monitor")
    orders, ship = m.fred_series(m.CORE_ORDERS, key), m.fred_series(m.CORE_SHIP, key)
    df = m.build_cycle(orders, ship, 3, "1999-01-01", 3)
    cur = m.make_segments(df["phase"])[-1]
    last = df.iloc[-1]
    light = {"擴張": "green", "復甦": "green", "放緩": "yellow", "收縮": "red"}[cur["phase"]]
    segs = m.make_segments(df["phase"])
    text = (f"目前已 {cur['months']} 個月（{cur['start']:%Y-%m} 起）\n"
            f"{avg_text([(x['phase'], x['months']) for x in segs], cur['phase'])}；統計自 {segs[0]['start']:%Y} 年\n"
            f"{cycle_text([(x['phase'], x['months']) for x in segs], CAPEX_LOOP, cur['phase'], cur['start'], cur['months'])}\n"
            f"訂單年增 {last['orders_yoy']:+.1f}%、出貨年增 {last['ship_yoy']:+.1f}%、差距 {last['gap']:+.1f} 百分點（美國）")
    if last["raw_phase"] != last["phase"]:
        text += f"；原始判定已轉為{last['raw_phase']}，待確認"
    rows = [row("capex", "資本支出週期", cur["phase"], "", None, df.index[-1], light, text)]
    h = hist("capex_orders_yoy", df["orders_yoy"], 120) + hist("capex_ship_yoy", df["ship_yoy"], 120)

    b2b = df["orders"] / df["ship"]
    rows.append(row("book_to_bill", "Book-to-Bill（訂單/出貨）", b2b.iloc[-1], "倍", b2b.iloc[-2],
                    b2b.index[-1], "gray", "高於 1 代表接單多於出貨；僅供觀察"))
    try:
        cov = (m.fred_series(m.UNFILLED, key).reindex(df.index) / df["ship"]).dropna()
        rows.append(row("backlog", "Backlog Coverage（未完成訂單/出貨）", cov.iloc[-1], "個月", cov.iloc[-2],
                        cov.index[-1], "gray", "手上訂單可支撐的出貨月數；僅供觀察"))
    except Exception as e:
        print(f"⚠️ Backlog Coverage 略過: {type(e).__name__}")
    return rows, h


# ── 6. FINRA 融資 / M2 ──────────────────────────────────
def ind_margin(key):
    m = load_module("margin_monitor")
    rec = m.extract_latest_finra_record(m.fetch_finra_margin_table())
    r = m.build_us_ratio_history(rec["full_table"], rec["debit_col"], key)
    s = r.set_index("date")["ratio"] * 100
    v = s.iloc[-1]
    # 一輪循環：上次跌到 MARGIN_LOW 以下之後至今
    low = s[s <= MARGIN_LOW]
    cycle = s[s.index > low.index[-1]] if len(low) else s
    peak = cycle.max() if len(cycle) else v
    if v <= MARGIN_CHEAP:
        light, text = "green", f"低於 {MARGIN_CHEAP:g}%：撿便宜的時刻"
    elif v <= MARGIN_LOW:
        light, text = "green", f"低於 {MARGIN_LOW:g}%：可以開始建倉"
    elif peak > MARGIN_HIGH and v < peak:
        peak_at = cycle.idxmax()
        light, text = "red", (f"超過 {MARGIN_HIGH:g}% 後已回落（高點 {peak:.2f}%，{peak_at:%Y-%m}）："
                              "視為泡沫已破，完全不建議作多")
    elif v > MARGIN_HIGH:
        light, text = "red", f"超過 {MARGIN_HIGH:g}%，高度警戒"
    else:
        light, text = "green", "未達警戒區"
    text += "（個人經驗門檻；FINRA 為月資料）"
    return [row("margin_m2", "美股融資餘額 / M2", v, "%", s.iloc[-2], s.index[-1], light, text)], hist("margin_m2", s, 360)


# ── 7. 灰犀牛 (LVII) ────────────────────────────────────
def ind_rhino(key):
    m = load_module("GrayRhino_Backtest_1990")
    res = m.calculate_rhino_index(m.fetch_rhino_history())
    res = res[res["stage"] != "N/A"]
    last = res.iloc[-1]
    stage = last["stage"]
    base = stage.split(" ")[0]
    light = {"S0": "green", "S1": "yellow", "S2": "yellow", "S3": "red", "S4": "red"}[base]
    warn = res["stage"].str.match(r"S[34]")
    text = {"green": "未出現警訊", "yellow": "留意階段", "red": "風險升級警訊（不是賣出訊號），請檢查其他指標"}[light]
    text += f"；近60個交易日出現警訊 {int(warn.tail(60).sum())} 天（以美股 SPY 計算）"
    return ([row("rhino", "灰犀牛指標", stage, "", res["stage"].iloc[-2], res.index[-1], light, text)],
            hist("rhino_lvii", res["LVII"], 750))


# ── 8. GASM ─────────────────────────────────────────────
def ind_gasm(key):
    m = load_module("gasm_mail_v3")
    df, health = m.fetch_data()
    res = m.calculate_gasm(df)
    if health.get("asof") is not None:
        res = res.loc[:health["asof"]]
    res = res.dropna(subset=["GASM"])
    s = res["GASM"]
    v = s.iloc[-1]
    alerts = [f"{n}日升 {v - s.iloc[-1 - n]:.1f} 點" for n, th in ((3, 5), (5, 5), (21, 10))
              if v - s.iloc[-1 - n] > th]
    light = "red" if v >= GASM_DANGER else ("yellow" if v >= GASM_CAUTION or alerts else "green")
    text = "危險" if v >= GASM_DANGER else ("注意" if v >= GASM_CAUTION else "安全")
    if alerts:
        text += "；上升過快：" + "、".join(alerts)
    n_factors = int(res["N_FACTORS"].iloc[-1])
    if n_factors < 5:
        text += f"；本次只有 {n_factors}/5 個因子有資料"
    return [row("gasm", "全球會計壓力 GASM", v, "分", s.iloc[-2], s.index[-1], light, text)], hist("gasm", s, 750)


# ── 主程式 ──────────────────────────────────────────────
# (函式, 產出的 id, 資料超過幾天視為過期)
INDICATORS = [
    (ind_leading, ["leading", "leading_total"], 130),
    (ind_sofr, ["sofr_iorb"], 7),
    (ind_srf, ["srf"], 7),
    (ind_inventory, ["inventory"], 130),
    (ind_capex, ["capex", "book_to_bill", "backlog"], 130),
    (ind_margin, ["margin_m2"], 100),
    (ind_rhino, ["rhino"], 7),
    (ind_gasm, ["gasm"], 7),
]


def read_old(path, columns):
    if os.path.isfile(path):
        try:
            return pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
        except Exception:
            pass
    return pd.DataFrame(columns=columns)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    os.chdir(HERE)
    key = fred_key()
    if not key:
        sys.exit("沒有 FRED_API_KEY（環境變數或 config.json）")

    old = {r["id"]: r for r in read_old(LATEST_CSV, COLUMNS).to_dict("records")}
    old_hist = read_old(HISTORY_CSV, ["id", "date", "value"])
    now = datetime.now(TZ)
    rows, history, failed = [], [], []

    for fn, ids, max_age in INDICATORS:
        try:
            new_rows, new_hist = fn(key)
            for r in new_rows:
                age = (now.date() - datetime.strptime(r["data_date"], "%Y-%m-%d").date()).days
                r["status"] = "stale" if age > max_age else "ok"
                r["updated_at"] = now.strftime("%Y-%m-%d %H:%M")
            rows += new_rows
            history += new_hist
            print(f"✅ {fn.__name__}")
        except (Exception, SystemExit) as e:  # 單一指標失敗不影響其他項目
            failed.append(fn.__name__)
            # 印出錯誤訊息，但先遮掉 API key（log 是公開的）
            detail = f" — {str(e).replace(key, '***')[:200]}"
            print(f"❌ {fn.__name__}: {type(e).__name__}{detail}")
            for i in ids:
                prev = old.get(i)
                if prev and prev.get("status") != "missing":
                    rows.append({**prev, "status": "stale"})
                else:
                    rows.append({"id": i, "name": i, "light": "gray", "status": "missing",
                                 "text": "資料抓取失敗", "updated_at": now.strftime("%Y-%m-%d %H:%M")})

    # 本次沒產生的走勢序列沿用舊資料
    new_hist = pd.DataFrame(history, columns=["id", "date", "value"])
    keep = old_hist[~old_hist["id"].isin(new_hist["id"].unique())]
    pd.concat([keep, new_hist]).to_csv(HISTORY_CSV, index=False, encoding="utf-8")
    pd.DataFrame(rows, columns=COLUMNS).to_csv(LATEST_CSV, index=False, encoding="utf-8")

    print(f"完成：{len(rows)} 列，失敗 {len(failed)} 項 {failed}")
    if len(failed) == len(INDICATORS):
        sys.exit(1)


if __name__ == "__main__":
    main()
