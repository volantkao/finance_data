# gasm_mail_v3_abcd.py — V3（CPFF 版）+ ABCD 部位規則
# 以回測得到的四個界限取代原本固定的 50/65 燈號：
#   部位 100% → GASM > A 賣一半；> B 全賣
#   部位 50%  → GASM > B 全賣；< D 全買回
#   部位 0%   → GASM < C 買回一半；< D 全買回（C 只在「曾超過 B」後生效）
# 規則有路徑依賴，部位狀態存在 gasm_signal_log_v3.csv；這是回測規則，不是投資建議。
# 另修正：只處理到美股最後一個真實收盤日，避免收盤前把昨天資料複製成今天。

# gasm_mail_v3.py — GASM 全球會計壓力監控 V3
# V3 重點：
#   * LIQ 的 TED Spread 改用 FRED CPFF（3個月 AA 金融商業票據 − 聯邦基金有效利率）；A2/P2 資料過於稀疏已放棄
#   * 其餘維持 V3 原設計（ACC = 名目10Y + XLF/SPY）
#   * 資料新鮮度檢查：過期序列直接排除（不再靠 ffill 硬撐），並在 Email 列出
#   * 各序列依公布落後(lag)對齊，避免前視偏誤
#   * CPI YoY 改在月資料上算；期限溢酬改用 THREEFYTP10；移除 z_olsi 重複加權
#   * 補用原本抓了沒用的 HYG/LQD（CRD）、FPX（VAL），新增 MOVE（LIQ）
#   * 任一因子缺資料時，用其餘因子重新正規化權重，而不是 NaN 一路傳到總分
#   * 圖表鐵灰色背景；每次執行把結果 upsert 進 gasm_history.csv
import datetime
import json
import os
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import numpy as np
import pandas as pd
import yfinance as yf
from fredapi import Fred
import plotly.graph_objects as go
from plotly.subplots import make_subplots

# ==========================================
# 🔧 設定區
# ==========================================
START_DATE = '1997-01-01'   # A2/P2 商業票據約 1997 起；實際有效起點由 ETF 最早上市日決定
TODAY = pd.Timestamp(datetime.datetime.now().date())
CONFIG_FILE = 'config.json'
VERSION = 'V3'
CACHE_FILE = 'gasm_fred_cache.csv'
HISTORY_FILE = f'gasm_history_{VERSION.lower()}.csv'   # 各版本分開存，避免互相覆蓋
HTML_FILE = f'GASM_Report_{VERSION}.html'

Z_WINDOW = 252 * 2
Z_MIN_PERIODS = 252
MIN_FACTORS = 3             # 至少要有幾個因子才算總分

WEIGHTS = {'IRD': 0.25, 'LIQ': 0.25, 'ACC': 0.20, 'CRD': 0.15, 'VAL': 0.15}  # 人為設定，尚未驗證
# ABCD 界限（D < C < A < B）。預設取實驗文件的保守區域中心，【尚待你確認】
THRESH_A = 65     # 超過 → 賣一半
THRESH_B = 70     # 超過 → 全賣
THRESH_C = 60     # 全賣後，低於 → 買回一半
THRESH_D = 30     # 低於 → 全買回
RATE_ADJ_K = 0.0  # 利率連動：界限 += K × (EFFR − RATE_REF)。實驗建議 -0.5，但證據偏弱，預設關閉
RATE_REF = 2.0
SIGNAL_LOG = 'gasm_signal_log_v3.csv'
POS_LABEL = {1.0: '持股100%', 0.5: '持股50%', 0.0: '空手0%'}

# FRED：code / max_age(可用日起算，超過視為過期) / lag(公布落後天數) / limit(ffill 上限，營業日)
FRED_SPECS = {
    'Real_Yield_10Y':    dict(code='DFII10',             max_age=7,   lag=0,   limit=5),
    'Nominal_10Y':       dict(code='DGS10',              max_age=7,   lag=0,   limit=5),
    'Term_Premium':      dict(code='THREEFYTP10',        max_age=10,  lag=0,   limit=5),   # ACM 10Y 期限溢酬
    'Credit_Spread_Baa': dict(code='BAA10Y',             max_age=7,   lag=0,   limit=5),
    'EFFR':              dict(code='EFFR',               max_age=7,   lag=0,   limit=5),   # 僅供利率連動選項
    'CP_Spread':         dict(code='CPFF',               max_age=7,   lag=0,   limit=5),   # 3M AA 金融 CP − Fed Funds（已是利差）
    'CPI_YoY':           dict(code='CPIAUCSL',           max_age=60,  lag=45,  limit=70,
                              transform=lambda s: s.pct_change(12) * 100),             # 月資料上算 YoY
    'Charge_Off_Rate':   dict(code='CORBLACBS',          max_age=120, lag=150, limit=130),  # 季資料，約落後 5 個月
}

YAHOO_TICKERS = {
    'VIX': '^VIX', 'MOVE': '^MOVE', 'XLF': 'XLF', 'SPY': 'SPY',
    'HYG': 'HYG', 'LQD': 'LQD', 'IPO': 'FPX', 'PSP': 'PSP',
}
YAHOO_MAX_AGE = 7
YAHOO_LIMIT = 5

# 圖表配色：鐵灰背景＋高對比線色
BG = '#4B4F55'
GRID = '#6E737A'
TXT = '#F2F2F2'
FACTOR_COLORS = {'IRD': '#FFD54F', 'LIQ': '#81D4FA', 'ACC': '#A5D6A7', 'CRD': '#F48FB1', 'VAL': '#CE93D8'}


# ==========================================
# 📥 資料獲取
# ==========================================
def load_config():
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        print(f"⚠️ 找不到或無法讀取 {CONFIG_FILE}，將無法使用 API 和 Email")
        return {}


def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            return pd.read_csv(CACHE_FILE, index_col=0, parse_dates=True)
        except Exception:
            pass
    return pd.DataFrame()


def save_cache(cache):
    try:
        cache.to_csv(CACHE_FILE)
    except Exception as e:
        print(f"⚠️ 快取寫入失敗（{type(e).__name__}）")


def to_daily(s, idx, limit):
    """對齊到營業日，ffill 有上限，超過上限就保持 NaN。"""
    s = s[~s.index.duplicated(keep='last')].sort_index()
    return s.reindex(s.index.union(idx)).ffill(limit=limit).reindex(idx)


def fetch_fred(fred_key, idx, health):
    cache = load_cache()
    fred = Fred(api_key=fred_key)
    out = {}
    for name, sp in FRED_SPECS.items():
        raw = None
        try:
            raw = fred.get_series(sp['code'], observation_start=START_DATE).dropna()
        except Exception as e:
            # 不印出例外內容（可能含 API key）
            print(f"⚠️ FRED {name} 抓取失敗（{type(e).__name__}），改用快取")
            if name in cache.columns:
                raw = cache[name].dropna()
        if raw is None or raw.empty:
            health['missing'].append(name)
            continue

        raw.index = pd.to_datetime(raw.index)
        cache = pd.concat([cache.drop(columns=[name], errors='ignore'), raw.rename(name)], axis=1).sort_index()
        n_1y = int((raw.index >= TODAY - pd.Timedelta(days=365)).sum())
        print(f"   {name:<18} 最新 {raw.index[-1]:%Y-%m-%d}　近一年 {n_1y} 筆")

        s = sp['transform'](raw).dropna() if 'transform' in sp else raw
        s = s.copy()
        s.index = s.index + pd.Timedelta(days=sp['lag'])      # 轉成「資料實際可得日」
        age = (TODAY - s.index[-1]).days
        if age > sp['max_age']:
            health['stale'].append(f"{name}（可用資料到 {s.index[-1]:%Y-%m-%d}，已 {age} 天未更新）")
            continue
        out[name] = to_daily(s, idx, sp['limit'])
    save_cache(cache)
    return out


def fetch_yahoo(idx, health):
    out = {}
    last_real = {}
    try:
        data = yf.download(list(YAHOO_TICKERS.values()), start=START_DATE, progress=False)['Close']
    except Exception as e:
        print(f"❌ Yahoo 下載失敗（{type(e).__name__}）")
        health['missing'].extend(YAHOO_TICKERS.keys())
        return out
    data.index = pd.to_datetime(data.index).tz_localize(None)
    for name, ticker in YAHOO_TICKERS.items():
        if ticker not in data.columns or data[ticker].dropna().empty:
            health['missing'].append(name)
            continue
        s = data[ticker].dropna()
        if name in ('SPY', 'VIX'):
            last_real[name] = s.index[-1]
        age = (TODAY - s.index[-1]).days
        if age > YAHOO_MAX_AGE:
            health['stale'].append(f"{name}（最後一筆 {s.index[-1]:%Y-%m-%d}，已 {age} 天）")
            continue
        out[name] = to_daily(s, idx, YAHOO_LIMIT)
    if last_real:
        health['asof'] = min(last_real.values())   # 美股最後一個真實收盤日
    return out


def fetch_data():
    config = load_config()
    fred_key = config.get('FRED_API_KEY')
    health = {'missing': [], 'stale': []}
    if not fred_key or fred_key == "FRED_API_KEY":
        print("❌ 未設定有效 FRED API Key")
        return pd.DataFrame(), health

    idx = pd.bdate_range(START_DATE, TODAY)
    print("📥 正在連接 FRED 資料庫...")
    series = fetch_fred(fred_key, idx, health)
    print("📥 正在從 Yahoo Finance 下載市場數據...")
    series.update(fetch_yahoo(idx, health))
    df = pd.DataFrame(series, index=idx)

    # --- 衍生欄位 ---
    print("🛠️ 正在計算衍生指標...")
    if {'XLF', 'SPY'} <= set(df.columns):
        df['XLF_SPY'] = df['XLF'] / df['SPY']
    if {'HYG', 'LQD'} <= set(df.columns):
        df['HYG_LQD'] = df['HYG'] / df['LQD']

    # DFII10 2003 才開始：僅在其起點之前，用 名目10Y − CPI YoY 補代理值
    if {'Real_Yield_10Y', 'Nominal_10Y', 'CPI_YoY'} <= set(df.columns):
        first = df['Real_Yield_10Y'].first_valid_index()
        if first is not None:
            proxy = df['Nominal_10Y'] - df['CPI_YoY']
            before = df.index < first
            df.loc[before, 'Real_Yield_10Y'] = proxy[before]
    return df, health


# ==========================================
# 🧮 GASM 核心算法
# ==========================================
def zscore(series):
    m = series.rolling(Z_WINDOW, min_periods=Z_MIN_PERIODS).mean()
    sd = series.rolling(Z_WINDOW, min_periods=Z_MIN_PERIODS).std()
    return (series - m) / (sd + 1e-9)


def scale_0_100(series):
    return (50 + series * 16.6).clip(0, 100)


def nz(df, name, sign=1):
    """某欄位的 z 分數；欄位不存在（缺資料/過期）則回傳全 NaN。"""
    if name not in df.columns:
        return pd.Series(np.nan, index=df.index)
    return sign * zscore(df[name])


def avg(*parts):
    return pd.concat(parts, axis=1).mean(axis=1, skipna=True)


def calculate_gasm(df):
    res = pd.DataFrame(index=df.index)
    res['IRD'] = scale_0_100(avg(nz(df, 'Real_Yield_10Y'), nz(df, 'Term_Premium')))
    res['LIQ'] = scale_0_100(avg(nz(df, 'CP_Spread'), nz(df, 'VIX'), nz(df, 'MOVE')))
    res['ACC'] = scale_0_100(avg(nz(df, 'Nominal_10Y'), nz(df, 'XLF_SPY', -1)))
    res['CRD'] = scale_0_100(avg(nz(df, 'Credit_Spread_Baa'), nz(df, 'Charge_Off_Rate'), nz(df, 'HYG_LQD', -1)))
    res['VAL'] = scale_0_100(avg(nz(df, 'PSP', -1), nz(df, 'IPO', -1)))

    w = pd.Series(WEIGHTS)
    vals = res[list(WEIGHTS)]
    avail = vals.notna()
    wsum = (avail * w).sum(axis=1)
    gasm = (vals.fillna(0) * w).sum(axis=1) / wsum.replace(0, np.nan)
    n_factors = avail.sum(axis=1)
    gasm[n_factors < MIN_FACTORS] = np.nan
    res['GASM'] = gasm

    res = res.rolling(5, min_periods=3).mean()
    res['N_FACTORS'] = n_factors
    if 'CP_Spread' in df.columns:
        res['CP_Spread'] = df['CP_Spread']
    return res


# ==========================================
# 💾 歷史累積
# ==========================================
def save_history(res):
    out = res.dropna(subset=['GASM'])
    if os.path.exists(HISTORY_FILE):
        try:
            old = pd.read_csv(HISTORY_FILE, index_col=0, parse_dates=True)
            out = pd.concat([old, out])
            out = out[~out.index.duplicated(keep='last')].sort_index()
        except Exception as e:
            print(f"⚠️ 讀取舊歷史失敗（{type(e).__name__}），以本次結果覆寫")
    try:
        out.to_csv(HISTORY_FILE)
    except Exception as e:
        print(f"⚠️ 歷史檔寫入失敗（{type(e).__name__}）（檔案可能被開啟）")


# ==========================================
# 📊 圖表（鐵灰色背景）
# ==========================================
def generate_report_files(res, df, log=None):
    print("📊 正在生成圖表報告...")
    v = res.dropna(subset=['GASM'])
    if v.empty:
        print("⚠️ 無有效 GASM 資料，略過圖表")
        return None

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.62, 0.38],
                        vertical_spacing=0.06, specs=[[{"secondary_y": True}], [{}]])
    fig.add_trace(go.Scatter(x=v.index, y=v['GASM'], name='GASM',
                             line=dict(color='#FF7043', width=2.6)), row=1, col=1, secondary_y=False)
    if 'SPY' in df.columns:
        spy = df['SPY'].loc[v.index[0]:].dropna()
        fig.add_trace(go.Scatter(x=spy.index, y=spy, name='SPY',
                                 line=dict(color='#FFFFFF', width=1.2, dash='dot')), row=1, col=1, secondary_y=True)
    for f, c in FACTOR_COLORS.items():
        fv = v[f].dropna()
        fig.add_trace(go.Scatter(x=fv.index, y=fv, name=f, line=dict(color=c, width=1.4)), row=2, col=1)

    fig.add_hrect(y0=THRESH_B, y1=100, fillcolor='#FF5252', opacity=0.20, line_width=0, row=1, col=1)
    for lvl, col, nm in ((THRESH_B, '#FF5252', 'B 全賣'), (THRESH_A, '#FFB74D', 'A 賣一半'),
                         (THRESH_C, '#4FC3F7', 'C 買回一半'), (THRESH_D, '#69F0AE', 'D 全買回')):
        fig.add_hline(y=lvl, line=dict(color=col, width=1, dash='dash'), row=1, col=1,
                      annotation_text=f"{nm} {lvl}", annotation_position='top left',
                      annotation_font=dict(color=col, size=11))
    if log is not None and not log.empty:
        acts = log[log['action'].fillna('') != '']
        acts = acts[acts.index.isin(v.index)]
        for key, sym, col, nm in (('賣', 'triangle-down', '#FF5252', '賣出訊號'), ('買', 'triangle-up', '#69F0AE', '買回訊號')):
            sel = acts[acts['action'].str.contains(key)]
            if len(sel):
                fig.add_trace(go.Scatter(x=sel.index, y=v.loc[sel.index, 'GASM'], mode='markers', name=nm,
                                         marker=dict(symbol=sym, size=10, color=col, line=dict(color='#FFFFFF', width=1))),
                              row=1, col=1, secondary_y=False)

    fig.update_layout(title=f"GASM Monitor {VERSION} (Global Accounting Stress)", template='plotly_dark',
                      paper_bgcolor=BG, plot_bgcolor=BG, font=dict(color=TXT),
                      legend=dict(orientation='h', y=1.08), height=820, hovermode='x unified')
    fig.update_yaxes(range=[0, 100], gridcolor=GRID, row=1, col=1, secondary_y=False)
    fig.update_yaxes(gridcolor=GRID, showgrid=False, row=1, col=1, secondary_y=True)
    fig.update_yaxes(range=[0, 100], gridcolor=GRID, row=2, col=1)
    fig.update_xaxes(gridcolor=GRID)
    try:
        fig.write_html(HTML_FILE)
    except Exception as e:
        print(f"⚠️ HTML 寫入失敗（{type(e).__name__}）")
        return None
    return HTML_FILE


# ==========================================
# 🔔 ABCD 部位狀態機
# ==========================================
def step(p, x, A, B, C, D):
    """p: 目前部位 (1.0/0.5/0.0)；x: 當日 GASM；x 為 NaN 時維持原部位。"""
    if x != x:
        return p
    if p == 1.0:
        if x > B:
            return 0.0
        if x > A:
            return 0.5
    elif p == 0.5:
        if x > B:
            return 0.0
        if x < D:
            return 1.0
    else:
        if x < D:
            return 1.0
        if x < C:
            return 0.5
    return p


def action_text(p0, p1):
    if p1 == p0:
        return ''
    if p1 == 1.0:
        return '全部買回'
    if p1 == 0.0:
        return '全部賣出'
    return '賣出一半' if p0 == 1.0 else '買回一半'


def run_machine(g, effr, p0):
    """從部位 p0 起，逐日處理 GASM 序列 g，回傳每日紀錄。"""
    rows, p = [], p0
    for d, x in g.items():
        sh = 0.0
        if RATE_ADJ_K != 0 and effr is not None:
            e = effr.get(d, np.nan)
            if pd.notna(e):
                sh = RATE_ADJ_K * (e - RATE_REF)
        A, B, C, D = THRESH_A + sh, THRESH_B + sh, THRESH_C + sh, THRESH_D + sh
        p_new = step(p, x, A, B, C, D)
        rows.append({'date': d, 'GASM': round(x, 2), 'A_eff': round(A, 1), 'B_eff': round(B, 1),
                     'C_eff': round(C, 1), 'D_eff': round(D, 1), 'position': p_new,
                     'action': action_text(p, p_new)})
        p = p_new
    return pd.DataFrame(rows).set_index('date') if rows else pd.DataFrame()


def update_signals(res, df):
    """讀取既有部位紀錄，只處理新日期；沒有紀錄則從頭重放整份歷史（起始 100%）。"""
    g = res['GASM'].dropna()
    effr = df['EFFR'] if 'EFFR' in df.columns else None
    if RATE_ADJ_K != 0 and effr is None:
        print("⚠️ 啟用利率連動但 EFFR 資料不可用，本次界限不平移")
    log = pd.DataFrame()
    if os.path.exists(SIGNAL_LOG):
        try:
            log = pd.read_csv(SIGNAL_LOG, index_col=0, parse_dates=True)
            log['action'] = log['action'].fillna('')
        except Exception as e:
            print(f"⚠️ 讀取部位紀錄失敗（{type(e).__name__}），改為從頭重放")
            log = pd.DataFrame()
    if log.empty:
        new = run_machine(g, effr, 1.0)
        log = new
    else:
        fresh = g[g.index > log.index[-1]]
        if len(fresh):
            log = pd.concat([log, run_machine(fresh, effr, float(log['position'].iloc[-1]))])
    try:
        log.to_csv(SIGNAL_LOG)
    except Exception as e:
        print(f"⚠️ 部位紀錄寫入失敗（{type(e).__name__}）（檔案可能被開啟）")
    return log


def check_replay(res, df):
    """比對「已持久化的部位」與「從頭重放」是否一致（GASM 歷史被資料修訂時會有差異）。"""
    g = res['GASM'].dropna()
    effr = df['EFFR'] if 'EFFR' in df.columns else None
    fresh = run_machine(g, effr, 1.0)
    old = pd.read_csv(SIGNAL_LOG, index_col=0, parse_dates=True)
    j = old[['position']].join(fresh[['position']], rsuffix='_replay', how='inner')
    diff = j[j['position'] != j['position_replay']]
    print(f"重放比對：共 {len(j)} 日，不一致 {len(diff)} 日")
    if len(diff):
        print(diff.head(10).to_string())


def summarize_signals(log, last_date):
    if log is None or log.empty:
        return None
    pos = log['position']
    changed = pos[pos != pos.shift()]
    since = changed.index[-1] if len(changed) > 1 else log.index[0]
    acts = log[log['action'] != '']
    last = log.iloc[-1]
    return {
        'position': float(pos.iloc[-1]),
        'since': since,
        'last_action': acts['action'].iloc[-1] if len(acts) else '',
        'last_action_date': acts.index[-1] if len(acts) else None,
        'today_action': last['action'] if log.index[-1] == last_date else '',
        'th': (last['A_eff'], last['B_eff'], last['C_eff'], last['D_eff']),
    }


# ==========================================
# 📧 Email（純文字，沿用其他腳本慣例，不夾附件）
# ==========================================
def next_triggers(p, cur, th):
    A, B, C, D = th
    if p == 1.0:
        return [f"GASM > {A:.1f} → 賣出一半（還差 {A - cur:+.1f}）", f"GASM > {B:.1f} → 全部賣出（還差 {B - cur:+.1f}）"]
    if p == 0.5:
        return [f"GASM > {B:.1f} → 全部賣出（還差 {B - cur:+.1f}）", f"GASM < {D:.1f} → 全部買回（還差 {cur - D:+.1f}）"]
    return [f"GASM < {C:.1f} → 買回一半（還差 {cur - C:+.1f}）", f"GASM < {D:.1f} → 全部買回（還差 {cur - D:+.1f}）"]


def build_report(res, health, sig):
    g = res['GASM'].dropna()
    if g.empty or sig is None:
        return None, None
    latest = res.loc[g.index[-1]]
    last_date = g.index[-1].strftime('%Y-%m-%d')
    cur = g.iloc[-1]

    def delta(n):
        return cur - g.iloc[-(n + 1)] if len(g) > n else 0.0

    d3, d5, d21 = delta(3), delta(5), delta(21)
    p = sig['position']

    alerts, prefix = [], ""
    if sig['today_action']:
        alerts.append(f"🔔 [部位訊號] {sig['today_action']}（回測規則假設隔日執行）")
        prefix = f"🔔 [{sig['today_action']}]"
    if d3 > 5:
        alerts.append(f"⚡ [閃電崩盤警示] 3日變動 {d3:+.1f}")
        prefix = prefix or "⚡ [FLASH CRASH]"
    elif d5 > 5:
        alerts.append(f"🌊 [持續賣壓警示] 5日變動 {d5:+.1f}")
        prefix = prefix or "⚠️ [Risk Up]"
    if d21 > 10:
        alerts.append(f"📉 [趨勢惡化] 21日變動 {d21:+.1f}")
    if not prefix:
        prefix = f"[{POS_LABEL[p]}]"
    if health['stale'] or health['missing']:
        prefix += "[資料缺漏]"

    A, B, C, D = sig['th']
    lines = [f"🌍 GASM 全球會計壓力監控 {VERSION}（ABCD 部位規則）", f"資料日（美股最後收盤）: {last_date}",
             f"當前指數: {cur:.2f}", "",
             f"📌 規則建議部位: {POS_LABEL[p]}（自 {sig['since']:%Y-%m-%d} 起）"]
    if sig['last_action']:
        lines.append(f"   最近一次動作: {sig['last_action']}（{sig['last_action_date']:%Y-%m-%d}）")
    lines += [f"   界限 A={A:.1f} 賣一半 / B={B:.1f} 全賣 / C={C:.1f} 買回一半 / D={D:.1f} 全買回",
              "   下一個觸發點:"] + [f"     - {t}" for t in next_triggers(p, cur, sig['th'])] + [""]
    if alerts:
        lines += ["🚨 事件提示："] + alerts + [""]
    lines += ["變動 (交易日):",
              f"  3日  {d3:+.2f}  {'⚡異常' if d3 > 5 else '正常'}",
              f"  5日  {d5:+.2f}  {'🌊異常' if d5 > 5 else '正常'}",
              f"  21日 {d21:+.2f}", "",
              "📊 五大因子 (0-100):"]
    names = {'IRD': '利率壓力', 'LIQ': '流動性', 'ACC': '會計延後', 'CRD': '信用延遲', 'VAL': '估值失真'}
    for k, label in names.items():
        val = latest[k]
        lines.append(f"  {k} ({label}): " + (f"{val:.1f}" if pd.notna(val) else "N/A（資料不足）"))
    if 'CP_Spread' in latest and pd.notna(latest['CP_Spread']):
        lines.append(f"  └ CPFF (3M AA CP − Fed Funds): {latest['CP_Spread']:.2f}%")
    lines.append(f"  有效因子數: {int(latest['N_FACTORS'])}/5")

    if health['stale'] or health['missing']:
        lines += ["", "⚠️ 資料健康檢查："]
        lines += [f"  過期（已排除）: {s}" for s in health['stale']]
        lines += [f"  缺失: {', '.join(health['missing'])}"] if health['missing'] else []
    lines += ["", "※ 此為歷史回測規則（1998–2026 SPY，單邊成本 2bps、T+1 執行）：主要效果是降低最大回撤，",
              "  不是提高報酬；2012 年後多數參數的風險調整報酬不及買進持有。非投資建議。"]
    return f"{prefix} GASM {VERSION} 監控報告: {cur:.1f} ({last_date})", "\n".join(lines)


def send_email_alert(res, health, sig):
    print("📧 準備發送 Email...")
    subject, body = build_report(res, health, sig)
    if subject is None:
        print("⚠️ 無有效 GASM，略過發送")
        return
    print("\n" + body + "\n")

    es = load_config().get('EMAIL_SETTINGS', {})
    sender, password = es.get('SENDER_EMAIL'), es.get('SMTP_PASSWORD')
    receiver, server_addr, port = es.get('ALERT_EMAIL'), es.get('SMTP_SERVER'), es.get('SMTP_PORT')
    if not all([sender, password, receiver, server_addr]):
        print("❌ Email 設定不完整，略過發送。")
        return

    msg = MIMEMultipart()
    msg['From'], msg['To'], msg['Subject'] = sender, receiver, subject
    msg.attach(MIMEText(body, 'plain', 'utf-8'))
    try:
        server = smtplib.SMTP(server_addr, port)
        server.starttls()
        server.login(sender, password)
        server.send_message(msg)
        server.quit()
        print(f"✅ Email 已成功發送至 {receiver}")
    except Exception as e:
        print(f"❌ Email 發送失敗（{type(e).__name__}）")


# ==========================================
# 🚀 主程式
# ==========================================
if __name__ == "__main__":
    import sys
    df, health = fetch_data()
    if not df.empty:
        gasm_res = calculate_gasm(df)
        asof = health.get('asof')
        if asof is not None:
            gasm_res = gasm_res.loc[:asof]          # 丟掉尚無真實收盤的尾端列
        save_history(gasm_res)
        sig_log = update_signals(gasm_res, df)
        if '--check-replay' in sys.argv:
            check_replay(gasm_res, df)
        generate_report_files(gasm_res, df, sig_log)
        last = gasm_res['GASM'].dropna().index[-1] if gasm_res['GASM'].notna().any() else None
        send_email_alert(gasm_res, health, summarize_signals(sig_log, last))
        print("\n=== GASM 監控完成 ===")
