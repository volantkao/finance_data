import json
import os
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import requests
import yfinance as yf

# ==============================================================================
# GRAY RHINO (LVII) BACKTEST ENGINE
# 與 monitor_advanced.py 的 calculate_lvii_index() / determine_lvii_stage() 對齊
#
# 對齊原則:
#   - 公式、權重、門檻、階段判定 與 monitor_advanced.py 完全相同
#   - 唯一差別: 實盤只算「最後一天」(tail(756) 的 z-score)，
#     回測改成 rolling(756)，逐日算出同一套數字
#   - 資料源與實盤相同: SPY(raw close + volume) / ^VIX / ^TNX / JP10Y(FRED) / STLFSI4(FRED) / JPY=X
#   - 實盤改動公式時，請同步改這裡 (標有 [SYNC] 的區塊)
# ==============================================================================

START = "1990-01-01"
Z_WIN = 756          # 實盤: .tail(756)
JPY_WIN = 252        # 實盤: calculate_cta_jpy_model() 用 1 年 JPY=X 資料算 z
FRED_API = "https://api.stlouisfed.org/fred/series/observations"


# ------------------------------------------------------------------------------
# Data
# ------------------------------------------------------------------------------
def _fetch_yahoo(symbol, start=START):
    # 實盤用 Yahoo chart API 的 raw close (未還原)，所以 auto_adjust=False
    raw = yf.download(symbol, start=start, auto_adjust=False, progress=False)
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    if raw.empty:
        raise RuntimeError(f"Yahoo 抓不到 {symbol}")
    raw.index = pd.to_datetime(raw.index)
    if raw.index.tz is not None:
        raw.index = raw.index.tz_localize(None)
    return raw


def _load_config():
    """讀取 config.json (utf-8)。依序找: 腳本同目錄 -> 上一層 -> 目前工作目錄"""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "config.json"),
        os.path.join(os.path.dirname(here), "config.json"),
        os.path.join(os.getcwd(), "config.json"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    raise FileNotFoundError("找不到 config.json，已搜尋:\n  " + "\n  ".join(candidates))


_FRED_KEY = None


def _get_fred_key():
    global _FRED_KEY
    if _FRED_KEY is None:
        key = _load_config().get("FRED_API_KEY", "")
        if not key or key == "FRED_API_KEY":
            raise RuntimeError("config.json 裡的 FRED_API_KEY 未設定")
        _FRED_KEY = key
    return _FRED_KEY


def _fetch_fred(series_id, start=START):
    """用 FRED 官方 API (observations) 抓資料，回傳 date-indexed Series"""
    params = {
        "series_id": series_id,
        "api_key": _get_fred_key(),
        "file_type": "json",
        "observation_start": start,
    }
    try:
        r = requests.get(FRED_API, params=params, timeout=30)
    except requests.RequestException as e:
        # 不印出完整 URL，避免 API key 外洩到 log
        raise RuntimeError(f"FRED 連線失敗 ({series_id}): {type(e).__name__}") from None

    if r.status_code != 200:
        try:
            msg = r.json().get("error_message", r.text[:200])
        except ValueError:
            msg = r.text[:200]
        raise RuntimeError(f"FRED API 錯誤 {r.status_code} ({series_id}): {msg}")

    obs = r.json().get("observations", [])
    if not obs:
        raise RuntimeError(f"FRED 沒有回傳 {series_id} 的資料")
    df = pd.DataFrame(obs)[["date", "value"]]
    df["date"] = pd.to_datetime(df["date"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")  # "." -> NaN
    return df.dropna().set_index("date")["value"]


def build_frame(spy, vix, tnx, jp10, stress):
    """[SYNC] 對應 calculate_lvii_index() 的資料組裝 (join + ffill + dropna)"""
    df = pd.DataFrame(index=spy.index)
    df["price"] = spy["Close"]
    df["volume"] = spy["Volume"]
    df["price_vix"] = vix["Close"].reindex(df.index)
    df["price_us"] = tnx["Close"].reindex(df.index)
    # 實盤: resample('D').ffill() 後 join，等同 reindex(ffill)
    df["value_jp"] = jp10.reindex(df.index, method="ffill")
    df["value_stress"] = stress.reindex(df.index, method="ffill")
    # 注意: 這裡只 ffill，不 bfill (舊版 bfill 會把未來資料塞回過去)
    df = df.ffill().dropna()
    return df


def fetch_rhino_history():
    print("📥 Fetching data (same sources as monitor_advanced.py)...")
    spy = _fetch_yahoo("SPY")
    vix = _fetch_yahoo("^VIX")
    tnx = _fetch_yahoo("^TNX")
    jp10 = _fetch_fred("IRLTLT01JPM156N")
    stress = _fetch_fred("STLFSI4")          # 從 1993-12 才開始，是回測起點的限制
    try:
        jpy = _fetch_yahoo("JPY=X")["Close"]  # 只用於 S4 的 ttd_slope
    except Exception as e:
        print(f"⚠️ JPY=X 抓取失敗，S4 判定將停用: {e}")
        jpy = None

    if tnx["Close"].max() > 25:
        print("⚠️ ^TNX 出現 >25 的數值，可能有 x10 報價的歷史段，請檢查 US10Y 單位")

    df = build_frame(spy, vix, tnx, jp10, stress)
    df["jpy"] = jpy.reindex(df.index, method="ffill") if jpy is not None else np.nan
    print(f"   資料區間: {df.index[0].date()} ~ {df.index[-1].date()} ({len(df)} 天)")
    return df


# ------------------------------------------------------------------------------
# LVII  [SYNC] 與 monitor_advanced.py 對齊的部分
# ------------------------------------------------------------------------------
def rolling_z(s, win=Z_WIN):
    """calculate_zscore(series.tail(win)) 的逐日版本 (std 同為 ddof=1)"""
    return (s - s.rolling(win).mean()) / s.rolling(win).std()


def calc_ttd_slope(jpy, win=JPY_WIN):
    """
    [SYNC] calculate_cta_jpy_model() 的 stress_slope_val:
      hv = JPY 10日實現波動; slope = hv.diff()
      recent_stress = z(slope)+z(hv) 的最近 3 個點，再做線性回歸取斜率
      3 點回歸斜率 = (y[t] - y[t-2]) / 2；z 用「當天視窗」的 mean/std (與實盤相同)
    """
    hv = jpy.pct_change().rolling(10).std() * np.sqrt(252) * 100
    slope = hv.diff()
    sd_s, sd_h = slope.rolling(win).std(), hv.rolling(win).std()
    return ((slope - slope.shift(2)) / sd_s + (hv - hv.shift(2)) / sd_h) / 2


def get_lock_status(lf, vpd):
    """[SYNC] SLR 幻覺鎖定 (實盤無狀態記憶，逐日獨立判定)"""
    if lf > 0.5 and vpd > 0.3:
        return "LOCKED_S2"
    elif lf > 0.5 and -0.2 <= vpd <= 0.2:
        return "UNLOCKED"
    return "HOLD"


def determine_lvii_stage(lvii, pvd, vpd, csd, lf, ttd_slope, lock_status):
    """[SYNC] 與 monitor_advanced.py 逐字相同"""
    s3_conditions = [lvii >= 1.0, pvd > 1.0, vpd > 0, csd > 0, lf > 0]
    is_s3 = sum(s3_conditions) >= 3

    stage = "S0"
    if is_s3 and ttd_slope is not None and ttd_slope > 0: stage = "S4"
    elif is_s3: stage = "S3"
    elif lvii >= 0 and vpd > 0 and csd <= 0: stage = "S2"
    elif lvii < 0 and pvd >= 1.0: stage = "S1"
    else: stage = "S0"

    if lock_status == "LOCKED_S2":
        if stage in ["S0", "S1"]:
            return "S2 (Locked)"
    return stage


def calculate_rhino_index(df):
    print("🦏 Calculating LVII (rolling version of monitor_advanced.py)...")
    out = pd.DataFrame(index=df.index)

    # --- [SYNC] PVD = z(price_to_high) - z(rv) ---
    price_to_high = df["price"] / df["price"].rolling(252).max()
    rv = df["price"].pct_change().rolling(20).std() * np.sqrt(252) * 100
    out["PVD"] = rolling_z(price_to_high) - rolling_z(rv)

    # --- [SYNC] VPD = -z(VIX - rv) ---
    out["VPD"] = -1 * rolling_z(df["price_vix"] - rv)

    # --- [SYNC] CSD = z(US10Y - JP10Y) + z(STLFSI4) ---
    out["CSD"] = rolling_z(df["price_us"] - df["value_jp"]) + rolling_z(df["value_stress"])

    # --- [SYNC] LF = z(Amihud) ---
    amihud = df["price"].pct_change().abs() / (df["price"] * df["volume"]) * 1e9
    amihud = amihud.replace([np.inf, -np.inf], np.nan).fillna(0)
    out["LF"] = rolling_z(amihud)

    # --- [SYNC] LVII 合成 (權重 0.30 / 0.25 / 0.25 / 0.20，無額外平滑) ---
    out["LVII"] = 0.30 * out["PVD"] + 0.25 * out["VPD"] + 0.25 * out["CSD"] + 0.20 * out["LF"]

    # --- S4 用的 ttd_slope ---
    out["ttd_slope"] = calc_ttd_slope(df["jpy"]) if df["jpy"].notna().any() else np.nan

    # --- 階段判定 (逐日呼叫與實盤同一份邏輯) ---
    stages, locks = [], []
    for row in out.itertuples():
        if np.isnan(row.LVII):
            stages.append("N/A"); locks.append("N/A"); continue
        lock = get_lock_status(row.LF, row.VPD)
        stages.append(determine_lvii_stage(row.LVII, row.PVD, row.VPD, row.CSD,
                                           row.LF, row.ttd_slope, lock))
        locks.append(lock)
    out["stage"] = stages
    out["lock"] = locks
    return out


# ------------------------------------------------------------------------------
# Plot
# ------------------------------------------------------------------------------
STAGE_COLOR = {"S0": "palegreen", "S1": "gold", "S2": "orange", "S3": "red", "S4": "black"}


def plot_rhino_backtest(df, res):
    print("📈 Plotting...")
    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1, figsize=(13, 12), sharex=True, gridspec_kw={"height_ratios": [3, 1.3, 1.3]}
    )

    ax1.plot(df.index, df["price"], color="blue", linewidth=1)
    ax1.set_yscale("log")
    ax1.set_ylabel("SPY (Log)")
    ax1.set_title(f"LVII Backtest ({res.index[0].year}-{res.index[-1].year}) — aligned with monitor_advanced.py",
                  fontsize=14, fontweight="bold")
    ax1.grid(True, alpha=0.3)

    # 以「連續同階段」為一段畫背景色帶 (S0 不畫；S2 (Locked) 視為 S2)
    base = res["stage"].str.split(" ").str[0]
    run_id = (base != base.shift()).cumsum()
    for _, seg in base.groupby(run_id):
        color = STAGE_COLOR.get(seg.iloc[0])
        if color is None or seg.iloc[0] == "S0":
            continue
        end = seg.index[-1] + pd.Timedelta(days=1)
        for ax in (ax1, ax2):
            ax.axvspan(seg.index[0], end, color=color, alpha=0.25, linewidth=0)

    ax2.plot(res.index, res["LVII"], color="darkred", linewidth=1, label="LVII")
    ax2.axhline(1.0, color="red", linestyle="--", linewidth=0.8, label="LVII = 1.0 (one of the S3 conditions)")
    ax2.axhline(0.0, color="orange", linestyle="--", linewidth=0.8, label="LVII = 0")
    ax2.set_ylabel("LVII")
    ax2.legend(loc="upper left", fontsize=8)

    for name, c in [("PVD", "tab:blue"), ("VPD", "tab:green"), ("CSD", "tab:purple"), ("LF", "tab:gray")]:
        ax3.plot(res.index, res[name], linewidth=0.8, label=name, color=c)
    ax3.axhline(0, color="black", linewidth=0.5)
    ax3.set_ylabel("Components (Z)")
    ax3.legend(loc="upper left", ncol=4, fontsize=8)

    events = {"2000-03": "Dot-com Peak", "2007-10": "Subprime Peak", "2018-09": "Volmageddon Setup",
              "2020-02": "Pre-Covid High", "2021-12": "Post-Covid Bubble"}
    ymax = ax1.get_ylim()[1]
    for dt_str, label in events.items():
        dt = pd.to_datetime(dt_str)
        if res.index[0] <= dt <= res.index[-1]:
            ax1.axvline(dt, color="darkblue", linewidth=0.6, alpha=0.5)
            ax1.text(dt, ymax, label, rotation=90, va="top", fontsize=8, color="darkblue")

    plt.tight_layout()
    plt.show()


# ------------------------------------------------------------------------------
if __name__ == "__main__":
    try:
        df = fetch_rhino_history()
        res = calculate_rhino_index(df)
        valid = res[res["stage"] != "N/A"]

        last = valid.iloc[-1]
        print(f"\n[最新 {valid.index[-1].date()}] 應與 monitor_advanced.py 輸出一致:")
        print(f"   LVII: {last['LVII']:.2f}   階段: {last['stage']}   Lock: {last['lock']}")
        print(f"   PVD: {last['PVD']:.2f}  VPD: {last['VPD']:.2f}  CSD: {last['CSD']:.2f}  LF: {last['LF']:.2f}")

        print("\n階段分布 (交易日占比):")
        print((valid["stage"].str.split(" ").str[0].value_counts(normalize=True).sort_index() * 100).round(1).to_string())

        valid.to_csv("lvii_backtest_result.csv")
        plot_rhino_backtest(df, valid)
        print("\n✅ Done. 明細已存 lvii_backtest_result.csv")
    except Exception as e:
        print(f"❌ Error: {e}")
        raise
