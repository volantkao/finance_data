# -*- coding: utf-8 -*-
"""
max_pain_monitor.py
每天抓 OptionCharts.io 的 $SPX「Max Pain by Expiry」表格，累積成 CSV。
設計給 GitHub Actions 跑（只用 requests + beautifulsoup4，圖表用 plotly，可選）。

輸出：
  data/max_pain_history.csv   每天 x 每個到期日一列（以 date+expiry+type 去重 upsert）
  output/max_pain_chart.html  只有設 MAKE_CHART=1（本機）才產生；GitHub Actions 不產圖、不提交

失敗時一律 exit 1，讓 Actions 顯示紅燈，避免靜默停止抓資料。
錯誤訊息只印簡短原因，不印完整頁面內容。
"""
import os
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup

URL = "https://optioncharts.io/max-pain/$SPX"
CSV_PATH = os.path.join("data", "max_pain_history.csv")
CHART_PATH = os.path.join("output", "max_pain_chart.html")
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}
COLS = ["date", "snapshot_utc", "expiry", "type", "dte", "max_pain", "price", "diff_pts", "diff_pct"]

ROW_RE = re.compile(r"([A-Z][a-z]{2} \d{1,2}, \d{4})\s+(\d+)\s*DTE\s+(weekly|monthly)", re.I)
PRICE_RE = re.compile(r"current price of \$?([\d,]+\.?\d*)")


def num(s):
    return float(s.replace(",", "").replace("$", "").replace("%", "").replace("+", ""))


def fetch_html():
    last = None
    for _ in range(3):
        try:
            r = requests.get(URL, headers=HEADERS, timeout=30)
            if r.status_code == 200 and "Max Pain by Expiry" in r.text:
                return r.text
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = type(e).__name__
    raise RuntimeError(f"抓取失敗：{last}")


def parse(html):
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    m = PRICE_RE.search(text)
    if not m:
        raise RuntimeError("找不到現價（頁面結構可能改版）")
    price = num(m.group(1))
    if not (1000 < price < 20000):
        raise RuntimeError(f"SPX 現價異常：{price}")

    rows, candidates, inconsistent = [], 0, 0
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) < 3:
            continue
        mm = ROW_RE.search(tds[0])
        if not mm:
            continue
        candidates += 1
        try:
            expiry = datetime.strptime(mm.group(1), "%b %d, %Y").strftime("%Y-%m-%d")
            max_pain = num(tds[1])
            d = re.match(r"([+-]?[\d,\.]+)\s*\(([+-]?[\d\.]+)%\)", tds[2].replace("\u2212", "-"))
            diff_pts, diff_pct = (num(d.group(1)), num(d.group(2))) if d else (max_pain - price, None)
        except (ValueError, AttributeError):
            continue
        # 交叉驗證：網站給的價差應約等於 max_pain - price
        if abs(diff_pts - (max_pain - price)) > 1.0:
            inconsistent += 1
            continue
        rows.append({
            "expiry": expiry,
            "type": mm.group(3).lower()[0],  # w / m
            "dte": int(mm.group(2)),
            "max_pain": max_pain,
            "price": price,
            "diff_pts": diff_pts,
            "diff_pct": diff_pct if diff_pct is not None else round((max_pain / price - 1) * 100, 2),
        })

    df = pd.DataFrame(rows)
    if len(df):
        dup = int(df.duplicated(subset=["expiry", "type"]).sum())
        if dup:
            print(f"[max_pain_monitor] 警告：本次快照有 {dup} 列 expiry+type 重複，已保留最後一筆")
            df = df.drop_duplicates(subset=["expiry", "type"], keep="last")
    ok = len(df)
    print(f"[max_pain_monitor] 候選列 {candidates}｜成功 {ok}｜價差不一致 {inconsistent}")
    if ok < 10:
        raise RuntimeError(f"只解析到 {ok} 列，頁面結構可能改版")
    if candidates and (candidates - ok) / candidates > 0.10:
        raise RuntimeError(f"解析失敗比例過高：候選 {candidates}、成功 {ok}、價差不一致 {inconsistent}")
    return df


def upsert(df_new, today):
    df_new = df_new.copy()
    df_new.insert(0, "date", today)
    df_new.insert(1, "snapshot_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    os.makedirs("data", exist_ok=True)
    if os.path.exists(CSV_PATH):
        old = pd.read_csv(CSV_PATH, dtype={"date": str, "expiry": str, "type": str})
        df = pd.concat([old, df_new], ignore_index=True)
    else:
        df = df_new
    df = (df.drop_duplicates(subset=["date", "expiry", "type"], keep="last")
            .sort_values(["date", "expiry", "type"])[COLS])
    df.to_csv(CSV_PATH, index=False, encoding="utf-8")
    return df


def make_chart(df):
    """最近到期日（當日 DTE 最小者）的 Max Pain 與現價。"""
    if df["date"].nunique() < 2:
        return
    try:
        import plotly.graph_objects as go
    except ImportError:
        return
    near = (df.sort_values(["date", "dte"]).groupby("date", as_index=False).first())
    px = df.groupby("date", as_index=False)["price"].first()
    BG = "#4A4F54"  # 鐵灰色
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=px["date"], y=px["price"], name="SPX 現價",
                             line=dict(color="#FFD54A", width=2)))
    fig.add_trace(go.Scatter(x=near["date"], y=near["max_pain"], name="最近到期 Max Pain",
                             line=dict(color="#4FC3F7", width=2), mode="lines+markers"))
    fig.update_layout(title="SPX 最近到期 Max Pain vs 現價", paper_bgcolor=BG, plot_bgcolor=BG,
                      font=dict(color="#F2F2F2"), legend=dict(orientation="h"),
                      xaxis=dict(gridcolor="#6A7076"), yaxis=dict(gridcolor="#6A7076"))
    os.makedirs("output", exist_ok=True)
    fig.write_html(CHART_PATH, include_plotlyjs="cdn")


def main():
    today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    try:
        df_new = parse(fetch_html())
    except Exception as e:
        print(f"[max_pain_monitor] 失敗：{e}")
        sys.exit(1)
    df = upsert(df_new, today)
    if os.environ.get("MAKE_CHART") == "1":  # 預設不產圖；只在本機手動看圖時才開
        make_chart(df)
    n = df_new.sort_values("dte").iloc[0]
    print(f"[max_pain_monitor] {today} 現價 {n['price']:.2f}｜最近到期 {n['expiry']}"
          f"({n['type']}) Max Pain {n['max_pain']:.0f}（{n['diff_pct']:+.2f}%）｜"
          f"本日 {len(df_new)} 列，累計 {len(df)} 列 / {df['date'].nunique()} 天")


if __name__ == "__main__":
    main()
