#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
margin_monitor.py
------------------
監控兩個市場的融資（Margin Debt）餘額，並分別除以該國 M2 貨幣總計數算出比值，
另外還會畫出可縮放的歷史趨勢圖（S&P500 / 台灣加權指數 疊加融資餘額對M2比值），
並可在每次執行後把文字報告寄到你的信箱。

資料來源：
1. 台灣 TWSE 每日「融資金額」餘額: https://www.twse.com.tw/exchangeReport/MI_MARGN
   台灣 M2（中央銀行 CSV）: https://www.cbc.gov.tw/public/data/EBOOKXLS/019_EF17_A4L.csv
2. 美國 FINRA 每月「Customer Margin Debt」餘額:
   https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics
   美國 M2: FRED 系列 M2SL（需要免費的 FRED API Key）
3. S&P500 (^GSPC) / 台灣加權指數 (^TWII)：Yahoo Finance chart API（不需 API Key）
4. 台灣「大盤融資維持率」（整戶擔保維持率）：證交所臺股儀表板後端 API（2026/9/23 起公布）
   https://www.twse.com.tw/rwd/zh/marginTrading/BFIJ3U        （最新一筆，欄位 keepRate）
   https://www.twse.com.tw/rwd/zh/marginTrading/BFIJ3U_TREND  （官方近 5 個交易日，用來補漏）

安裝需求:
    pip install requests pandas openpyxl plotly

設定檔 config.json（放在跟這支程式同一個資料夾，utf-8 編碼）：
{
    "FRED_API_KEY": "...",
    "EMAIL_SETTINGS": {
        "ALERT_EMAIL": "收件信箱",
        "SENDER_EMAIL": "寄件信箱",
        "SMTP_SERVER": "smtp.gmail.com",
        "SMTP_PORT": 587,
        "SMTP_USERNAME": "寄件信箱",
        "SMTP_PASSWORD": "應用程式密碼"
    }
}
（FMP_API_KEY / EIA_API_KEY / ALPHAVANTAGE_API_KEY / finmindtrade_API_KEY 目前保留給未來擴充用，
  這支程式目前不會用到，可以留著沒關係。）

使用範例:
    python margin_monitor.py                        # 抓一次，印出結果、畫圖、寄信
    python margin_monitor.py --debug                # 除錯模式
    python margin_monitor.py --skip-m2               # 只監控融資餘額，不算 M2 比值
    python margin_monitor.py --no-chart --no-email   # 只想看文字結果，不畫圖不寄信
    python margin_monitor.py --tw-backfill-days 365  # 回補台灣過去一年的每日歷史資料（較慢）
    python margin_monitor.py --loop --interval 3600  # 每小時跑一次
    python margin_monitor.py --tw-mr-manual 180.21 --tw-mr-date 2026-10-29   # 手動補一筆台灣維持率
    python margin_monitor.py --tw-mr-import my_history.csv                   # 匯入維持率歷史 CSV（日期,維持率）
    python margin_monitor.py --skip-tw-mr            # 不處理台灣維持率
    python margin_monitor.py --skip-tech             # 不算 KD/MACD 交叉
    python margin_monitor.py --tech-symbols ^TWII,^GSPC,^IXIC   # 指定要算 KD/MACD 的指數
    python margin_monitor.py --trend-view bearish   # 趨勢濾網段落加上「與你的觀點是否一致」提醒 (bearish/neutral/bullish)
    python margin_monitor.py --skip-trend           # 不產生信末的「價格趨勢濾網現況」段落
    # 也可在 config.json 加 "TREND_VIEW": "bearish" 當預設(bearish/neutral/bullish)
"""

import argparse
import json
import logging
import os
import re
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import StringIO

import pandas as pd
import requests

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, "data")
TW_CSV = os.path.join(DATA_DIR, "tw_margin_balance.csv")
US_CSV = os.path.join(DATA_DIR, "finra_margin_balance.csv")
TW_M2_HISTORY_CSV = os.path.join(DATA_DIR, "tw_m2_history.csv")
TW_MR_CSV = os.path.join(DATA_DIR, "tw_maintenance_ratio.csv")
TWSE_MR_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/BFIJ3U"
TWSE_MR_TREND_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/BFIJ3U_TREND"
DEFAULT_TW_M2_SEED_JSON = os.path.join(DATA_DIR, "tw_M2.json")
TW_WORKING_CAPITAL_CSV_URL = "https://finance-data.pages.dev/taiwan_working_capital_loans.csv"
DEFAULT_CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
DEFAULT_CHART_PATH = os.path.join(DATA_DIR, "trend_chart.html")

TWSE_URL = "https://www.twse.com.tw/exchangeReport/MI_MARGN"
FINRA_XLSX_URL = "https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx"
CBC_M2_CSV_URL = "https://www.cbc.gov.tw/public/data/EBOOKXLS/019_EF17_A4L.csv"
FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("margin_monitor")

SCRIPT_VERSION = "2026-12-07c"


def _utc_dt(ts):
    """等同舊的 datetime.utcfromtimestamp(ts)（回傳無時區的 UTC 時間），但不會觸發 Python 3.12+ 的棄用警告"""
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)


def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def to_number(s):
    """把 '216,535,926' 這種字串轉成 int"""
    if s is None:
        return None
    s = str(s).replace(",", "").strip()
    if s in ("", "-", "--"):
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def load_config(path: str) -> dict:
    if not path or not os.path.exists(path):
        log.warning("找不到設定檔 %s，將略過 FRED_API_KEY / Email 相關功能（可用 --config 指定路徑）", path)
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:      # utf-8-sig: 也容許記事本存檔時帶的 BOM
            text = f.read()
        return json.loads(text)
    except json.JSONDecodeError as e:
        lines = text.splitlines()
        shown = []
        for ln in range(max(1, e.lineno - 1), min(len(lines), e.lineno) + 1):
            # 密碼/金鑰不要印在 log 裡: 只遮蔽「冒號後面的字串值」，保留欄位名稱與結構，才看得出哪裡漏了逗號
            masked = re.sub(r'(:\s*")[^"]*(")', r'\1***\2', lines[ln - 1].rstrip())
            shown.append(f"    第 {ln} 行: {masked}")
        log.error("讀取設定檔 %s 失敗: %s\n%s\n    常見原因: 上一行結尾漏了逗號 ','、多了最後一個逗號、或用了全形引號。"
                  "可貼到 https://jsonlint.com 檢查（貼之前請先把金鑰與密碼換成 xxx）。", path, e, "\n".join(shown))
        return {}
    except Exception as e:
        log.error("讀取設定檔 %s 失敗: %s", path, e)
        return {}


# ---------------------------------------------------------------------------
# 台灣 TWSE 融資餘額
# ---------------------------------------------------------------------------

def fetch_tw_margin_for_date(date: datetime, debug: bool = False):
    """抓取指定日期的台灣「信用交易統計」資料，回傳 dict 或 None（非交易日/查無資料）"""
    date_str = date.strftime("%Y%m%d")
    params = {"response": "json", "date": date_str, "selectType": "MS"}
    resp = requests.get(TWSE_URL, params=params, headers=HEADERS, timeout=15)

    if debug:
        log.info("[TW debug] GET %s params=%s -> HTTP %s", TWSE_URL, params, resp.status_code)
        log.info("[TW debug] raw body (前500字): %s", resp.text[:500])

    resp.raise_for_status()
    data = resp.json()

    if debug:
        log.info("[TW debug] stat=%r, top-level keys=%s", data.get("stat"), list(data.keys()))

    if data.get("stat") != "OK":
        return None

    # TWSE 在 2026 年改版後，回傳格式從 creditFields/creditList
    # 改成用 "tables" 陣列包住 fields/data，這裡兩種格式都相容處理。
    # tables 陣列中可能包含空的 {}（例如個股明細表在 selectType=MS 時是空的），
    # 這裡改成找「第一個真的有 fields/data 的 table」，而不是死板地只看 tables[0]。
    fields, rows = None, None
    if "tables" in data and data["tables"]:
        for t in data["tables"]:
            if t.get("fields") and t.get("data"):
                fields = t.get("fields")
                rows = t.get("data")
                break
    elif "creditFields" in data:
        fields = data.get("creditFields")
        rows = data.get("creditList")

    if debug:
        log.info("[TW debug] parsed fields=%s, row_count=%s", fields, len(rows) if rows else 0)

    if not fields or not rows:
        return None

    idx_today = fields.index("今日餘額") if "今日餘額" in fields else -1
    idx_prev = fields.index("前日餘額") if "前日餘額" in fields else -2

    balance_row = None
    for row in rows:
        if row and "融資金額" in row[0]:
            balance_row = row
            break

    if balance_row is None:
        return None

    today_thousand_ntd = to_number(balance_row[idx_today])
    prev_thousand_ntd = to_number(balance_row[idx_prev])

    return {
        "date": date.strftime("%Y-%m-%d"),
        "tw_margin_balance_thousand_ntd": today_thousand_ntd,
        "tw_margin_balance_prev_thousand_ntd": prev_thousand_ntd,
    }


def fetch_latest_tw_margin(max_lookback_days: int = 10, debug: bool = False):
    """從今天開始往前找，直到抓到有效交易日資料為止（跳過假日/尚未公布的當天）"""
    d = datetime.now()
    for _ in range(max_lookback_days):
        try:
            result = fetch_tw_margin_for_date(d, debug=debug)
        except Exception as e:
            log.warning("抓取台灣資料失敗 (%s): %s", d.strftime("%Y-%m-%d"), e)
            result = None
        if result is not None:
            return result
        d -= timedelta(days=1)
    return None


def update_tw_csv(record: dict):
    ensure_data_dir()
    if os.path.exists(TW_CSV):
        df = pd.read_csv(TW_CSV)
    else:
        df = pd.DataFrame(columns=list(record.keys()))

    if record["date"] not in df["date"].astype(str).values:
        df = pd.concat([df, pd.DataFrame([record])], ignore_index=True)
        df = df.sort_values("date").drop_duplicates(subset="date", keep="last")
        df.to_csv(TW_CSV, index=False)
    else:
        df = df.set_index("date")
        for k, v in record.items():
            if k == "date":
                continue
            df.loc[record["date"], k] = v
        df = df.reset_index().sort_values("date")
        df.to_csv(TW_CSV, index=False)

    return df


def backfill_tw_history(days: int, debug: bool = False, sleep_sec: float = 0.3):
    """回補台灣過去 N 天的每日融資餘額歷史（TWSE 沒有一次撈歷史區間的 API，只能一天一天問）"""
    if days <= 0:
        return
    log.info("開始回補台灣融資歷史資料，最多 %d 天，每筆間隔 %.1f 秒，請耐心等候...", days, sleep_sec)
    ensure_data_dir()
    existing = set()
    if os.path.exists(TW_CSV):
        existing = set(pd.read_csv(TW_CSV)["date"].astype(str))

    d = datetime.now()
    fetched = 0
    for i in range(days):
        date_str = d.strftime("%Y-%m-%d")
        if date_str not in existing:
            try:
                rec = fetch_tw_margin_for_date(d, debug=debug)
            except Exception as e:
                rec = None
                if debug:
                    log.warning("回補 %s 失敗: %s", date_str, e)
            if rec is not None:
                update_tw_csv(rec)
                fetched += 1
                if fetched % 50 == 0:
                    log.info("已回補 %d 筆歷史資料...", fetched)
            time.sleep(sleep_sec)
        d -= timedelta(days=1)

    log.info("台灣歷史資料回補完成，本次新增 %d 筆", fetched)


# ---------------------------------------------------------------------------
# 台灣 M2（中央銀行 CSV）
# ---------------------------------------------------------------------------

def fetch_taiwan_m2_history():
    """下載並解析央行 M2 CSV，回傳一個以日期為 index 的 DataFrame（單位：十億元 NTD）"""
    log.info("下載央行 M2 CSV: %s", CBC_M2_CSV_URL)
    response = requests.get(CBC_M2_CSV_URL, headers=HEADERS, timeout=15, verify=False)
    response.raise_for_status()
    try:
        content = response.content.decode("big5", errors="ignore")
    except Exception:
        content = response.content.decode("utf-8", errors="ignore")

    df = pd.read_csv(StringIO(content), header=None)

    m2_col_idx = -1
    for r in range(min(20, len(df))):
        for c in range(len(df.columns)):
            cell_val = str(df.iloc[r, c])
            if "M2" in cell_val and c > 5:
                m2_col_idx = c
                break
        if m2_col_idx != -1:
            break
    if m2_col_idx == -1:
        m2_col_idx = 17

    data_list = []
    current_roc_year = None
    start_row = 10
    for r in range(start_row, len(df)):
        try:
            raw_date = str(df.iloc[r, 0]).strip()
            raw_val = str(df.iloc[r, m2_col_idx]).replace(",", "").strip()
            if not raw_date or raw_date == "nan":
                continue
            if not raw_val or raw_val in ("--", "nan") or "M2" in raw_val:
                continue

            clean_date = re.sub(r"[a-zA-Z]", "", raw_date).strip()
            parts = clean_date.split()
            if len(parts) == 2:
                current_roc_year = int(parts[0])
                month = int(parts[1])
            elif len(parts) == 1:
                if current_roc_year is None:
                    continue
                month = int(parts[0])
            else:
                continue

            if month < 1 or month > 12:
                continue
            ad_year = current_roc_year + 1911
            dt = datetime(ad_year, month, 1)
            val = float(raw_val) / 1000  # 百萬元 -> 十億元
            data_list.append({"date": dt, "value": val})
        except Exception:
            continue

    if not data_list:
        return None

    df_m2 = pd.DataFrame(data_list).sort_values("date").reset_index(drop=True)
    return df_m2


def fetch_taiwan_m2_latest():
    """回傳 (最新M2值(十億元NTD), 對應年月字串)，抓不到回傳 (None, None)"""
    try:
        hist = fetch_taiwan_m2_history()
    except requests.RequestException as e:
        log.warning("抓取台灣 M2 失敗: %s", e)
        return None, None
    if hist is None or hist.empty:
        return None, None
    last = hist.iloc[-1]
    return float(last["value"]), last["date"].strftime("%Y-%m")


# ---------------------------------------------------------------------------
# 台灣 全市場擔保維持率（證交所「臺股儀表板」官方數據，整戶=融資+融券合併，上市+上櫃）
# ---------------------------------------------------------------------------
# 注意：這是「官方整戶」數字，跟民間平台用融資餘額/市值回推的「推估維持率」口徑不同，
# 兩者不能直接比較（2026/7 兩者曾差約 30 個百分點）。本程式只存官方口徑。
# 儀表板上線時間短，歷史資料有限，所以每次執行都會把最新值累積到 data/tw_maintenance_ratio.csv。

TW_MR_LEGAL_CALL_PCT = 130.0   # 法定追繳門檻（整戶）
TW_MR_ORIGINAL_PCT = 166.0     # 原始擔保維持率（約 6 成融資的起點，證交所說明時用來對照）

_MR_COLUMNS = ["date", "maintenance_ratio_pct", "source"]


def _is_date_key(key) -> bool:
    k = str(key).lower()
    return any(h in k for h in ("date", "日期", "ymd"))


def _key_matches(key, pin=None) -> bool:
    """判斷某個欄位名稱是不是「維持率」。有指定 pin 時只看 pin；否則排除「不限用途」那條（那是另一個指標）。"""
    k = str(key)
    if pin:
        return pin in k
    kl = k.lower()
    if "不限用途" in k or "unlimited" in kl:
        return False
    return "維持率" in k or "maintenance" in kl


def _best_ratio_key(keys, pin=None):
    """多個候選時（例如 上市/上櫃/全市場 各一欄），優先挑含「全市場」的那個。"""
    cands = [k for k in keys if _key_matches(k, pin)]
    if not cands:
        return None
    for pref in ("全市場", "all", "total"):
        for k in cands:
            if pref in str(k).lower():
                return k
    return cands[0]


def _parse_any_date(value):
    """支援 2026-10-29 / 2026/10/29 / 20261029 / 民國 115/10/29 / 1151029 / 115年10月29日 / epoch"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v > 1e12:
            return pd.Timestamp(v, unit="ms").normalize()
        if v > 1e9:
            return pd.Timestamp(v, unit="s").normalize()
        value = str(int(v))
    s = str(value).strip()
    if not s:
        return None
    m = re.match(r"^(\d{2,4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})", s)
    if not m:
        m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s) or re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    if y < 1911:
        y += 1911
    try:
        return pd.Timestamp(datetime(y, mo, d))
    except ValueError:
        return None


def _parse_ratio_pct(value):
    """轉成「百分比數字」(例如 180.21)。1.8021 這種比值會自動 x100；不在 50~1000 的視為不合理丟掉。"""
    if value is None or isinstance(value, bool):
        return None
    s = str(value).replace(",", "").replace("%", "").strip()
    try:
        v = float(s)
    except ValueError:
        return None
    if 0.5 <= v <= 5:
        v *= 100
    if 50 <= v <= 1000:
        return round(v, 2)
    return None


def _read_text_file(path: str) -> str:
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "big5", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _records_from_csv_text(text: str, pin=None, source="csv") -> list:
    """CSV 至少要有「日期」與「維持率」兩欄；欄名認不出來時，退而求其次用第 1、2 欄。"""
    df = pd.read_csv(StringIO(text))
    cols = list(df.columns)
    if len(cols) < 2:
        return []
    dcol = next((c for c in cols if _is_date_key(c)), cols[0])
    rcol = _best_ratio_key([c for c in cols if c != dcol], pin) or next(c for c in cols if c != dcol)
    out = {}
    for _, row in df.iterrows():
        d, r = _parse_any_date(row[dcol]), _parse_ratio_pct(row[rcol])
        if d is not None and r is not None:
            out[d] = r
    log.info("CSV 匯入：日期欄=%r、維持率欄=%r，解析出 %d 筆", dcol, rcol, len(out))
    return [{"date": d.strftime("%Y-%m-%d"), "maintenance_ratio_pct": r, "source": source}
            for d, r in sorted(out.items())]


def fetch_tw_maintenance_twse(debug: bool = False) -> list:
    """從證交所臺股儀表板後端 API 抓最新一筆 + 官方近 5 個交易日趨勢（用來補漏），回傳 records list。
    keepRate 即「大盤融資維持率（整戶擔保維持率）」。API 欄位：
      date(YYYYMMDD), keepRate, belowAccNum(低於130%戶數), callAccNum(追繳戶數), callAmt(追繳金額),
      exeAccNum(處分戶數), exeAmt(處分金額), marginAccNum(信用交易戶數), marginAccRate, crdAmt"""
    def _get(url):
        resp = requests.get(url, params={"response": "json"}, headers=HEADERS, timeout=20)
        if debug:
            log.info("[TW-MR debug] GET %s -> HTTP %s: %s", url, resp.status_code, resp.text[:400])
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("stat") != "OK":
            raise RuntimeError(f"TWSE API stat={payload.get('stat')!r}")
        return payload

    def _to_record(row: dict, source: str):
        d = _parse_any_date(row.get("date"))
        r = _parse_ratio_pct(row.get("keepRate"))
        if d is None or r is None:
            return None
        rec = {"date": d.strftime("%Y-%m-%d"), "maintenance_ratio_pct": r, "source": source}
        for api_key, col in (("belowAccNum", "below_acc_num"), ("callAccNum", "call_acc_num"),
                             ("callAmt", "call_amt"), ("exeAccNum", "exe_acc_num"), ("exeAmt", "exe_amt"),
                             ("marginAccNum", "margin_acc_num"), ("marginAccRate", "margin_acc_rate")):
            if row.get(api_key) not in (None, ""):
                rec[col] = row[api_key]
        return rec

    records = []
    try:  # 趨勢只有 date/keepRate，失敗不影響最新值
        for row in _get(TWSE_MR_TREND_URL).get("data", []):
            rec = _to_record(row, "twse_trend")
            if rec:
                records.append(rec)
    except Exception as e:
        log.warning("抓取維持率近5日趨勢失敗（略過，仍會抓最新值）: %s", e)

    latest = _get(TWSE_MR_URL)
    rec = _to_record(latest, "twse_dashboard")
    if rec is None:
        raise RuntimeError(f"API 回應沒有可用的 date/keepRate: {latest}")
    records.append(rec)  # 最新值放最後，同一天以它為準（含追繳等完整欄位）
    return records


def load_tw_mr_history() -> pd.DataFrame:
    if not os.path.exists(TW_MR_CSV):
        return pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"),
                             "maintenance_ratio_pct": pd.Series(dtype="float64"),
                             "source": pd.Series(dtype="object")})
    df = pd.read_csv(TW_MR_CSV, parse_dates=["date"])
    return df.sort_values("date").reset_index(drop=True)


def save_tw_mr_records(records: list) -> pd.DataFrame:
    """把新資料併進 data/tw_maintenance_ratio.csv（同一天以後寫入者為準），回傳完整歷史"""
    old = load_tw_mr_history()
    if not records:
        return old
    ensure_data_dir()
    new = pd.DataFrame(records)
    new["date"] = pd.to_datetime(new["date"])
    df = new if old.empty else pd.concat([old, new], ignore_index=True)
    # 同一天以後寫入者為準，但後寫入者沒有的欄位（例如趨勢只有維持率）沿用先前已有的值
    df = df.sort_values("date", kind="stable").groupby("date", as_index=False).last()
    df = df.sort_values("date").reset_index(drop=True)
    df.to_csv(TW_MR_CSV, index=False, date_format="%Y-%m-%d")
    log.info("台灣全市場擔保維持率歷史已更新，共 %d 筆，存於 %s", len(df), TW_MR_CSV)
    return df


def update_tw_maintenance(args, config: dict) -> pd.DataFrame:
    """依序處理：CSV 匯入 → 證交所官方 API → 手動輸入（同一天後者覆蓋前者），回傳完整歷史 DataFrame"""
    records = []

    if args.tw_mr_import:
        try:
            records += _records_from_csv_text(_read_text_file(args.tw_mr_import), None, "csv_import")
        except Exception as e:
            log.error("匯入維持率 CSV (%s) 失敗: %s", args.tw_mr_import, e)

    try:
        fetched = fetch_tw_maintenance_twse(debug=args.debug)
        log.info("從證交所 API 取得台灣維持率 %d 筆", len(fetched))
        records += fetched
    except Exception as e:
        log.warning("抓取台灣大盤融資維持率失敗，改顯示本機已累積的歷史: %s", e)

    if args.tw_mr_manual is not None:
        d = _parse_any_date(args.tw_mr_date) if args.tw_mr_date else pd.Timestamp(datetime.now().date())
        r = _parse_ratio_pct(args.tw_mr_manual)
        if d is None or r is None:
            log.error("--tw-mr-manual / --tw-mr-date 格式不正確（維持率需介於 50~1000，日期例如 2026-10-29）")
        else:
            records.append({"date": d.strftime("%Y-%m-%d"), "maintenance_ratio_pct": r, "source": "manual"})

    return save_tw_mr_records(records)


def report_tw_maintenance(df: pd.DataFrame, alert_below: float = 150.0, warn_below: float = 160.0,
                          z_min: int = 60) -> list:
    lines = ["", "=== 台灣 大盤融資維持率（整戶擔保維持率，證交所臺股儀表板 API）==="]
    if df is None or df.empty:
        lines.append("目前沒有資料（證交所 API 可能暫時無法連線）。可用 --tw-mr-manual 180.21 手動補一筆、"
                     "--tw-mr-import 匯入歷史 CSV。")
        for line in lines:
            print(line)
        return lines

    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else None
    ratio = float(last["maintenance_ratio_pct"])
    last_date = pd.Timestamp(last["date"])

    lines.append(f"日期: {last_date.strftime('%Y-%m-%d')}")
    lines.append(f"整戶擔保維持率: {ratio:.2f}%")
    if prev is not None:
        diff = ratio - float(prev["maintenance_ratio_pct"])
        arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "-")
        lines.append(f"較上一筆 ({pd.Timestamp(prev['date']).strftime('%Y-%m-%d')}): {arrow} {diff:+.2f} 個百分點")
    lines.append(f"距法定追繳線 {TW_MR_LEGAL_CALL_PCT:.0f}%: {ratio - TW_MR_LEGAL_CALL_PCT:+.2f} 個百分點"
                 f"（對照：原始擔保維持率約 {TW_MR_ORIGINAL_PCT:.0f}%）")

    def _num(v):
        return float(v) if v is not None and pd.notna(v) and str(v).strip() != "" else None
    for col, label, unit in (("below_acc_num", "整戶低於 130% 戶數", "戶"), ("call_acc_num", "追繳戶數", "戶"),
                             ("call_amt", "追繳金額", "元"), ("exe_acc_num", "處分戶數", "戶"),
                             ("exe_amt", "處分金額", "元")):
        v = _num(last.get(col)) if col in df.columns else None
        if v is not None:
            lines.append(f"{label}: {v:,.0f} {unit}")

    tail = df.tail(20)
    if len(tail) >= 3:
        hi = tail.loc[tail["maintenance_ratio_pct"].idxmax()]
        lo = tail.loc[tail["maintenance_ratio_pct"].idxmin()]
        lines.append(f"近 {len(tail)} 筆區間: 最高 {hi['maintenance_ratio_pct']:.2f}% "
                     f"({pd.Timestamp(hi['date']).strftime('%m-%d')})，最低 {lo['maintenance_ratio_pct']:.2f}% "
                     f"({pd.Timestamp(lo['date']).strftime('%m-%d')})")

    # Z 值：用累積的全部歷史（跟其他區塊一致的全樣本算法）。樣本數不足 z_min 筆時只顯示累積進度，
    # 因為樣本太少、又只涵蓋近期行情，平均與標準差沒有代表性，算出來的 Z 容易誤導。
    n = len(df)
    if n >= z_min:
        z_all = zscore_of_series(df["maintenance_ratio_pct"].astype(float))
        mean, std = df["maintenance_ratio_pct"].mean(), df["maintenance_ratio_pct"].std()
        lines.append(f"維持率 Z 值 (全樣本 {n} 筆, {pd.Timestamp(df['date'].iloc[0]).strftime('%Y-%m-%d')}~今): "
                     f"{z_all.iloc[-1]:+.2f}（平均 {mean:.2f}%，標準差 {std:.2f}）")
        lines.append("(Z 為負代表比累積期間的平均更低、槓桿壓力較大；樣本只涵蓋儀表板上線後的期間，"
                     "僅供參考，不是統計檢定或投資建議)")
    else:
        lines.append(f"維持率 Z 值: 資料累積中 ({n}/{z_min} 筆)，達到 {z_min} 筆後自動計算")

    if ratio < TW_MR_LEGAL_CALL_PCT:
        lines.append(f"🔴 評語: 低於法定追繳線 {TW_MR_LEGAL_CALL_PCT:.0f}%，市場平均已進入追繳區。")
    elif ratio < alert_below:
        lines.append(f"⚠️ 警示: 維持率 {ratio:.2f}% 低於自訂警示門檻 {alert_below:.0f}%，槓桿壓力明顯升高。")
    elif ratio < warn_below:
        lines.append(f"🟡 評語: 維持率介於 {alert_below:.0f}%~{warn_below:.0f}%，屬警戒區間，部分帳戶可能接近追繳線。")
    else:
        lines.append(f"⚪ 評語: 維持率高於 {warn_below:.0f}%，相對健康。")
    lines.append("(註: 這是全市場「平均」，個別帳戶仍可能低於 130%；分級門檻是自訂經驗法則，非官方標準，"
                 "不構成投資建議。民間平台用融資餘額回推的「推估維持率」口徑不同，數字會明顯偏低，請勿與本數字直接比較)")

    age_days = (pd.Timestamp.now().normalize() - last_date).days
    if age_days > 7:
        lines.append(f"⚠️ 最新一筆已是 {age_days} 天前，可能尚未更新（若 API 連線失敗，這裡只會顯示本機累積的資料）")

    for line in lines:
        print(line)
    return lines


# ---------------------------------------------------------------------------
# 美國 FINRA 融資餘額
# ---------------------------------------------------------------------------

def fetch_finra_margin_table(debug: bool = False) -> pd.DataFrame:
    """下載並解析 FINRA Margin Statistics Excel，回傳整理過的 DataFrame"""
    raw = pd.read_excel(FINRA_XLSX_URL, sheet_name=0, header=None)

    header_row_idx = None
    for i in range(min(15, len(raw))):
        row_text = raw.iloc[i].astype(str).str.lower()
        if row_text.str.contains("debit").any():
            header_row_idx = i
            break

    if header_row_idx is None:
        raise RuntimeError(
            "無法在 FINRA Excel 檔中找到表頭列（含 'Debit' 字樣），"
            "檔案格式可能已變動，請用 --debug 檢查原始內容。"
        )

    df = pd.read_excel(FINRA_XLSX_URL, sheet_name=0, header=header_row_idx)
    df.columns = [str(c).strip() for c in df.columns]
    df = df.dropna(how="all")

    if debug:
        log.info("FINRA 檔案欄位: %s", list(df.columns))
        log.info(df.tail(5).to_string())

    return df


def extract_latest_finra_record(df: pd.DataFrame) -> dict:
    """從 FINRA 表格中找出日期欄與 Debit Balance 欄，回傳最新一筆（單位：百萬美元）"""
    debit_col = next((c for c in df.columns if "debit" in c.lower()), None)
    if debit_col is None:
        raise RuntimeError("找不到 Debit Balance 欄位")

    year_col = next((c for c in df.columns if c.lower().strip() == "year"), None)
    month_col = next((c for c in df.columns if c.lower().strip() == "month"), None)
    date_col = next((c for c in df.columns if "date" in c.lower() or "month" in c.lower()), None)

    df = df.copy()
    df[debit_col] = pd.to_numeric(df[debit_col], errors="coerce")
    df = df.dropna(subset=[debit_col])

    if year_col and month_col:
        period_str = df[year_col].astype(int).astype(str) + "-" + df[month_col].astype(str).str.zfill(2)
        df["_period"] = pd.to_datetime(period_str, format="%Y-%m", errors="coerce")
    elif date_col:
        df["_period"] = pd.to_datetime(df[date_col].astype(str), errors="coerce")
    else:
        df["_period"] = pd.to_datetime(pd.RangeIndex(len(df)), unit="D", origin="1970-01-01")

    df = df.dropna(subset=["_period"])
    # FINRA 官方 Excel 的列順序其實是「新到舊」，不能直接假設最後一列是最新資料，
    # 這裡改成依真正日期排序（舊到新）後再取最後一筆。
    df = df.sort_values("_period")
    df["_date_str"] = df["_period"].dt.strftime("%Y-%m")
    df["_debit_col_name"] = debit_col

    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else None

    return {
        "date": last["_date_str"],
        "finra_margin_debit_balance_million_usd": float(last[debit_col]),
        "finra_margin_debit_balance_prev_million_usd": float(prev[debit_col]) if prev is not None else None,
        "debit_col": debit_col,
        "full_table": df,
    }


def update_us_csv(df_full: pd.DataFrame):
    ensure_data_dir()
    keep_cols = [c for c in df_full.columns if not c.startswith("_")]
    df_full[keep_cols + ["_date_str"]].to_csv(US_CSV, index=False)
    log.info("FINRA 歷史資料已更新，共 %d 筆，存於 %s", len(df_full), US_CSV)


# ---------------------------------------------------------------------------
# 美國 M2（FRED M2SL）
# ---------------------------------------------------------------------------

def fetch_fred_series_history(series_id: str, fred_api_key: str, start: str = "1959-01-01") -> pd.DataFrame:
    """回傳完整歷史 DataFrame(date, value)，FRED 抓不到回傳空 DataFrame"""
    if not fred_api_key:
        return pd.DataFrame(columns=["date", "value"])
    params = {
        "series_id": series_id,
        "api_key": fred_api_key,
        "file_type": "json",
        "observation_start": start,
    }
    try:
        resp = requests.get(FRED_URL, params=params, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        rows = []
        for obs in data.get("observations", []):
            if obs["value"] != ".":
                rows.append({"date": pd.to_datetime(obs["date"]), "value": float(obs["value"])})
        return pd.DataFrame(rows)
    except Exception as e:
        log.warning("抓取 FRED 系列 %s 失敗: %s", series_id, e)
        return pd.DataFrame(columns=["date", "value"])


def fetch_us_m2_latest(fred_api_key: str):
    """回傳 (最新M2值(十億美元), 對應日期字串)，沒有 API Key 或抓取失敗回傳 (None, None)"""
    hist = fetch_fred_series_history("M2SL", fred_api_key, start=(datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d"))
    if hist.empty:
        return None, None
    last = hist.sort_values("date").iloc[-1]
    return float(last["value"]), last["date"].strftime("%Y-%m")


# ---------------------------------------------------------------------------
# 大盤指數歷史（S&P500 / 台灣加權指數），透過 Yahoo Finance chart API
# ---------------------------------------------------------------------------

def fetch_yahoo_monthly_history(symbol: str, range_str: str = "max") -> pd.DataFrame:
    """回傳月頻的收盤價歷史 DataFrame(date, close)，抓不到回傳空 DataFrame"""
    url = YAHOO_CHART_URL.format(symbol=symbol)
    params = {"interval": "1mo", "range": range_str}
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        result = data.get("chart", {}).get("result")
        if not result:
            return pd.DataFrame(columns=["date", "close"])
        result0 = result[0]
        ts = result0.get("timestamp", [])
        closes = result0.get("indicators", {}).get("quote", [{}])[0].get("close", [])
        rows = []
        for t, c in zip(ts, closes):
            if c is None:
                continue
            rows.append({"date": _utc_dt(t), "close": float(c)})
        df = pd.DataFrame(rows)
        if not df.empty:
            df["date"] = pd.to_datetime(df["date"]).dt.to_period("M").dt.to_timestamp()
            df = df.groupby("date", as_index=False)["close"].last()
        return df
    except Exception as e:
        log.warning("抓取 Yahoo 歷史資料 (%s) 失敗: %s", symbol, e)
        return pd.DataFrame(columns=["date", "close"])


def fetch_yahoo_daily_history(symbol: str, range_str: str = "6mo") -> pd.DataFrame:
    """回傳日頻的收盤價歷史 DataFrame(date, close)，抓不到回傳空 DataFrame"""
    url = YAHOO_CHART_URL.format(symbol=symbol)
    params = {"interval": "1d", "range": range_str}
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        result = data.get("chart", {}).get("result")
        if not result:
            return pd.DataFrame(columns=["date", "close"])
        result0 = result[0]
        ts = result0.get("timestamp", [])
        closes = result0.get("indicators", {}).get("quote", [{}])[0].get("close", [])
        rows = []
        for t, c in zip(ts, closes):
            if c is None:
                continue
            rows.append({"date": pd.Timestamp(_utc_dt(t)).normalize(), "close": float(c)})
        return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
    except Exception as e:
        log.warning("抓取 Yahoo 日頻歷史資料 (%s) 失敗: %s", symbol, e)
        return pd.DataFrame(columns=["date", "close"])


def compute_recent_high_info(df: pd.DataFrame, date_col: str, value_col: str, current_date, current_value,
                              months: int = 3):
    """在 current_date 往回 N 個月的區間內（含 current_date 當天）找最高值。
    如果目前值本身就是這段期間的最高，回傳 None（代表不需要顯示，符合「本身就是最高不用提示」的需求）。
    否則回傳 dict(max_value, max_date, pct_from_high)，pct_from_high 是負值代表比最高點回落多少%。"""
    if current_value is None or df is None or df.empty:
        return None
    current_date = pd.Timestamp(current_date)
    cutoff = current_date - pd.DateOffset(months=months)
    window = df[(df[date_col] >= cutoff) & (df[date_col] <= current_date)]
    if window.empty:
        return None
    idx = window[value_col].idxmax()
    max_val = float(window.loc[idx, value_col])
    max_date = window.loc[idx, date_col]
    if max_val <= current_value:
        return None
    pct_from_high = (current_value - max_val) / max_val * 100
    return {"max_value": max_val, "max_date": max_date, "pct_from_high": pct_from_high}


# ---------------------------------------------------------------------------
# 歷史比值資料組裝 + 趨勢圖
# ---------------------------------------------------------------------------

def build_us_ratio_history(us_full_table: pd.DataFrame, debit_col: str, fred_api_key: str) -> pd.DataFrame:
    """回傳 DataFrame(date, ratio) — 美國融資餘額(十億美元) / 美國M2(十億美元)"""
    margin_df = us_full_table[["_period", debit_col]].rename(columns={"_period": "date", debit_col: "debit_million"})
    margin_df["date"] = pd.to_datetime(margin_df["date"]).dt.to_period("M").dt.to_timestamp()

    m2_df = fetch_fred_series_history("M2SL", fred_api_key, start="1959-01-01")
    if m2_df.empty:
        return pd.DataFrame(columns=["date", "ratio"])
    m2_df = m2_df.rename(columns={"value": "m2_billion"})
    m2_df["date"] = pd.to_datetime(m2_df["date"]).dt.to_period("M").dt.to_timestamp()

    merged = pd.merge(margin_df, m2_df, on="date", how="left").sort_values("date")
    # M2 公布通常會比融資餘額慢一兩個月，如果最新幾個月還沒有對應的M2資料，
    # 就先用最後一筆已知的M2值往前補（跟文字報告「用最新可得M2」的邏輯一致），
    # 這樣圖表最新的點才會跟文字報告顯示的數字對得起來。
    merged["m2_billion"] = merged["m2_billion"].ffill()
    merged["ratio"] = (merged["debit_million"] / 1000) / merged["m2_billion"]
    merged = merged.dropna(subset=["ratio"])
    return merged[["date", "ratio"]].sort_values("date")


def parse_tw_m2_seed_json(path: str) -> pd.DataFrame:
    """解析使用者提供的台灣 M2 種子資料（例如財經M平方匯出的 JSON），回傳 DataFrame(date, value)（單位：十億元）。
    財經M平方匯出的原始單位是「億元」，1億元 = 0.1十億元，所以除以 10 轉換。"""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    series = (data.get("chartSeries") or [[]])[0]
    rows = []
    for item in series:
        try:
            d_str, v_str = item[0], item[1]
            dt = pd.to_datetime(d_str).to_period("M").to_timestamp()
            val_billion = float(v_str) / 10.0
            rows.append({"date": dt, "value": val_billion})
        except Exception:
            continue
    return pd.DataFrame(rows)


def load_tw_m2_history(seed_json_path: str, debug: bool = False) -> pd.DataFrame:
    """組出一份持續累積的台灣 M2 月頻歷史（存於 data/tw_m2_history.csv）：
    1) 若同資料夾下有使用者提供的種子 JSON（例如財經M平方匯出），第一次執行時匯入、合併後即改檔名，之後不會重複匯入
    2) 每次都會嘗試用央行官方 CSV 最新資料更新/覆蓋（官方資料優先於種子資料）
    """
    ensure_data_dir()
    existing = pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"), "value": pd.Series(dtype="float64")})
    if os.path.exists(TW_M2_HISTORY_CSV):
        existing = pd.read_csv(TW_M2_HISTORY_CSV, parse_dates=["date"])

    if seed_json_path and os.path.exists(seed_json_path):
        try:
            seed_df = parse_tw_m2_seed_json(seed_json_path)
            log.info("匯入台灣 M2 種子資料 (%s)，共 %d 筆月資料", seed_json_path, len(seed_df))
            existing = pd.concat([seed_df, existing], ignore_index=True)
            existing = existing.drop_duplicates(subset="date", keep="last").sort_values("date")
            existing.to_csv(TW_M2_HISTORY_CSV, index=False)
            imported_path = seed_json_path + ".imported"
            os.replace(seed_json_path, imported_path)
            log.info("種子資料匯入完成，原始檔案已改名為 %s（下次執行不會再重複匯入）", imported_path)
        except Exception as e:
            log.warning("匯入台灣 M2 種子資料失敗: %s", e)

    try:
        fresh = fetch_taiwan_m2_history()
        if fresh is not None and not fresh.empty:
            existing = pd.concat([existing, fresh], ignore_index=True)
            existing = existing.drop_duplicates(subset="date", keep="last").sort_values("date")
            existing.to_csv(TW_M2_HISTORY_CSV, index=False)
    except Exception as e:
        log.warning("更新台灣 M2 官方資料失敗: %s", e)

    if debug:
        log.info("[chart debug] 台灣 M2 歷史資料共 %d 筆，範圍 %s ~ %s",
                  len(existing),
                  existing["date"].min() if not existing.empty else None,
                  existing["date"].max() if not existing.empty else None)

    return existing


def build_tw_ratio_history(tw_m2_hist: pd.DataFrame) -> pd.DataFrame:
    """回傳 DataFrame(date, ratio) — 台灣融資餘額(十億元) / 台灣M2(十億元)"""
    if not os.path.exists(TW_CSV):
        return pd.DataFrame(columns=["date", "ratio"])
    tw_df = pd.read_csv(TW_CSV)
    if tw_df.empty or "tw_margin_balance_thousand_ntd" not in tw_df.columns:
        return pd.DataFrame(columns=["date", "ratio"])

    tw_df["date"] = pd.to_datetime(tw_df["date"])
    tw_df["month"] = tw_df["date"].dt.to_period("M").dt.to_timestamp()
    # 同一個月可能有多筆日資料，取每月最後一個交易日代表當月；
    # 這裡先把原本的日期欄位丟掉，避免跟下面 month->date 改名後撞名（之前的 bug 就是這裡造成的）
    tw_month_df = (
        tw_df.sort_values("date")
        .groupby("month", as_index=False)
        .last()
        .drop(columns=["date"])
    )

    if tw_m2_hist is None or tw_m2_hist.empty:
        return pd.DataFrame(columns=["date", "ratio"])
    m2_df = tw_m2_hist.rename(columns={"date": "month", "value": "m2_billion"})
    m2_df["month"] = pd.to_datetime(m2_df["month"])
    tw_month_df["month"] = pd.to_datetime(tw_month_df["month"])

    merged = pd.merge(tw_month_df, m2_df, on="month", how="left").sort_values("month")
    # 同理，台灣央行M2公布也會比每日融資餘額慢，最新月份先用最後已知M2值往前補
    merged["m2_billion"] = merged["m2_billion"].ffill()
    merged["margin_billion"] = merged["tw_margin_balance_thousand_ntd"] / 1_000_000
    merged["ratio"] = merged["margin_billion"] / merged["m2_billion"]
    merged = merged.dropna(subset=["ratio"])
    merged = merged.rename(columns={"month": "date"})
    return merged[["date", "ratio"]].sort_values("date")


# ---------------------------------------------------------------------------
# 台灣周轉金貸款（使用者自行整理彙整、託管在網路上的月頻CSV，來源原始資料為央行 EI87M01）
# ---------------------------------------------------------------------------

def fetch_tw_working_capital_history() -> pd.DataFrame:
    """下載台灣周轉金貸款歷史資料，回傳 DataFrame(date, total_mln, individual_mln)（單位：百萬元）。
    來源是使用者自行彙整並託管的靜態 CSV（原始資料來自央行 EI87M01），格式：
    Date(YYYY-MM), Total_Working_Capital_Mln, Individual_Working_Capital_Mln"""
    resp = requests.get(TW_WORKING_CAPITAL_CSV_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    df = pd.read_csv(StringIO(resp.text))
    df = df.rename(columns={
        "Date": "date",
        "Total_Working_Capital_Mln": "total_mln",
        "Individual_Working_Capital_Mln": "individual_mln",
    })
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m")
    df["total_mln"] = pd.to_numeric(df["total_mln"], errors="coerce")
    df["individual_mln"] = pd.to_numeric(df["individual_mln"], errors="coerce")
    return df.dropna(subset=["total_mln"]).sort_values("date").reset_index(drop=True)


def zscore_of_series(series: pd.Series) -> pd.Series:
    """計算整段歷史（全樣本）的 Z-score = (值 - 平均) / 標準差"""
    mean = series.mean()
    std = series.std()
    if std == 0 or pd.isna(std):
        return series * 0.0
    return (series - mean) / std


def build_tw_working_capital_report(tw_m2_hist: pd.DataFrame, debug: bool = False) -> list:
    """組出台灣周轉金貸款報告：最新水準、月增/年增率、年增率的Z值，
    以及「周轉金貸款/M2」比值與其Z值。門檻/判讀方式跟其他區塊一樣，只是輔助參考，不是嚴謹模型。"""
    lines = ["", "=== 台灣周轉金貸款 (央行 EI87M01) ==="]
    try:
        wc = fetch_tw_working_capital_history()
    except Exception as e:
        lines.append(f"抓取失敗（{TW_WORKING_CAPITAL_CSV_URL}），略過此區塊: {e}")
        for line in lines:
            print(line)
        return lines

    if wc.empty:
        lines.append("資料為空，略過此區塊。")
        for line in lines:
            print(line)
        return lines

    wc["yoy_pct"] = wc["total_mln"].pct_change(12) * 100
    wc["yoy_z"] = zscore_of_series(wc["yoy_pct"])

    last = wc.iloc[-1]
    prev = wc.iloc[-2] if len(wc) >= 2 else None

    lines.append(f"資料期間: {last['date'].strftime('%Y-%m')}（每月更新，來源: {TW_WORKING_CAPITAL_CSV_URL}）")
    lines.append(f"周轉金貸款總額: ${last['total_mln']/1e6:,.3f} 兆元 (含個人部分 ${last['individual_mln']/1e6:,.3f} 兆元)")

    if prev is not None:
        mom_pct = (last["total_mln"] / prev["total_mln"] - 1) * 100
        lines.append(f"較上月: {mom_pct:+.2f}%")

    if pd.notna(last["yoy_pct"]):
        lines.append(f"年增率: {last['yoy_pct']:+.2f}%")
        if pd.notna(last["yoy_z"]):
            lines.append(f"年增率 Z 值 (全樣本, {wc['date'].iloc[0].strftime('%Y')}~今): {last['yoy_z']:+.2f}")

    if tw_m2_hist is not None and not tw_m2_hist.empty:
        m2_df = tw_m2_hist.rename(columns={"date": "month", "value": "m2_billion"})
        m2_df["month"] = pd.to_datetime(m2_df["month"])
        wc2 = wc.copy()
        wc2["month"] = wc2["date"].dt.to_period("M").dt.to_timestamp()
        merged = pd.merge(wc2, m2_df, on="month", how="left").sort_values("month")
        merged["m2_billion"] = merged["m2_billion"].ffill()
        merged["wc_billion"] = merged["total_mln"] / 1000.0
        merged["ratio"] = merged["wc_billion"] / merged["m2_billion"]
        merged["ratio_z"] = zscore_of_series(merged["ratio"])
        merged = merged.dropna(subset=["ratio"])

        if not merged.empty:
            last_r = merged.iloc[-1]
            lines.append(f"周轉金貸款 / M2 比值: {last_r['ratio']:.4%}")
            if pd.notna(last_r["ratio_z"]):
                lines.append(f"周轉金貸款/M2 比值 Z 值 (全樣本): {last_r['ratio_z']:+.2f}")
    else:
        lines.append("(沒有可用的台灣M2歷史資料，略過 周轉金貸款/M2 比值)")

    lines.append("(註: Z值是用整段歷史的平均值/標準差算出來的，Z越高代表比歷史上大多數時候都更極端，"
                 "只是輔助判讀用的經驗指標，不是統計檢定或投資建議)")

    for line in lines:
        print(line)
    return lines


def build_trend_chart(fred_api_key: str, us_full_table: pd.DataFrame, debit_col: str, output_path: str,
                       tw_m2_seed_json: str = None, tw_m2_hist: pd.DataFrame = None, debug: bool = False,
                       tw_mr_df: pd.DataFrame = None):
    """畫出可縮放的歷史趨勢圖：美國(S&P500 vs 融資/M2)、台灣(加權指數 vs 融資/M2)，存成互動式 HTML。
    美股與台股兩邊資料是分開組裝的，任一邊出錯只會跳過那一邊，不會讓整張圖畫不出來。
    tw_m2_hist 可以由外面先呼叫 load_tw_m2_history() 準備好傳進來（例如跟周轉金貸款報告共用），
    沒有傳的話就自己內部抓一次。"""
    try:
        import plotly.graph_objects as go
        from plotly.subplots import make_subplots
    except ImportError:
        log.warning("尚未安裝 plotly，略過畫圖。請執行: pip install plotly")
        return None

    log.info("組裝歷史資料以繪製趨勢圖...")

    try:
        us_ratio_df = build_us_ratio_history(us_full_table, debit_col, fred_api_key) if fred_api_key else pd.DataFrame(columns=["date", "ratio"])
    except Exception as e:
        log.warning("組裝美國融資/M2歷史失敗，美股比值將不會顯示: %s", e)
        us_ratio_df = pd.DataFrame(columns=["date", "ratio"])

    try:
        if tw_m2_hist is None:
            tw_m2_hist = load_tw_m2_history(tw_m2_seed_json, debug=debug)
        tw_ratio_df = build_tw_ratio_history(tw_m2_hist)
    except Exception as e:
        log.warning("組裝台灣融資/M2歷史失敗，台股比值將不會顯示: %s", e)
        tw_ratio_df = pd.DataFrame(columns=["date", "ratio"])

    try:
        spx_df = fetch_yahoo_monthly_history("^GSPC", "max")
    except Exception as e:
        log.warning("抓取 S&P500 歷史失敗: %s", e)
        spx_df = pd.DataFrame(columns=["date", "close"])

    try:
        twii_df = fetch_yahoo_monthly_history("^TWII", "max")
    except Exception as e:
        log.warning("抓取台灣加權指數歷史失敗: %s", e)
        twii_df = pd.DataFrame(columns=["date", "close"])

    # 台灣全市場擔保維持率（日頻，歷史較短）：搭配日頻加權指數另開一個子圖
    twii_daily_df = pd.DataFrame(columns=["date", "close"])
    show_tw_mr = tw_mr_df is not None and len(tw_mr_df) >= 2
    if show_tw_mr:
        try:
            start = pd.Timestamp(tw_mr_df["date"].min()) - pd.Timedelta(days=7)
            span = (pd.Timestamp.now() - start).days
            rng = "6mo" if span <= 170 else ("1y" if span <= 360 else ("5y" if span <= 1800 else "max"))
            twii_daily_df = fetch_yahoo_daily_history("^TWII", rng)
            twii_daily_df = twii_daily_df[twii_daily_df["date"] >= start]
        except Exception as e:
            log.warning("抓取加權指數日頻資料失敗，維持率子圖將不畫指數線: %s", e)

    if debug:
        log.info("[chart debug] us_ratio 筆數=%d, tw_ratio 筆數=%d, spx 筆數=%d, twii 筆數=%d",
                  len(us_ratio_df), len(tw_ratio_df), len(spx_df), len(twii_df))

    # 美股/台股各自只要有任何一種資料（指數或比值）就畫一個子圖，兩邊都沒資料就整個跳過
    panels = []
    if not spx_df.empty or not us_ratio_df.empty:
        panels.append("us")
    if not twii_df.empty or not tw_ratio_df.empty:
        panels.append("tw")
    if show_tw_mr:
        panels.append("tw_mr")

    if not panels:
        log.warning("美股與台股都沒有可用資料，略過畫圖")
        return None

    titles = {
        "us": "美國：S&P500 (log) vs 融資餘額/M2 比值",
        "tw": "台灣：加權指數 (log) vs 融資餘額/M2 比值",
        "tw_mr": "台灣：加權指數 vs 全市場擔保維持率（官方整戶，130% 為追繳線）",
    }

    fig = make_subplots(
        rows=len(panels), cols=1,
        specs=[[{"secondary_y": True}] for _ in panels],
        subplot_titles=[titles[p] for p in panels],
        vertical_spacing=0.12,
    )

    range_buttons = dict(
        buttons=list([
            dict(count=1, label="1y", step="year", stepmode="backward"),
            dict(count=5, label="5y", step="year", stepmode="backward"),
            dict(count=10, label="10y", step="year", stepmode="backward"),
            dict(count=25, label="25y", step="year", stepmode="backward"),
            dict(step="all", label="全部"),
        ])
    )

    for i, panel in enumerate(panels, start=1):
        if panel == "us":
            if not spx_df.empty:
                fig.add_trace(
                    go.Scatter(x=spx_df["date"], y=spx_df["close"], name="S&P 500", line=dict(color="royalblue")),
                    row=i, col=1, secondary_y=False,
                )
            if not us_ratio_df.empty:
                fig.add_trace(
                    go.Scatter(x=us_ratio_df["date"], y=us_ratio_df["ratio"] * 100, name="美國 融資/M2 (%)",
                                line=dict(color="firebrick")),
                    row=i, col=1, secondary_y=True,
                )
            else:
                log.warning("沒有美國融資/M2 歷史資料可畫（可能是缺少 FRED_API_KEY）")
            fig.update_yaxes(title_text="S&P500 (log)", type="log", row=i, col=1, secondary_y=False)
            fig.update_yaxes(title_text="融資/M2 (%)", row=i, col=1, secondary_y=True)
        elif panel == "tw":
            if not twii_df.empty:
                fig.add_trace(
                    go.Scatter(x=twii_df["date"], y=twii_df["close"], name="台灣加權指數", line=dict(color="seagreen")),
                    row=i, col=1, secondary_y=False,
                )
            if not tw_ratio_df.empty:
                fig.add_trace(
                    go.Scatter(x=tw_ratio_df["date"], y=tw_ratio_df["ratio"] * 100, name="台灣 融資/M2 (%)",
                                mode="lines+markers", line=dict(color="darkorange")),
                    row=i, col=1, secondary_y=True,
                )
            else:
                log.info("台灣融資/M2 歷史資料目前偏少，可用 --tw-backfill-days 回補更多歷史，或提供 M2 種子 JSON")
            fig.update_yaxes(title_text="加權指數 (log)", type="log", row=i, col=1, secondary_y=False)
            fig.update_yaxes(title_text="融資/M2 (%)", row=i, col=1, secondary_y=True)
        else:  # tw_mr
            if not twii_daily_df.empty:
                fig.add_trace(
                    go.Scatter(x=twii_daily_df["date"], y=twii_daily_df["close"], name="加權指數(日)",
                                line=dict(color="seagreen")),
                    row=i, col=1, secondary_y=False,
                )
            fig.add_trace(
                go.Scatter(x=tw_mr_df["date"], y=tw_mr_df["maintenance_ratio_pct"], name="全市場擔保維持率 (%)",
                            mode="lines+markers", line=dict(color="purple")),
                row=i, col=1, secondary_y=True,
            )
            fig.add_trace(
                go.Scatter(x=[tw_mr_df["date"].min(), tw_mr_df["date"].max()], y=[TW_MR_LEGAL_CALL_PCT] * 2,
                            name="追繳線 130%", mode="lines", line=dict(color="red", dash="dash")),
                row=i, col=1, secondary_y=True,
            )
            fig.update_yaxes(title_text="加權指數", row=i, col=1, secondary_y=False)
            fig.update_yaxes(title_text="擔保維持率 (%)", row=i, col=1, secondary_y=True)

        # 註：這裡刻意不開 rangeslider_visible。Plotly 的 rangeslider 在「多個上下疊放子圖」情境下
        # 官方支援不佳，每一列的拉桿會各自內嵌一份該列資料的縮小預覽圖，多列疊在一起看起來就像每條線
        # 都重複畫了好幾次。拖曳框選縮放 + 雙擊還原 + 下面的快速按鈕，功能上已經足夠且畫面乾淨許多。
        fig.update_xaxes(rangeselector=range_buttons, row=i, col=1)

    fig.update_layout(
        title=f"融資餘額 / M2 比值 與大盤指數 對照圖（產生時間: {datetime.now().strftime('%Y-%m-%d %H:%M')}）",
        height=500 * len(panels),
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
    )

    ensure_data_dir()
    fig.write_html(output_path, include_plotlyjs=True, full_html=True)
    log.info("趨勢圖已存於: %s", output_path)
    return output_path


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 技術指標：KD / MACD 黃金交叉、死亡交叉，以及「下一個交易日」的觸發收盤價
# ---------------------------------------------------------------------------
# 做法：下一根日K的 K、D、DIF、MACD 都是「明日收盤價」的一次函數，所以可以直接反解出
# 「收盤價超過多少，隔天就會交叉」。
#   MACD：精確解（EMA 遞迴只跟收盤價有關）。
#   KD  ：假設明日最高/最低價不超出前 8 個交易日的高低區間（9 日視窗 = 前 8 日 + 明日），是近似解；
#         若明日盤中創高/創低，RSV 會跟著變，實際觸發點會略有偏差。
# 參數沿用台灣看盤軟體常見設定：KD(9,3,3)、K/D 初值 50；MACD(12,26,9)。

TECH_NAMES = {"^TWII": "台股加權指數", "^GSPC": "美股 S&P 500", "^IXIC": "美股 那斯達克", "^DJI": "美股 道瓊"}


def fetch_yahoo_daily_ohlc(symbol: str, range_str: str = "2y", start: str = None):
    """回傳 (DataFrame[date, high, low, close], dropped_partial)。
    若抓到時該市場正在盤中，最後一根是未收盤的 K 棒，會自動剔除（dropped_partial=True），避免用盤中價算交叉。"""
    if start:
        # 長區間不能用 range=max：Yahoo 會自動把 1d 降成月線/季線，所以改用明確的起訖時間戳取日線
        params = {"interval": "1d", "period1": int(pd.Timestamp(start, tz="UTC").timestamp()),
                  "period2": int(time.time()) + 86400}
    else:
        params = {"interval": "1d", "range": range_str}
    resp = requests.get(YAHOO_CHART_URL.format(symbol=symbol), params=params, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    result = (resp.json().get("chart", {}).get("result") or [None])[0]
    if not result:
        return pd.DataFrame(columns=["date", "high", "low", "close"]), False
    ts = result.get("timestamp", [])
    q = result.get("indicators", {}).get("quote", [{}])[0]
    rows = []
    for t, h, l, c in zip(ts, q.get("high", []), q.get("low", []), q.get("close", [])):
        if h is None or l is None or c is None:
            continue
        rows.append({"ts": t, "date": pd.Timestamp(_utc_dt(t)).normalize(),
                     "high": float(h), "low": float(l), "close": float(c)})
    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame(columns=["date", "high", "low", "close"]), False
    dropped = False
    reg = result.get("meta", {}).get("currentTradingPeriod", {}).get("regular", {})
    start, end = reg.get("start"), reg.get("end")
    if start and end and start <= time.time() < end and df["ts"].iloc[-1] >= start - 60:
        df = df.iloc[:-1]
        dropped = True
    return df.drop(columns=["ts"]).sort_values("date").reset_index(drop=True), dropped


def compute_macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    e_fast = close.ewm(span=fast, adjust=False).mean()
    e_slow = close.ewm(span=slow, adjust=False).mean()
    dif = e_fast - e_slow
    sig = dif.ewm(span=signal, adjust=False).mean()
    return e_fast, e_slow, dif, sig


def compute_kd(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 9):
    hh = high.rolling(n, min_periods=1).max()
    ll = low.rolling(n, min_periods=1).min()
    rng = (hh - ll).where(lambda x: x > 0)
    rsv = ((close - ll) / rng * 100).fillna(50.0)
    k_list, d_list, k, d = [], [], 50.0, 50.0
    for v in rsv:
        k = 2 / 3 * k + 1 / 3 * v
        d = 2 / 3 * d + 1 / 3 * k
        k_list.append(k)
        d_list.append(d)
    return pd.Series(k_list, index=close.index), pd.Series(d_list, index=close.index)


def _last_cross(diff: pd.Series, dates: pd.Series):
    """找最近一次「diff 由負轉正(黃金)/由正轉負(死亡)」，回傳 (類型, 日期, 幾個交易日前)；沒有則 None"""
    sign = (diff > 0).astype(int)
    for i in range(len(diff) - 1, 0, -1):
        if sign.iloc[i] != sign.iloc[i - 1]:
            return ("黃金交叉" if sign.iloc[i] == 1 else "死亡交叉", pd.Timestamp(dates.iloc[i]), len(diff) - 1 - i)
    return None


def macd_next_trigger(e_fast_last, e_slow_last, sig_last, dif_last, c_today, fast=12, slow=26):
    """回傳 (交叉類型, 觸發收盤價, 條件方向)。DIF'=SIG 時 MACD 柱狀體翻號，是收盤價的一次式，故可精確反解。"""
    a_f, a_s = 2 / (fast + 1), 2 / (slow + 1)
    c_star = (sig_last - (1 - a_f) * e_fast_last + (1 - a_s) * e_slow_last) / (a_f - a_s)
    if dif_last > sig_last:
        return "死亡交叉", c_star, "below"
    return "黃金交叉", c_star, "above"


def kd_next_trigger(high: pd.Series, low: pd.Series, k_last: float, d_last: float, n: int = 9):
    """回傳 (交叉類型, 觸發收盤價或 None, 條件方向, 備註)。K'=D 時 K、D 交叉：RSV* = 3D - 2K。"""
    h8, l8 = float(high.iloc[-(n - 1):].max()), float(low.iloc[-(n - 1):].min())
    rsv_star = 3 * d_last - 2 * k_last
    if k_last > d_last:
        kind, direction = "死亡交叉", "below"
        if rsv_star <= 0:
            return kind, None, direction, "即使明日收在最低，K 仍高於 D，明日不會死亡交叉"
    else:
        kind, direction = "黃金交叉", "above"
        if rsv_star >= 100:
            return kind, None, direction, "即使明日收在最高，K 仍低於 D，明日不會黃金交叉"
    return kind, l8 + rsv_star / 100 * (h8 - l8), direction, ""


def _fmt_trigger(kind, price, direction, c_today, note=""):
    if price is None:
        return f"  下一交易日{kind}條件: 無法觸發（{note}）"
    pct = (price / c_today - 1) * 100
    cmp_txt = "收盤 >" if direction == "above" else "收盤 <"
    if direction == "above" and pct <= 0:
        how = f"相對今日收盤 {pct:+.2f}%；已在門檻之上，明日跌幅不超過 {abs(pct):.2f}% 就會{kind}"
    elif direction == "below" and pct >= 0:
        how = f"相對今日收盤 {pct:+.2f}%；已在門檻之下，明日漲幅不超過 {abs(pct):.2f}% 就會{kind}"
    else:
        how = f"相對今日收盤 {pct:+.2f}%，{'需上漲' if pct > 0 else '需下跌'}"
    far = "（單日漲跌超過 10%，幾乎不可能）" if abs(pct) > 10 else ""
    return f"  下一交易日{kind}條件: {cmp_txt} {price:,.2f}（{how}）{far}"


def build_technical_report(symbol: str, name: str = None) -> list:
    name = name or TECH_NAMES.get(symbol, symbol)
    lines = ["", f"=== 技術指標 KD / MACD 交叉（{name} {symbol}，日線）==="]
    try:
        df, dropped = fetch_yahoo_daily_ohlc(symbol)
    except Exception as e:
        lines.append(f"抓取 {symbol} 日線資料失敗: {e}")
        for line in lines:
            print(line)
        return lines
    if len(df) < 60:
        lines.append(f"{symbol} 可用日線資料不足（{len(df)} 筆），略過")
        for line in lines:
            print(line)
        return lines

    close, high, low = df["close"], df["high"], df["low"]
    c_today = float(close.iloc[-1])
    last_date = pd.Timestamp(df["date"].iloc[-1]).strftime("%Y-%m-%d")
    lines.append(f"資料日期: {last_date}（已收盤的最後一個交易日）　收盤: {c_today:,.2f}")
    if dropped:
        lines.append("(目前該市場正在盤中，已排除未收盤的當日K棒，以上一個收盤日計算)")

    k, d = compute_kd(high, low, close)
    e_f, e_s, dif, sig = compute_macd(close)
    osc = dif - sig

    def _state(diff_now, diff, label_up, label_dn):
        txt = label_up if diff_now > 0 else label_dn
        lc = _last_cross(diff, df["date"])
        if lc is None:
            return txt, ""
        kind, dt, ago = lc
        if ago == 0:
            return txt, f"\n  🔔 今日出現{kind}"
        return txt, f"；最近一次: {kind} {dt.strftime('%Y-%m-%d')}（{ago} 個交易日前）"

    # KD
    st, extra = _state(k.iloc[-1] - d.iloc[-1], k - d, "K 在 D 之上(偏多)", "K 在 D 之下(偏空)")
    lines.append(f"KD(9,3,3): K={k.iloc[-1]:.2f}  D={d.iloc[-1]:.2f}  → {st}{extra}")
    kind, price, direction, note = kd_next_trigger(high, low, float(k.iloc[-1]), float(d.iloc[-1]))
    lines.append(_fmt_trigger(kind, price, direction, c_today, note))

    # MACD
    st, extra = _state(osc.iloc[-1], osc, "DIF 在 MACD 之上(偏多)", "DIF 在 MACD 之下(偏空)")
    lines.append(f"MACD(12,26,9): DIF={dif.iloc[-1]:.2f}  MACD={sig.iloc[-1]:.2f}  OSC={osc.iloc[-1]:+.2f}  → {st}{extra}")
    kind, price, direction = macd_next_trigger(float(e_f.iloc[-1]), float(e_s.iloc[-1]), float(sig.iloc[-1]),
                                               float(dif.iloc[-1]), c_today)
    lines.append(_fmt_trigger(kind, price, direction, c_today))

    lines.append("(註: 觸發價是用「收盤價」反推。MACD 為精確解；KD 假設明日最高/最低價不超出前8日區間，屬近似解。"
                 "兩指標都是落後指標，交叉只代表動能轉向，不保證後續漲跌，不構成投資建議)")
    for line in lines:
        print(line)
    return lines



# ---------------------------------------------------------------------------
# 價格趨勢濾網現況：月線 / 週線 20MA（E3「月週各半」曝險參考）
# ---------------------------------------------------------------------------
# 規則（跟回測一致，只用「已完成」的週K / 月K，不看未收完的K棒）：
#   月線狀態 = 最近一根已完成月K收盤 > 20 月均線
#   週線狀態 = 最近一根已完成週K收盤 > 20 週均線
#   曝險參考 = 0.5 × 月線狀態 + 0.5 × 週線狀態  → 100% / 50% / 0%
# 另外提供「若以今日收盤作為本週/本月收盤」的暫計狀態與翻轉價：
#   收盤價 X 恰好等於自己的 20 根均線時，X = 前面已完成 19 根收盤的平均，所以翻轉價可以精確算出。
# 回測結論（樣本內）：這類規則主要是「降低最大回撤」，並沒有提高報酬；對急跌急彈（如 2020）反應慢。
# 這是給你校準情緒用的狀態提醒，不是買賣指令。

TREND_NAMES = {"^TWII": "台股加權指數", "^GSPC": "美股 S&P 500", "^IXIC": "美股 那斯達克", "^DJI": "美股 道瓊"}
TREND_COST = 0.002          # 歷史表現估算用：曝險每變動 100% 的單邊成本
TREND_CASH = 0.01           # 歷史表現估算用：空手部位年息
TREND_HIST_START = "1990-01-01"   # 歷史對照統計的起點（資料不足則用可取得的最早日期）

TREND_TEXT = {
    (1, 1): ("100%", "月線、週線都在 20MA 之上：價格趨勢完整向上，趨勢濾網沒有發出警示。"),
    (1, 0): ("50%", "月線在上、週線跌破：中期趨勢轉弱或高檔修正中。觀察週線能否在數週內站回，站不回通常代表修正延長。"),
    (0, 1): ("50%", "月線在下、週線在上：長期趨勢偏弱下的反彈，要提防熊市反彈（多頭陷阱）。"),
    (0, 0): ("0%", "月線、週線都在 20MA 之下：價格趨勢全面轉弱，濾網發出警示。"),
}

TREND_VIEW_TEXT = {
    "bearish": {
        (1, 1): "⚠ 認知落差：你偏空，但價格趨勢仍完整向上。估值偏高只代表長期報酬偏低，不代表何時回落；"
                "過早全面看空的代價，是錯過仍在延續的上漲。可考慮用「比例」而非「全有全無」表達觀點，"
                "並事先寫下「出現什麼價格行為才調整」。",
        (1, 0): "價格開始支持你的觀點（週線轉弱），但月線仍在上，還不是趨勢反轉，避免把修正當成崩盤。",
        (0, 1): "月線已轉弱，與偏空方向一致；但週線在上，可能只是反彈，別因反彈就翻多，也別追殺。",
        (0, 0): "價格趨勢與偏空觀點一致。提醒：急跌後的反彈常常很快（如 2020 年），趨勢規則反應慢，容易在低點才出場，避免情緒性追殺。",
    },
    "bullish": {
        (1, 1): "價格趨勢與偏多一致。提醒：趨勢向上不代表估值安全，留意單一部位集中與槓桿（融資）風險。",
        (1, 0): "你偏多，但週線已經鬆動；先看週線能否站回，避免太快攤平。",
        (0, 1): "月線在下，偏多觀點與長期趨勢相左；週線的上揚可能是反彈陷阱。",
        (0, 0): "⚠ 認知落差：你偏多，但價格趨勢全面轉弱。請檢查假設與停損紀律，而不是加碼來證明自己是對的。",
    },
}


def _period_last(df: pd.DataFrame, freq: str) -> pd.Series:
    """每個週/月取『最後一個實際交易日』的收盤，index 為該交易日（避免假日問題）"""
    per = df["date"].dt.to_period(freq)
    g = df.groupby(per)
    return pd.Series(g["close"].last().values, index=pd.DatetimeIndex(g["date"].last().values))


def _split_done(bars: pd.Series, last_date: pd.Timestamp, freq: str):
    """回傳 (已完成的K棒序列, 最後一根是否尚未收完)。週：最後交易日為週五視為收完；月：下一個營業日換月視為收完。"""
    if freq == "W":
        done = last_date.weekday() == 4
    else:
        done = (last_date + pd.offsets.BDay(1)).month != last_date.month
    return (bars if done else bars.iloc[:-1]), (not done)


def _run_len(b: pd.Series):
    """最後一個布林狀態與連續根數"""
    v = bool(b.iloc[-1])
    n = 0
    for x in b.iloc[::-1]:
        if bool(x) == v:
            n += 1
        else:
            break
    return v, n


def _to_daily(s: pd.Series, idx: pd.DatetimeIndex) -> pd.Series:
    return s.reindex(s.index.union(idx)).ffill().reindex(idx)


def build_trend_state_report(symbol: str, name: str = None, view: str = None) -> list:
    name = name or TREND_NAMES.get(symbol, symbol)
    lines = ["", f"=== 價格趨勢濾網現況（{name} {symbol}，月線/週線 20MA）==="]

    def _finish():
        for line in lines:
            print(line)
        return lines

    try:
        df, dropped = fetch_yahoo_daily_ohlc(symbol, start=TREND_HIST_START)
    except Exception as e:
        lines.append(f"抓取 {symbol} 日線資料失敗: {e}")
        return _finish()
    if len(df) >= 2:
        med_gap = float(pd.to_datetime(df["date"]).diff().dt.days.median())
        if med_gap > 4:
            lines.append(f"{symbol} Yahoo 回傳的不是日線資料（K棒間隔中位數 {med_gap:.0f} 天，共 {len(df)} 筆），略過")
            return _finish()
    if len(df) < 800:
        first = pd.Timestamp(df["date"].iloc[0]).strftime("%Y-%m-%d") if len(df) else "無"
        lines.append(f"{symbol} 可用日線資料不足（{len(df)} 筆，最早 {first}；至少需要約 800 筆），略過")
        return _finish()

    df = df[["date", "close"]].copy().reset_index(drop=True)
    df["date"] = pd.to_datetime(df["date"])
    last_date = pd.Timestamp(df["date"].iloc[-1])
    c_today = float(df["close"].iloc[-1])

    wk, wk_open = _split_done(_period_last(df, "W"), last_date, "W")
    mo, mo_open = _split_done(_period_last(df, "M"), last_date, "M")
    if len(mo) < 24 or len(wk) < 25:
        lines.append("週/月K資料不足，略過")
        return _finish()
    w_ma, m_ma = wk.rolling(20).mean(), mo.rolling(20).mean()
    w_state, w_n = _run_len(wk > w_ma)
    m_state, m_n = _run_len(mo > m_ma)
    key = (int(m_state), int(w_state))
    m_slope = float(m_ma.iloc[-1] / m_ma.iloc[-2] - 1)
    slope_txt = "上彎" if m_slope > 0.002 else ("下彎" if m_slope < -0.002 else "走平")

    lines.append(f"資料日期: {last_date.strftime('%Y-%m-%d')}（已收盤的最後一個交易日）　收盤: {c_today:,.2f}")
    if dropped:
        lines.append("(目前該市場正在盤中，已排除未收盤的當日K棒，以上一個收盤日計算)")
    lines.append("已確認的K棒（回測採用的狀態）:")
    lines.append(f"  月線: {mo.index[-1].strftime('%Y-%m-%d')} 收盤 {mo.iloc[-1]:,.0f} "
                 f"{'站上' if m_state else '跌破'} 20月均線 {m_ma.iloc[-1]:,.0f}（{mo.iloc[-1] / m_ma.iloc[-1] - 1:+.1%}），"
                 f"已連續 {m_n} 個月；20月均線{slope_txt}（近1月 {m_slope:+.2%}）")
    lines.append(f"  週線: {wk.index[-1].strftime('%Y-%m-%d')} 收盤 {wk.iloc[-1]:,.0f} "
                 f"{'站上' if w_state else '跌破'} 20週均線 {w_ma.iloc[-1]:,.0f}（{wk.iloc[-1] / w_ma.iloc[-1] - 1:+.1%}），"
                 f"已連續 {w_n} 週")

    # --- 暫計：若以今日收盤作為本週 / 本月收盤
    pw, pm = bool(w_state), bool(m_state)
    if wk_open:
        flip_w = float(wk.iloc[-19:].mean())
        pw = c_today > flip_w
        lines.append(f"  本週尚未收完: 若以今日收盤作為本週收盤，週線將{'站上' if pw else '跌破'}20週均線"
                     f"（翻轉價約 {flip_w:,.0f}，今日收盤距翻轉價 {c_today / flip_w - 1:+.1%}）")
    if mo_open:
        flip_m = float(mo.iloc[-19:].mean())
        pm = c_today > flip_m
        lines.append(f"  本月尚未收完: 若以今日收盤作為本月收盤，月線將{'站上' if pm else '跌破'}20月均線"
                     f"（翻轉價約 {flip_m:,.0f}，今日收盤距翻轉價 {c_today / flip_m - 1:+.1%}）")
    prov_key = (int(pm), int(pw))
    if prov_key != key:
        lines.append(f"  ⚠ 若維持今日收盤到{'週五' if wk_open and not mo_open else '週/月底'}，"
                     f"曝險參考將由 {TREND_TEXT[key][0]} 變為 {TREND_TEXT[prov_key][0]}（以週/月底收盤確認為準）")

    lvl, desc = TREND_TEXT[key]
    lines.append(f"曝險參考(E3 月週各半): {lvl}　{desc}")

    # --- 歷史對照：處於相同狀態時，之後 3/6/12 個月的報酬分布（只用已完成K棒，不含未來資訊）
    close = df.set_index("date")["close"]
    idx = close.index

    def _st(bars, ma):
        return (bars > ma).astype(float).where(ma.notna())

    e = 0.5 * _to_daily(_st(wk, w_ma), idx) + 0.5 * _to_daily(_st(mo, m_ma), idx)
    cur_e = 0.5 * key[0] + 0.5 * key[1]
    ev = e.dropna()
    if len(ev) > 0:
        changed = ev.ne(ev.shift())
        last_change = ev.index[changed][-1]
        lines.append(f"此狀態自 {last_change.strftime('%Y-%m-%d')} 起（{len(ev.loc[last_change:])} 個交易日）")

    hist_start = max(pd.Timestamp(TREND_HIST_START), ev.index[0]) if len(ev) else None
    shown = False
    for h, label in ((63, "3個月"), (126, "6個月"), (252, "12個月")):
        fwd = (close.shift(-h) / close - 1).loc[hist_start:] if hist_start is not None else close.iloc[0:0]
        ok = fwd.notna() & e.reindex(fwd.index).notna()
        same = ok & (e.reindex(fwd.index) == cur_e)
        if same.sum() < 30:
            continue
        if not shown:
            lines.append(f"歷史對照（{hist_start.strftime('%Y')} 起，此狀態共 {int(same.sum())} 個交易日；"
                         f"窗口高度重疊，獨立樣本遠少於此，只供校準預期）:")
            shown = True
        a, b = fwd[same], fwd[ok]
        lines.append(f"  之後{label}: 中位數 {a.median():+.1%}｜上漲機率 {(a > 0).mean():.0%}｜較差的10%分位 {a.quantile(0.1):+.1%}"
                     f"　（全樣本: {b.median():+.1%} / {(b > 0).mean():.0%} / {b.quantile(0.1):+.1%}）")

    # --- 同規則歷史表現
    try:
        start = max(pd.Timestamp("2000-01-01"), ev.index[0])
        pos = e.fillna(0).shift(2).fillna(0)                   # 週/月底收盤確認 → 隔天成交 → 再隔天起賺報酬
        ret = close.pct_change().fillna(0)
        cash_d = (1 + TREND_CASH) ** (1 / 252) - 1
        strat = pos * ret + (1 - pos) * cash_d - pos.diff().abs().fillna(0) * TREND_COST

        def _cm(r):
            eq = (1 + r).cumprod()
            yrs = (r.index[-1] - r.index[0]).days / 365.25
            return eq.iloc[-1] ** (1 / yrs) - 1, float((eq / eq.cummax() - 1).min())

        (c1, d1), (c2, d2) = _cm(strat.loc[start:]), _cm(ret.loc[start:])
        lines.append(f"同規則歷史表現（{start.strftime('%Y')} 起，空手年息 {TREND_CASH:.0%}、單邊成本 {TREND_COST:.1%}）: "
                     f"規則 年化 {c1:.1%} / 最大回撤 {d1:.0%}　｜　買進持有 年化 {c2:.1%} / 最大回撤 {d2:.0%}")
        lines.append("  (樣本內結果；指數不含股息，買進持有被低估。規則的功能是降低回撤，不是提高報酬)")
    except Exception as ex:
        log.warning("計算 %s 趨勢規則歷史表現失敗: %s", symbol, ex)

    # --- 與你的觀點對照
    if view in TREND_VIEW_TEXT:
        lines.append(f"與你設定的觀點（{ {'bearish': '偏空', 'bullish': '偏多'}[view] }）對照: {TREND_VIEW_TEXT[view][key]}")

    lines.append("(註: 這是『價格趨勢狀態』提醒，不是買賣指令。估值指標（如巴菲特指標）衡量的是長期風險水位，不是擇時工具，"
                 "兩者用途不同。趨勢規則只用已完成的週/月K，對急跌急彈反應慢。不構成投資建議)")
    return _finish()


def send_email_report(email_settings: dict, subject: str, body: str, attachments=None) -> bool:
    sender = email_settings.get("SENDER_EMAIL")
    recipient = email_settings.get("ALERT_EMAIL")
    password = email_settings.get("SMTP_PASSWORD")
    smtp_server = email_settings.get("SMTP_SERVER")
    smtp_port = email_settings.get("SMTP_PORT", 587)
    username = email_settings.get("SMTP_USERNAME", sender)

    if not all([sender, recipient, password, smtp_server]):
        log.warning("config.json 的 EMAIL_SETTINGS 不完整，略過寄信")
        return False

    msg = MIMEMultipart()
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(body, "plain", "utf-8"))

    for path in attachments or []:
        if not path or not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as f:
                part = MIMEApplication(f.read(), Name=os.path.basename(path))
            part["Content-Disposition"] = f'attachment; filename="{os.path.basename(path)}"'
            msg.attach(part)
        except Exception as e:
            log.warning("附加檔案 %s 失敗: %s", path, e)

    try:
        with smtplib.SMTP(smtp_server, int(smtp_port), timeout=20) as server:
            server.starttls()
            server.login(username, password)
            server.sendmail(sender, recipient, msg.as_string())
        log.info("Email 已寄出: %s -> %s", subject, recipient)
        return True
    except Exception as e:
        log.error("寄送 Email 失敗: %s", e)
        return False


# ---------------------------------------------------------------------------
# 顯示與警示（回傳文字列表，方便同時印出來 & 拿去組 email 內文）
# ---------------------------------------------------------------------------

def pct_change(new, old):
    if old in (None, 0) or new is None:
        return None
    return (new - old) / old * 100


def report_tw(record: dict, alert_pct: float) -> list:
    lines = []
    bal = record.get("tw_margin_balance_thousand_ntd")
    prev = record.get("tw_margin_balance_prev_thousand_ntd")
    chg = pct_change(bal, prev)
    diff = (bal - prev) if (bal is not None and prev is not None) else None

    lines.append("=== 台灣 TWSE 融資餘額 ===")
    lines.append(f"日期: {record['date']}")
    if bal is not None:
        lines.append(f"今日餘額: {bal:,} 仟元 (約 {bal/1_000_000:,.2f} 十億元)")
    if diff is not None:
        arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "-")
        lines.append(f"較前一交易日增減: {arrow} {diff:+,} 仟元 (約 {diff/1_000_000:+,.2f} 十億元)")
    if chg is not None:
        arrow = "▲" if chg > 0 else ("▼" if chg < 0 else "-")
        lines.append(f"較前一交易日: {arrow} {chg:+.2f}%")
        if abs(chg) >= alert_pct:
            lines.append(f"⚠️  警示: 單日變動幅度達 {chg:+.2f}%，超過門檻 {alert_pct}%")

    m2 = record.get("tw_m2_billion_ntd")
    m2_date = record.get("tw_m2_date")
    ratio = record.get("tw_margin_to_m2_ratio")
    if m2 is not None:
        lines.append(f"台灣 M2 ({m2_date}): {m2:,.1f} 十億元")
    if ratio is not None:
        lines.append(f"融資餘額 / M2 比值: {ratio:.4%}")

    # 融資餘額：距三個月內最高回落多少（本身就是最高的話不顯示）
    try:
        if bal is not None and os.path.exists(TW_CSV):
            hist_df = pd.read_csv(TW_CSV, parse_dates=["date"])
            high_info = compute_recent_high_info(
                hist_df, "date", "tw_margin_balance_thousand_ntd", record["date"], bal, months=3,
            )
            if high_info:
                lines.append(
                    f"距三個月內最高回落: {high_info['pct_from_high']:.2f}% "
                    f"(最高: {high_info['max_value']:,.0f} 仟元 於 {high_info['max_date'].strftime('%Y-%m-%d')})"
                )
    except Exception as e:
        log.warning("計算台灣融資餘額三個月內最高時發生錯誤: %s", e)

    # 台股加權指數：目前指數 + 距三個月內最高回落多少（本身就是最高的話只顯示指數，不顯示回落）
    try:
        idx_hist = fetch_yahoo_daily_history("^TWII", "6mo")
        if not idx_hist.empty:
            current_idx_row = idx_hist.iloc[-1]
            lines.append(f"台股加權指數 ({current_idx_row['date'].strftime('%Y-%m-%d')}): {current_idx_row['close']:,.2f}")
            idx_high_info = compute_recent_high_info(
                idx_hist, "date", "close", current_idx_row["date"], current_idx_row["close"], months=3,
            )
            if idx_high_info:
                lines.append(
                    f"指數距三個月內最高回落: {idx_high_info['pct_from_high']:.2f}% "
                    f"(最高: {idx_high_info['max_value']:,.2f} 於 {idx_high_info['max_date'].strftime('%Y-%m-%d')})"
                )
    except Exception as e:
        log.warning("計算台股加權指數三個月內最高時發生錯誤: %s", e)

    for line in lines:
        print(line)
    return lines


def classify_us_margin_m2_ratio(ratio_pct: float, bubble_th: float = 5.0, rebound_th: float = 3.2,
                                 buy_th: float = 2.5) -> str:
    """依美國「融資餘額/M2」比值（單位:%）給出簡單的歷史區間評語。
    門檻是使用者自訂的經驗法則，不是嚴謹的統計模型，僅供參考，不構成投資建議：
        > bubble_th  : 泡沫之慮（歷史高檔區），預設 5.0%
        < rebound_th : 低檔，可能是反彈點，預設 3.2%
        < buy_th     : 絕佳歷史買點（歷史極端低檔），預設 2.5%
        其他         : 中性/常態區間
    """
    if ratio_pct is None:
        return ""
    if ratio_pct > bubble_th:
        return f"⚠️ 評語: 融資/M2 比值 {ratio_pct:.2f}% > {bubble_th}%，歷史上屬於高檔區間，有泡沫之慮，須留意過熱風險。"
    if ratio_pct < buy_th:
        return f"🟢 評語: 融資/M2 比值 {ratio_pct:.2f}% < {buy_th}%，歷史上屬於極端低檔，可能是絕佳歷史買點。"
    if ratio_pct < rebound_th:
        return f"🟡 評語: 融資/M2 比值 {ratio_pct:.2f}% < {rebound_th}%，處於相對低檔，可能是反彈訊號。"
    return f"⚪ 評語: 融資/M2 比值 {ratio_pct:.2f}% 落在 {rebound_th}%~{bubble_th}% 的中性/常態區間。"


def report_us(record: dict, alert_pct: float, bubble_th: float = 5.0, rebound_th: float = 3.2,
              buy_th: float = 2.5) -> list:
    lines = []
    bal = record.get("finra_margin_debit_balance_million_usd")
    prev = record.get("finra_margin_debit_balance_prev_million_usd")
    chg = pct_change(bal, prev)
    diff = (bal - prev) if (bal is not None and prev is not None) else None

    lines.append("=== 美國 FINRA 融資餘額 (Margin Debt) ===")
    lines.append(f"資料期間: {record['date']}")
    if bal is not None:
        lines.append(f"餘額: {bal:,.0f} 百萬美元 (約 {bal/1000:,.2f} 十億美元)")
    if diff is not None:
        arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "-")
        lines.append(f"較上一期增減: {arrow} {diff:+,.0f} 百萬美元 (約 {diff/1000:+,.2f} 十億美元)")
    if chg is not None:
        arrow = "▲" if chg > 0 else ("▼" if chg < 0 else "-")
        lines.append(f"較上一期: {arrow} {chg:+.2f}%")
        if abs(chg) >= alert_pct:
            lines.append(f"⚠️  警示: 單期變動幅度達 {chg:+.2f}%，超過門檻 {alert_pct}%")

    m2 = record.get("us_m2_billion_usd")
    m2_date = record.get("us_m2_date")
    ratio = record.get("us_margin_to_m2_ratio")
    if m2 is not None:
        lines.append(f"美國 M2 ({m2_date}): {m2:,.1f} 十億美元")
    if ratio is not None:
        lines.append(f"融資餘額 / M2 比值: {ratio:.4%}")
        comment = classify_us_margin_m2_ratio(ratio * 100, bubble_th, rebound_th, buy_th)
        if comment:
            lines.append(comment)
    elif record.get("_fred_key_missing"):
        lines.append("(未提供 FRED_API_KEY，略過美國 M2 與比值計算；"
                      "可到 https://fred.stlouisfed.org/docs/api/api_key.html 免費申請，"
                      "並填入 config.json)")

    for line in lines:
        print(line)
    return lines


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run_once(args, config: dict):
    log.info("margin_monitor.py 版本: %s", SCRIPT_VERSION)
    fred_key = args.fred_api_key or os.environ.get("FRED_API_KEY") or config.get("FRED_API_KEY")
    email_settings = config.get("EMAIL_SETTINGS", {})

    if args.changes_only:
        # 快速模式：只看融資餘額增減多少，不算M2/比值、不畫圖、不算周轉金貸款，跑起來會快很多
        log.info("--changes-only 模式：只顯示融資餘額增減，略過 M2/比值/周轉金貸款計算與畫圖")
        args.skip_m2 = True
        args.no_chart = True
        args.skip_working_capital = True

    report_lines = []

    if args.tw_backfill_days > 0:
        backfill_tw_history(args.tw_backfill_days, debug=args.debug)

    # --- 台灣：融資餘額 ---
    tw_record = None
    try:
        tw_record = fetch_latest_tw_margin(debug=args.debug)
        if tw_record is None:
            log.warning("找不到近期台灣融資資料（可能連續假日或網站異常）")
    except Exception as e:
        log.error("處理台灣融資資料時發生錯誤: %s", e)

    if tw_record is not None and not args.skip_m2:
        try:
            tw_m2_val, tw_m2_date = fetch_taiwan_m2_latest()
            tw_record["tw_m2_billion_ntd"] = tw_m2_val
            tw_record["tw_m2_date"] = tw_m2_date
            if tw_m2_val:
                tw_bal_billion = tw_record["tw_margin_balance_thousand_ntd"] / 1_000_000
                tw_record["tw_margin_to_m2_ratio"] = tw_bal_billion / tw_m2_val
        except Exception as e:
            log.error("處理台灣 M2 資料時發生錯誤: %s", e)

    if tw_record is not None:
        update_tw_csv(tw_record)
        report_lines.append("")
        report_lines.extend(report_tw(tw_record, args.tw_alert_pct))

    # --- 台灣：全市場擔保維持率（官方整戶口徑） ---
    tw_mr_df = None
    if not args.skip_tw_mr:
        try:
            tw_mr_df = update_tw_maintenance(args, config)
            report_lines.extend(report_tw_maintenance(tw_mr_df, args.tw_mr_alert_pct, z_min=args.tw_mr_z_min))
        except Exception as e:
            log.error("處理台灣全市場擔保維持率時發生錯誤: %s", e)

    # --- 美國：FINRA 融資餘額 ---
    us_record = None
    try:
        df = fetch_finra_margin_table(debug=args.debug)
        us_record = extract_latest_finra_record(df)
    except Exception as e:
        log.error("處理 FINRA 資料時發生錯誤: %s", e)

    if us_record is not None and not args.skip_m2:
        if not fred_key:
            us_record["_fred_key_missing"] = True
        else:
            try:
                us_m2_val, us_m2_date = fetch_us_m2_latest(fred_key)
                us_record["us_m2_billion_usd"] = us_m2_val
                us_record["us_m2_date"] = us_m2_date
                if us_m2_val:
                    us_bal_billion = us_record["finra_margin_debit_balance_million_usd"] / 1000
                    us_record["us_margin_to_m2_ratio"] = us_bal_billion / us_m2_val
            except Exception as e:
                log.error("處理美國 M2 資料時發生錯誤: %s", e)

    if us_record is not None:
        update_us_csv(us_record["full_table"])
        report_lines.append("")
        report_lines.extend(report_us(us_record, args.us_alert_pct, args.us_bubble_pct, args.us_rebound_pct, args.us_buy_pct))

    # --- 台灣：周轉金貸款（跟趨勢圖共用同一份 tw_m2_hist，避免重複抓央行/M2種子資料） ---
    tw_m2_hist = None
    if not args.skip_m2:
        try:
            tw_m2_hist = load_tw_m2_history(args.tw_m2_seed_json, debug=args.debug)
        except Exception as e:
            log.warning("載入台灣M2歷史資料失敗: %s", e)

    if not args.skip_working_capital:
        try:
            report_lines.extend(build_tw_working_capital_report(tw_m2_hist, debug=args.debug))
        except Exception as e:
            log.error("處理台灣周轉金貸款資料時發生錯誤: %s", e)

    # --- 技術指標：KD / MACD 交叉與下一交易日觸發價 ---
    if not args.skip_tech and not args.changes_only:
        for sym in [x.strip() for x in args.tech_symbols.split(",") if x.strip()]:
            try:
                report_lines.extend(build_technical_report(sym))
            except Exception as e:
                log.error("計算 %s 技術指標時發生錯誤: %s", sym, e)

    # --- 趨勢圖 ---
    chart_path = None
    if not args.no_chart:
        try:
            if us_record is not None:
                chart_path = build_trend_chart(
                    fred_key, us_record["full_table"], us_record["debit_col"], args.chart_path,
                    tw_m2_seed_json=args.tw_m2_seed_json, tw_m2_hist=tw_m2_hist, debug=args.debug,
                    tw_mr_df=tw_mr_df,
                )
                if chart_path:
                    report_lines.append("")
                    report_lines.append(f"趨勢圖已存於本機: {chart_path}（未附加於email，請直接到該路徑用瀏覽器打開）")
            else:
                log.warning("沒有美國 FINRA 資料，略過趨勢圖")
        except Exception as e:
            log.error("繪製趨勢圖時發生錯誤: %s", e)

    # --- 價格趨勢濾網現況（放在信末最後一段） ---
    if not args.skip_trend and not args.changes_only:
        view = (args.trend_view or str(config.get("TREND_VIEW") or "")).strip().lower() or None
        if view not in (None, "bearish", "neutral", "bullish"):
            log.warning("TREND_VIEW=%s 不認得 (可用 bearish/neutral/bullish)，略過觀點對照", view)
            view = None
        for sym in [x.strip() for x in args.trend_symbols.split(",") if x.strip()]:
            try:
                report_lines.extend(build_trend_state_report(sym, view=view))
            except Exception as e:
                log.error("計算 %s 趨勢濾網現況時發生錯誤: %s", sym, e)

    # --- Email（只寄文字報告，不附加趨勢圖檔案，避免信箱容量被圖檔佔滿） ---
    if not args.no_email:
        subject = f"融資餘額監控報表 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        body = "\n".join(report_lines).strip() or "本次沒有可用的資料。"
        send_email_report(email_settings, subject, body, attachments=None)


def main():
    parser = argparse.ArgumentParser(description="監控台灣與美國(FINRA)融資餘額，並分別對照該國 M2，附歷史趨勢圖與寄信功能")
    parser.add_argument("--tw-alert-pct", type=float, default=3.0, help="台灣單日變動警示門檻(%%)，預設 3")
    parser.add_argument("--us-alert-pct", type=float, default=5.0, help="FINRA 單月變動警示門檻(%%)，預設 5")
    parser.add_argument("--us-bubble-pct", type=float, default=5.0, help="美國融資/M2比值高於此值視為有泡沫之慮，預設 5.0")
    parser.add_argument("--us-rebound-pct", type=float, default=3.2, help="美國融資/M2比值低於此值視為可能反彈點，預設 3.2")
    parser.add_argument("--us-buy-pct", type=float, default=2.5, help="美國融資/M2比值低於此值視為絕佳歷史買點，預設 2.5")
    parser.add_argument("--fred-api-key", type=str, default=None, help="FRED API Key（也可用環境變數或 config.json）")
    parser.add_argument("--config", type=str, default=DEFAULT_CONFIG_PATH, help="config.json 路徑，預設跟程式同資料夾")
    parser.add_argument("--skip-m2", action="store_true", help="不抓取/計算 M2 與比值，只監控融資餘額本身")
    parser.add_argument("--skip-working-capital", action="store_true",
                         help="不計算台灣周轉金貸款（含年增率Z值與/M2比值）")
    parser.add_argument("--changes-only", action="store_true",
                         help="快速模式：只顯示台美融資餘額較上一期增減多少（金額+百分比），不算M2/比值、不畫圖，跑起來較快")
    parser.add_argument("--skip-tw-mr", action="store_true", help="不處理台灣全市場擔保維持率")
    parser.add_argument("--tw-mr-manual", type=float, default=None, help="手動補一筆台灣維持率(%%)，例如 180.21")
    parser.add_argument("--tw-mr-date", type=str, default=None, help="搭配 --tw-mr-manual 的日期，預設今天，例如 2026-10-29")
    parser.add_argument("--tw-mr-import", type=str, default=None, help="匯入台灣維持率歷史 CSV（至少含日期與維持率兩欄）")
    parser.add_argument("--tw-mr-alert-pct", type=float, default=150.0,
                         help="台灣全市場擔保維持率低於此值發出警示(%%)，預設 150（自訂經驗值，非官方標準）")
    parser.add_argument("--tw-mr-z-min", type=int, default=60,
                         help="台灣維持率累積達此筆數(交易日)後才計算 Z 值，預設 60（約 3 個月）")
    parser.add_argument("--skip-tech", action="store_true", help="不計算 KD/MACD 交叉與下一交易日觸發價")
    parser.add_argument("--tech-symbols", type=str, default="^TWII,^GSPC",
                         help="要算 KD/MACD 的 Yahoo 代碼，逗號分隔，預設 ^TWII,^GSPC（例如加 ^IXIC 或 0050.TW）")
    parser.add_argument("--skip-trend", action="store_true", help="不產生信末的「價格趨勢濾網現況」段落")
    parser.add_argument("--trend-symbols", type=str, default="^TWII,^GSPC",
                         help="趨勢濾網要看的 Yahoo 代碼，逗號分隔，預設 ^TWII,^GSPC")
    parser.add_argument("--trend-view", type=str, default=None, choices=["bearish", "neutral", "bullish"],
                         help="你目前的總經/財報觀點；設定後，趨勢濾網段落會提醒價格行為與你的觀點是否一致（也可在 config.json 設 TREND_VIEW）")
    parser.add_argument("--no-chart", action="store_true", help="不畫歷史趨勢圖")
    parser.add_argument("--chart-path", type=str, default=DEFAULT_CHART_PATH, help="趨勢圖輸出路徑，預設 data/trend_chart.html")
    parser.add_argument("--tw-m2-seed-json", type=str, default=DEFAULT_TW_M2_SEED_JSON,
                         help="台灣M2種子資料JSON路徑（例如財經M平方匯出），預設 data/tw_M2.json，成功匯入一次後會自動改名為 .imported")
    parser.add_argument("--no-email", action="store_true", help="不寄送 Email 報告")
    parser.add_argument("--tw-backfill-days", type=int, default=0, help="回補台灣過去N天的每日歷史資料（會比較慢，一天一個request）")
    parser.add_argument("--loop", action="store_true", help="是否持續執行（適合搭配長時間運行的機器）")
    parser.add_argument("--interval", type=int, default=3600, help="--loop 模式下的執行間隔秒數，預設 3600")
    parser.add_argument("--debug", action="store_true", help="印出除錯資訊")
    args = parser.parse_args()


    config = load_config(args.config)

    if args.loop:
        log.info("進入常駐模式，每 %d 秒執行一次 (Ctrl+C 結束)", args.interval)
        while True:
            run_once(args, config)
            time.sleep(args.interval)
    else:
        run_once(args, config)


if __name__ == "__main__":
    main()
