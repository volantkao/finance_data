import pandas as pd
import numpy as np
import yfinance as yf
import requests
import json
import os
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import warnings
from datetime import datetime
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import io

warnings.simplefilter(action='ignore', category=FutureWarning)

CONFIG_FILE = 'config.json'

# ==========================================
# 🔮 TGA 預測目標設定區
# ==========================================
# ==========================================
# 🛢️ RMP (儲備管理購買) 設定區 —— 每次 NY Fed 公布新一期後手動更新
# ==========================================
# amount_B: 該期 RMP 淨擴表規模 (十億美元)；reinvestment (MBS 本金再投資進 bills) 對資產總額中性，不要算進來
RMP_PLAN = {"amount_B": 10.0, "start": "2026-12-14", "end": "2027-01-14"}

TGA_TARGETS = {
    "Q2_2026": {"date": "2026-06-30", "target_B": 900.0},
    "Q3_2026": {"date": "2026-09-30", "target_B": 950.0},
    "Q4_2026": {"date": "2026-12-31", "target_B": 850.0}
}

def load_config():
    if not os.path.exists(CONFIG_FILE): return None
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f: return json.load(f)
    except Exception as e:
        print(f"⚠️ 讀取 config.json 發生錯誤: {e}")
        return None

def send_email_report(subject, report_text, email_cfg):
    if not email_cfg:
        return
    try:
        print("📧 準備發送純文字 Email 戰報...")
        msg = MIMEMultipart()
        msg['From'] = email_cfg['SENDER_EMAIL']
        msg['To'] = email_cfg['ALERT_EMAIL']
        msg['Subject'] = subject
        msg.attach(MIMEText(report_text, 'plain', 'utf-8'))

        server = smtplib.SMTP(email_cfg['SMTP_SERVER'], email_cfg.get('SMTP_PORT', 587))
        server.starttls()
        server.login(email_cfg['SMTP_USERNAME'], email_cfg['SMTP_PASSWORD'])
        server.send_message(msg)
        server.quit()
        print("✅ 純文字戰報發送成功！(HTML 檔案已保留在硬碟中)")
    except Exception as e:
        print(f"❌ Email 發送失敗: {e}")

# ==========================================
# 📥 數據抓取器 (Fed 底層 + M2 + GEX + AUD/JPY + 財政部發債)
# ==========================================
def get_fred_data(series_id, api_key, start='2020-01-01'):
    url = f"https://api.stlouisfed.org/fred/series/observations?series_id={series_id}&api_key={api_key}&file_type=json&observation_start={start}"
    try:
        res = requests.get(url, timeout=10)
        if res.status_code == 200:
            df = pd.DataFrame(res.json()['observations'])
            df['date'] = pd.to_datetime(df['date'])
            df['value'] = pd.to_numeric(df['value'], errors='coerce')
            return df.set_index('date')[['value']].rename(columns={'value': series_id}).dropna()
    except Exception as e:
        # 錯誤訊息常含完整網址 (帶 api_key)，因此只印例外類型，不印訊息內容，避免金鑰出現在日誌/截圖中
        print(f"⚠️ FRED API 獲取失敗 ({series_id}): {type(e).__name__}")
    return pd.DataFrame()

def get_treasury_net_issuance():
    """
    獲取財政部每日結算的真實公眾持債總額 (Debt Held by the Public)。
    這代表了市場(非政府機構)真正掏出真金白銀買下的美債餘額。
    透過計算其差值，即可精準獲得「淨發債量 (Net Issuance)」。
    """
    print("📥 下載財政部實質發債數據 (Debt to the Penny)...")
    url = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/debt_to_penny"
    params = {
        "sort": "-record_date",
        "page[size]": 30 # 抓取最近30個工作日
    }
    try:
        res = requests.get(url, params=params, timeout=15)
        res.raise_for_status()
        data = res.json()
        df = pd.DataFrame(data['data'])
        df['record_date'] = pd.to_datetime(df['record_date'])
        df['debt_held_public_amt'] = pd.to_numeric(df['debt_held_public_amt']) / 1e9 # 轉換為十億美元 (Billion)
        df = df.set_index('record_date').sort_index()
        return df[['debt_held_public_amt']]
    except Exception as e:
        print(f"⚠️ 財政部 API 獲取失敗: {e}")
        return pd.DataFrame()

# ==========================================
# 🏦 TGA 每日收盤餘額 (Daily Treasury Statement)
# ==========================================
TGA_SOURCE = 'FRED WDTGAL (週三水位)'
TGA_ASOF = None
RES_SOURCE = 'FRED WRBWFRBL (週三水位)'
RES_ASOF = None
RES_INFO = {}   # 準備金「週三實測」與「即時估算」資訊，供報表與圖表使用
CP_ASOF = None
SOFR_ASOF = None

def get_sofr_iorb_spread(fred_key):
    """
    SOFR − IORB (bps)。SOFR 為每日隔夜擔保融資利率 (交易量加權中位數，非平均)，次一營業日公布；
    IORB 為準備金餘額利率 (2021-07-29 起；之前用 IOER 接續)。
    常被當作準備金是否趨近稀缺的觀察指標，但月底/季底/財政部結算日會有短暫尖峰，單日數字雜訊較大。
    """
    print("📥 下載 SOFR − IORB 利差...")
    sofr = get_fred_data('SOFR', fred_key)
    iorb = get_fred_data('IORB', fred_key)
    ioer = get_fred_data('IOER', fred_key)   # 2021-07-28 以前的前身序列
    if sofr is None or sofr.empty or iorb is None or iorb.empty:
        return pd.DataFrame()
    ref = iorb['IORB']
    if ioer is not None and not ioer.empty:
        ref = ref.combine_first(ioer['IOER'])
    d = pd.DataFrame({'SOFR_pct': sofr['SOFR']}).join(ref.rename('IORB_pct'), how='left')
    d['IORB_pct'] = d['IORB_pct'].ffill()   # IORB 只在調整日有值/或較少日期，向後補齊
    d = d.dropna()
    if d.empty:
        return pd.DataFrame()
    d['SOFR_IORB_bps'] = (d['SOFR_pct'] - d['IORB_pct']) * 100
    return d

def get_cp_effr_spread(fred_key):
    """
    3 個月期 AA 級金融商業本票利率 (DCPF3M) − 聯邦基金有效利率 (DFF，備援 EFFR)，單位轉成 bps。
    兩者皆為每日時間點資料 (非平均)，約落後 1 個工作日。
    注意: 3 個月期利率內含「未來三個月政策利率預期 + 信用/期限溢酬 + 跨年資金需求」，不是單純的流動性指標。
    主來源失敗時，退回 FRED 預先算好的 CPFF (3-Month CP minus Fed Funds)。
    """
    print("📥 下載 3 個月期 AA 金融商業本票 vs EFFR 利差...")
    cp = get_fred_data('DCPF3M', fred_key)
    ef = get_fred_data('DFF', fred_key)
    if ef is None or ef.empty:
        ef = get_fred_data('EFFR', fred_key).rename(columns={'EFFR': 'DFF'})
    if cp is not None and not cp.empty and ef is not None and not ef.empty:
        d = cp.join(ef, how='inner').dropna()
        if not d.empty:
            d.columns = ['CP3M_pct', 'EFFR_pct']
            d['CP_EFFR_bps'] = (d['CP3M_pct'] - d['EFFR_pct']) * 100
            return d
    f = get_fred_data('CPFF', fred_key)
    if f is not None and not f.empty:
        print("⚠️ DCPF3M/DFF 不可用，退回 FRED CPFF (僅利差，無 CP 與 EFFR 個別水位)")
        return pd.DataFrame({'CP_EFFR_bps': f['CPFF'] * 100})
    return pd.DataFrame()

def get_tga_from_dts(days_back=120):
    """
    從財政部 Fiscal Data API 抓 DTS Table I 的 TGA 每日收盤餘額 (單位: 百萬美元 -> 轉十億美元)。
    欄位格式近年有變動: 新格式 'Treasury General Account (TGA) Closing Balance' 的數值放在 open_today_bal,
    舊格式 'Treasury General Account (TGA)' 放在 close_today_bal，兩種都處理。
    失敗回傳空 DataFrame，由呼叫端退回 FRED 週資料。
    """
    print("📥 下載 TGA 每日收盤餘額 (Daily Treasury Statement)...")
    url = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/operating_cash_balance"
    start = (pd.Timestamp.today().normalize() - pd.Timedelta(days=days_back)).strftime('%Y-%m-%d')
    params = {
        "fields": "record_date,account_type,open_today_bal,close_today_bal",
        "filter": f"record_date:gte:{start}",
        "sort": "-record_date",
        "page[size]": 10000,
    }
    try:
        res = requests.get(url, params=params, timeout=20)
        res.raise_for_status()
        raw = pd.DataFrame(res.json()['data'])
        if raw.empty:
            return pd.DataFrame()
        raw = raw[raw['account_type'].str.contains('Treasury General Account', case=False, na=False)]
        # 只要「收盤」列: 新格式名稱含 Closing；舊格式名稱不含 Opening
        is_close = raw['account_type'].str.contains('Closing', case=False, na=False)
        is_legacy = ~raw['account_type'].str.contains('Opening|Closing', case=False, na=False)
        raw = raw[is_close | is_legacy].copy()
        close_v = pd.to_numeric(raw['close_today_bal'], errors='coerce')
        open_v = pd.to_numeric(raw['open_today_bal'], errors='coerce')
        raw['val'] = close_v.where(close_v.notna(), open_v)
        raw['record_date'] = pd.to_datetime(raw['record_date'])
        raw = raw.dropna(subset=['val'])
        if raw.empty:
            return pd.DataFrame()
        out = raw.groupby('record_date')['val'].last().sort_index() / 1000.0  # 百萬 -> 十億
        out = out[out > 0]
        return pd.DataFrame({'TGA_DTS_B': out})
    except Exception as e:
        print(f"⚠️ DTS TGA 獲取失敗: {e}")
        return pd.DataFrame()

# ==========================================
# 🔧 資金管線監測 (EFFR−IORB / SOFR99−IORB / SRF 使用量) — 純監測，三個獨立區塊，不做綜合分數
# ==========================================
# v1 驗證結論：這三個指標描述「資金面緊不緊」，在 2018 年以來 8 次標普回檔 >=10% 中命中率與隨機無異，
# 因此只當狀態監測，不納入「跨維度戰略判定」，也不當進出場訊號。
PLUMB_HIST_START = pd.Timestamp('2018-04-02')   # SOFR99 起點
PLUMB_Z_WINDOW, PLUMB_Z_MINP, PLUMB_MAD_FLOOR, PLUMB_Z_TH = 750, 120, 1.0, 2.0
PLUMB_SRF_TH_BN = 1.0

# 圖表配色：鐵灰色背景，其他顏色明顯區分
IRON_BG, IRON_PANEL, IRON_GRID = '#43464B', '#4B4F55', '#6B7078'
PLUMB_C_EFFR, PLUMB_C_S99, PLUMB_C_SRF, PLUMB_C_SHADE = '#FFD60A', '#7CFC00', '#FF9F1C', '#FF4D4D'

def _plumb_mad(x):
    return np.median(np.abs(x - np.median(x)))

def _plumb_robust_z(s):
    """近 750 交易日滾動中位數 / MAD (shift(1) 避免前視)；MAD 下限 1bp 避免利差平坦時 z 爆炸。"""
    med = s.rolling(PLUMB_Z_WINDOW, min_periods=PLUMB_Z_MINP).median().shift(1)
    mad = s.rolling(PLUMB_Z_WINDOW, min_periods=PLUMB_Z_MINP).apply(_plumb_mad, raw=True).shift(1)
    return (s - med) / np.maximum(1.4826 * mad, PLUMB_MAD_FLOOR)

def _plumb_trailing_run(flag):
    n = 0
    for v in flag.values[::-1]:
        if v:
            n += 1
        else:
            break
    return n

def get_plumbing_data(fred_key):
    """
    抓 EFFR / SOFR99 / IORB(接 IOER) / RPONTTLD+RPONTSYD (SRF 與 repo 操作使用量)，算三個獨立區塊。
    獨立於主 df (主 df 以 SPY 交易日為索引且只從 2020 起)，因為 robust z 需要 2018 起的歷史。
    回傳 (blocks 或 None, warnings 清單)；任何失敗都不會丟例外，以免影響每日雷達。
    """
    warns = []
    try:
        print("📥 下載資金管線數據 (EFFR, SOFR99, IORB/IOER, SRF)...")
        raw = {sid: get_fred_data(sid, fred_key, start='2016-01-01') for sid in ['EFFR', 'SOFR99', 'IORB', 'IOER', 'RPONTTLD', 'RPONTSYD']}
        for must in ['EFFR', 'SOFR99', 'IORB']:
            if raw[must] is None or raw[must].empty:
                warns.append(f"⚠️ 【補充指標缺失】未能獲取資金管線所需的 {must}，該區塊將略過。")
                return None, warns
        idx = raw['SOFR99'].index
        idx = idx[idx >= PLUMB_HIST_START]
        iorb = raw['IORB']['IORB']
        if raw['IOER'] is not None and not raw['IOER'].empty:
            iorb = iorb.combine_first(raw['IOER']['IOER'])   # 2021-07-28 以前用 IOER 接續，不接會整段算錯
        d = pd.DataFrame(index=idx)
        d['EFFR'] = raw['EFFR']['EFFR'].reindex(idx)
        d['SOFR99'] = raw['SOFR99']['SOFR99'].reindex(idx)
        d['IORB'] = iorb.reindex(iorb.index.union(idx)).sort_index().ffill().reindex(idx)
        d = d.dropna(subset=['EFFR', 'SOFR99', 'IORB'])

        # SRF 使用量：用自己的日期索引，不跟 SOFR99 的日曆對齊
        # (RPONTSYD/RPONTTLD 當天下午公布，SOFR99 要隔天早上才有；對齊 SOFR99 會把最新 1~2 天的使用量切掉)
        # 合計 (RPONTTLD，含 Agency/MBS 抵押品) 優先，Treasury (RPONTSYD) 補洞/備援
        srf_full = None
        for sid in ['RPONTTLD', 'RPONTSYD']:
            if raw[sid] is not None and not raw[sid].empty:
                part = raw[sid][sid]
                srf_full = part if srf_full is None else srf_full.combine_first(part)
        if srf_full is not None:
            srf_full = srf_full[srf_full.index >= PLUMB_HIST_START].sort_index()
        if srf_full is None or srf_full.empty:
            srf_full = pd.Series(0.0, index=d.index)
            warns.append("⚠️ 【補充指標缺失】未能獲取 SRF 使用量 (RPONTTLD/RPONTSYD)，該項以 0 顯示。")
        if len(d) < PLUMB_Z_MINP + 30:
            warns.append("⚠️ 【補充指標缺失】資金管線歷史資料不足，該區塊將略過。")
            return None, warns

        blocks = {'asof': d.index[-1]}
        for name, col in [('EFFR−IORB', 'EFFR'), ('SOFR99−IORB', 'SOFR99')]:
            sp = (d[col] - d['IORB']) * 100.0
            z = _plumb_robust_z(sp)
            on = (z >= PLUMB_Z_TH).fillna(False)
            run = _plumb_trailing_run(on)
            blocks[name] = dict(
                latest=sp.iloc[-1], chg5=sp.iloc[-1] - sp.iloc[-6], chg20=sp.iloc[-1] - sp.iloc[-21],
                z=z.iloc[-1], on=bool(on.iloc[-1]), run=run, run_start=(on.index[-run] if run else None),
                on20=int(on.iloc[-20:].sum()), on60=int(on.iloc[-60:].sum()),
                med1y=sp.iloc[-252:].median(), pct_all=float((sp <= sp.iloc[-1]).mean() * 100),
                series=sp, z_series=z, on_series=on)
        srf = srf_full
        use = srf >= PLUMB_SRF_TH_BN
        last_use = use[use].index.max() if use.any() else None
        blocks['SRF'] = dict(
            asof=srf.index[-1], latest=srf.iloc[-1], max20=srf.iloc[-20:].max(), max60=srf.iloc[-60:].max(),
            days20=int(use.iloc[-20:].sum()), days60=int(use.iloc[-60:].sum()),
            last_use=last_use, days_since=(None if last_use is None else int((srf.index[-1] - last_use).days)),
            series=srf)
        return blocks, warns
    except Exception as e:
        warns.append(f"⚠️ 【補充指標缺失】資金管線計算失敗 ({e})，該區塊將略過。")
        return None, warns

def plumbing_report_lines(b):
    """產生「資金管線」報表文字 (供 log 使用)。"""
    e, s99, srf = b['EFFR−IORB'], b['SOFR99−IORB'], b['SRF']
    fd = lambda t: '—' if t is None else pd.Timestamp(t).strftime('%Y-%m-%d')
    L = []
    L.append(f"【 🔧 資金管線監測：EFFR−IORB / SOFR99−IORB / SRF 使用量 】 (資料日期: {fd(b['asof'])})")
    L.append("  ℹ️ 描述資金面緊不緊；v1 驗證顯示不具預測股災能力，勿當進出場訊號。三個區塊各自獨立，未納入下方「跨維度戰略判定」。")
    L.append("")
    L.append("  ① EFFR − IORB (越接近 0 / 轉正 = 準備金越緊)")
    L.append(f"    - 最新 {e['latest']:+.1f} bps | 近 1 年中位數 {e['med1y']:+.1f} bps | 5 日變化 {e['chg5']:+.1f} / 20 日變化 {e['chg20']:+.1f} bps")
    L.append(f"    - robust z = {e['z']:+.1f} (門檻 ≥ {PLUMB_Z_TH:g} 視為偏離近 3 年常態) | 歷史百分位 {e['pct_all']:.0f}%")
    L.append(f"    - 狀態 : {'🔴 偏離中' if e['on'] else '🟢 常態'}"
             + (f"，已連續 {e['run']} 個交易日 (自 {fd(e['run_start'])})" if e['on'] else "")
             + f"；近 20 日 {e['on20']} 天、近 60 日 {e['on60']} 天偏離")
    if e['on'] and e['run'] >= 60:
        L.append("    - 註 : 已持續 60 個交易日以上，較像水準換到新的常態 (對照近 1 年中位數)，不是急性壓力事件。")
    L.append("")
    L.append("  ② SOFR99 − IORB (隔夜 repo 利率第 99 百分位，看尾端壓力)")
    L.append(f"    - 最新 {s99['latest']:+.1f} bps | 近 1 年中位數 {s99['med1y']:+.1f} bps | 5 日變化 {s99['chg5']:+.1f} / 20 日變化 {s99['chg20']:+.1f} bps")
    L.append(f"    - robust z = {s99['z']:+.1f} | 歷史百分位 {s99['pct_all']:.0f}%")
    L.append(f"    - 狀態 : {'🔴 偏離中' if s99['on'] else '🟢 常態'}"
             + (f"，已連續 {s99['run']} 個交易日 (自 {fd(s99['run_start'])})" if s99['on'] else "")
             + f"；近 20 日 {s99['on20']} 天、近 60 日 {s99['on60']} 天偏離")
    if s99['on'] and s99['run'] >= 60:
        L.append("    - 註 : 已持續 60 個交易日以上，較像水準換到新的常態，不是急性壓力事件。")
    L.append("    - 註 : 月底、季底、稅期本來就會跳，單日偏離請對照日期。")
    L.append("")
    L.append(f"  ③ 常設回購工具 (SRF) 使用量，Treasury + Agency + MBS 合計 (>= {PLUMB_SRF_TH_BN:g} 十億美元視為有使用) (資料日期: {fd(srf['asof'])})")
    L.append(f"    - 最新 ({fd(srf['asof'])}) {srf['latest']:.2f} 十億美元 | 近 20 日最高 {srf['max20']:.2f} | 近 60 日最高 {srf['max60']:.2f}")
    L.append(f"    - 近 20 日 {srf['days20']} 天、近 60 日 {srf['days60']} 天使用 ≥ {PLUMB_SRF_TH_BN:g}")
    L.append("    - 最近一次使用 : {}{}".format(fd(srf['last_use']), '' if srf['days_since'] is None else f" (距今 {srf['days_since']} 天)"))
    L.append("    - 註 : SRF 使用量是確認指標 (壓力發生後才出現)，不是領先指標。")
    return L

# 橫軸縮放時，只對「資金管線」三個面板依可見範圍自動重新縮放縱軸 (原本四個面板不受影響)
PLUMB_POST_JS = """
var gd = document.getElementById('{plot_id}');
var PS = __SERIES__;
function inRange(ds, lo, hi){ var d = ds.slice(0, 10); return d >= lo.slice(0, 10) && d <= hi.slice(0, 10); }
function rescale(lo, hi){
  var upd = {};
  Object.keys(PS).forEach(function(ax){
    var mn = Infinity, mx = -Infinity;
    PS[ax].forEach(function(p){
      if (p[1] === null || isNaN(p[1]) || !inRange(p[0], String(lo), String(hi))) return;
      if (p[1] < mn) mn = p[1]; if (p[1] > mx) mx = p[1];
    });
    if (mn === Infinity) return;
    if (ax === 'yaxis7') mn = Math.min(mn, 0);
    var pad = (mx - mn) * 0.08 || 1;
    upd[ax + '.range'] = [mn - pad, mx + pad];
  });
  if (Object.keys(upd).length) Plotly.relayout(gd, upd);
}
gd.on('plotly_relayout', function(ev){
  var keys = Object.keys(ev), lo = null, hi = null, reset = false;
  for (var i = 0; i < keys.length; i++){
    var k = keys[i];
    if (/^xaxis\\d*\\.autorange$/.test(k) && ev[k]) reset = true;
    var m = k.match(/^xaxis\\d*\\.range\\[0\\]$/);
    if (m && lo === null){ lo = ev[k]; hi = ev[k.replace('[0]', '[1]')]; }
  }
  if (reset){
    var u = {}; Object.keys(PS).forEach(function(ax){ u[ax + '.autorange'] = true; });
    Plotly.relayout(gd, u); return;
  }
  if (lo !== null) rescale(lo, hi);
});
"""

def add_plumbing_traces(fig, b, start_ts, first_row):
    """把三個面板加進既有 fig (第 first_row ~ first_row+2 列)，回傳要注入 HTML 的 post_script。"""
    one_day = pd.Timedelta(days=1)
    series_for_js = {}
    ax_names = ['yaxis%d' % (first_row + i) for i in range(3)]
    spec = [('EFFR−IORB', PLUMB_C_EFFR, 'EFFR − IORB (bps)', dict(shape='hv')),
            ('SOFR99−IORB', PLUMB_C_S99, 'SOFR99 − IORB (bps)', dict())]
    for i, (k, color, nm, extra) in enumerate(spec):
        row = first_row + i
        sp = b[k]['series']; sp = sp[sp.index >= start_ts]
        z = b[k]['z_series'].reindex(sp.index)
        fig.add_trace(go.Scatter(x=sp.index, y=sp.values, name=nm, line=dict(color=color, width=1.6, **extra),
                                 customdata=z.values,
                                 hovertemplate='%{y:.1f} bps (z=%{customdata:.1f})<extra>' + nm + '</extra>'), row=row, col=1)
        on = b[k]['on_series'].reindex(sp.index).fillna(False)
        run_start, prev = None, None
        for t, v in on.items():
            if v and run_start is None:
                run_start = t
            if (not v) and run_start is not None:
                fig.add_vrect(x0=run_start, x1=prev + one_day, fillcolor=PLUMB_C_SHADE, opacity=0.25, line_width=0, layer='below', row=row, col=1)
                run_start = None
            prev = t
        if run_start is not None:
            fig.add_vrect(x0=run_start, x1=prev + one_day, fillcolor=PLUMB_C_SHADE, opacity=0.25, line_width=0, layer='below', row=row, col=1)
        fig.add_hline(y=0, line_dash='dot', line_color='white', line_width=0.8, row=row, col=1)
        series_for_js[ax_names[i]] = [[t.strftime('%Y-%m-%d'), (None if pd.isna(v) else float(v))] for t, v in sp.items()]
    srf = b['SRF']['series']; srf = srf[srf.index >= start_ts]
    fig.add_trace(go.Bar(x=srf.index, y=srf.values, name='SRF 使用量 ($B)', marker_color=PLUMB_C_SRF,
                         hovertemplate='%{y:.1f} $B<extra>SRF</extra>'), row=first_row + 2, col=1)
    fig.add_hline(y=PLUMB_SRF_TH_BN, line_dash='dot', line_color='white', line_width=0.8, row=first_row + 2, col=1)
    series_for_js[ax_names[2]] = [[t.strftime('%Y-%m-%d'), float(v)] for t, v in srf.items()]
    return PLUMB_POST_JS.replace('__SERIES__', json.dumps(series_for_js))

# ==========================================
# 🇨🇳 USD/CNH 歷史資料保障 (Yahoo CNH=X 歷史常常殘缺，需備援)
# ==========================================
# 實際採用的 CNH 來源 (供即時報價刷新與報表標註使用)。None = 全部失敗
CNH_SOURCE = 'CNH=X'
CNH_MIN_OBS = 80  # 20 日動能 + 60 日滾動視窗，至少需要約 80 筆有效資料

def _cnh_history_ok(s, min_obs=CNH_MIN_OBS):
    """歷史是否足以計算 Z-Score：總筆數夠，且最新一筆不能太舊"""
    if s is None or len(s) == 0:
        return False
    s = s.dropna()
    if len(s) < min_obs:
        return False
    return s.index[-1] >= (pd.Timestamp.now().normalize() - pd.Timedelta(days=14))

def ensure_cnh_history(df_yf, fred_key, col='CNH=X'):
    """
    確保 df_yf[col] 有足夠歷史。依序嘗試：
      1. 批次下載結果本身            (CNH=X，離岸)
      2. 單檔下載 CNH=X / USDCNH=X   (離岸，單檔常比批次完整)
      3. Yahoo CNY=X                 (在岸 CNY 代理)
      4. FRED DEXCHUS                (在岸 CNY 代理，H.10 約有一週延遲)
    回傳 (df_yf, 來源名稱 or None)。來源名稱含「代理」者為在岸 CNY。
    """
    if col in df_yf.columns and _cnh_history_ok(df_yf[col]):
        return df_yf, 'CNH=X'

    n_have = df_yf[col].notna().sum() if col in df_yf.columns else 0
    print(f"⚠️ {col} 批次下載歷史不足 ({n_have} 筆)，啟動備援來源...")

    for alt, label in [('CNH=X', 'CNH=X'), ('USDCNH=X', 'USDCNH=X'), ('CNY=X', 'Yahoo CNY=X (在岸CNY代理)')]:
        try:
            raw = yf.download(alt, start='2020-01-01', progress=False)
            if raw is None or raw.empty:
                continue
            s = raw['Close'] if 'Close' in raw.columns else raw['Adj Close']
            s = s.squeeze()
            if not isinstance(s, pd.Series):
                continue
            s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
            if _cnh_history_ok(s):
                df_yf[col] = s.reindex(df_yf.index)
                print(f"✅ USD/CNH 改用備援來源: {label} ({s.notna().sum()} 筆)")
                return df_yf, label
        except Exception as e:
            print(f"⚠️ CNH 備援 {alt} 失敗: {e}")

    try:
        f = get_fred_data('DEXCHUS', fred_key)
        if not f.empty and _cnh_history_ok(f['DEXCHUS']):
            df_yf[col] = f['DEXCHUS'].reindex(df_yf.index.union(f.index)).ffill().reindex(df_yf.index)
            print(f"✅ USD/CNH 改用備援來源: FRED DEXCHUS (在岸CNY代理, {len(f)} 筆)")
            return df_yf, 'FRED DEXCHUS (在岸CNY代理)'
    except Exception as e:
        print(f"⚠️ CNH 備援 FRED DEXCHUS 失敗: {e}")

    print("❌ USD/CNH 所有來源皆無足夠歷史，Z-Score 將無法計算。")
    return df_yf, None

def get_liquidity_and_gex_data(fred_key):
    global CNH_SOURCE, TGA_SOURCE, TGA_ASOF, RES_SOURCE, RES_ASOF, RES_INFO, CP_ASOF, SOFR_ASOF
    data_warnings = []
    print("📥 下載底層流動性數據 (Fed 總資產, TGA, RRP, 準備金, M2)...")
    
    df_walcl = get_fred_data('WALCL', fred_key)
    # WDTGAL = 週三水位 (與 WALCL 同一時間基準)；舊版用的 WTREGEN 是「週平均」，會落後且與日值有落差
    df_tga = get_fred_data('WDTGAL', fred_key)
    if df_tga is None or df_tga.empty:
        print("⚠️ WDTGAL 獲取失敗，退回 WTREGEN (週平均)")
        df_tga = get_fred_data('WTREGEN', fred_key).rename(columns={'WTREGEN': 'WDTGAL'})
        TGA_SOURCE = 'FRED WTREGEN (週平均, 備援)'
    df_tga_dts = get_tga_from_dts()
    df_rrp = get_fred_data('RRPONTSYD', fred_key)
    # WRBWFRBL = 準備金週三水位；舊版 WRESBAL 是「週平均」，與 WALCL/WDTGAL 時間基準不同
    df_reserves = get_fred_data('WRBWFRBL', fred_key)
    RES_SOURCE = 'FRED WRBWFRBL (週三水位)'
    if df_reserves is None or df_reserves.empty:
        print("⚠️ WRBWFRBL 獲取失敗，退回 WRESBAL (週平均)")
        df_reserves = get_fred_data('WRESBAL', fred_key).rename(columns={'WRESBAL': 'WRBWFRBL'})
        RES_SOURCE = 'FRED WRESBAL (週平均, 備援)'
    RES_ASOF = df_reserves.index[-1] if not df_reserves.empty else None   # 真實最後一筆日期 (ffill 之前)
    df_m2 = get_fred_data('M2SL', fred_key)
    df_hyoas = get_fred_data('BAMLH0A0HYM2', fred_key)
    df_cp = get_cp_effr_spread(fred_key)
    df_sofr = get_sofr_iorb_spread(fred_key)
    
    # 獲取財政部發債數據
    df_debt = get_treasury_net_issuance()
    
    print("📥 下載風險資產對照組與跨市場指標 (SPY, BTC, AUD/JPY, USD/JPY, USD/TWD, USD/KRW, USD/CNH, EUR/USD, DXY)...")
    tickers = ['SPY', 'BTC-USD', 'AUDJPY=X', 'JPY=X', 'TWD=X', 'KRW=X', 'CNH=X', 'EURUSD=X', 'DX-Y.NYB']
    df_yf = yf.download(tickers, start='2020-01-01', progress=False)
    
    if isinstance(df_yf.columns, pd.MultiIndex):
        df_yf = df_yf.xs('Close', axis=1, level=0) if 'Close' in df_yf.columns.levels[0] else df_yf.xs('Adj Close', axis=1, level=0)
    else:
        df_yf = df_yf[['Close']] if 'Close' in df_yf.columns else df_yf[['Adj Close']]
        
    df_yf.index = df_yf.index.tz_localize(None).normalize()

    # USD/CNH 歷史保障 (Yahoo CNH=X 歷史常殘缺 -> 備援鏈)
    df_yf, CNH_SOURCE = ensure_cnh_history(df_yf, fred_key)
    if CNH_SOURCE is None:
        data_warnings.append("⚠️ USD/CNH 所有資料來源皆無足夠歷史，Z-Score 無法計算。")
    elif '代理' in CNH_SOURCE:
        data_warnings.append(f"⚠️ USD/CNH 改用在岸 CNY 代理來源 ({CNH_SOURCE})，與離岸 CNH 可能有差異。")

    df = df_yf.copy()
    
    print("📥 下載 GEX 選擇權微觀結構數據...")
    df_gex = pd.DataFrame()
    
    try:
        gex_url = "https://finance-data.pages.dev/market_history.csv"
        res = requests.get(gex_url, timeout=10)
        res.raise_for_status()
        df_gex_raw = pd.read_csv(io.StringIO(res.text))
        df_gex_raw['date'] = pd.to_datetime(df_gex_raw['date'])
        df_gex_raw = df_gex_raw.set_index('date')
        df_gex = pd.DataFrame({'Total_GEX_B': df_gex_raw['gex'] / 1e9}) 
    except Exception as e:
        warning_msg = f"⚠️ 無法獲取 GEX 數據 (API 異常)。"
        print(warning_msg)
        data_warnings.append(warning_msg)
    
    fred_datasets = {
        'WALCL': df_walcl, 
        'WDTGAL': df_tga, 
        'RRPONTSYD': df_rrp, 
        'WRBWFRBL': df_reserves,
        'M2SL': df_m2,
        'BAMLH0A0HYM2': df_hyoas
    }
    
    core_series = {'WALCL', 'WDTGAL', 'RRPONTSYD', 'WRBWFRBL', 'M2SL'}
    for name, f_df in fred_datasets.items():
        if f_df is not None and not f_df.empty:
            df = df.join(f_df, how='outer')
        else:
            if name in core_series:
                warning_msg = f"🚨 【致命缺失】未能獲取 {name} 數據。系統強制補 0！"
            else:
                warning_msg = f"⚠️ 【補充指標缺失】未能獲取 {name} 數據（非核心流動性數據，系統補 0）。"
            print(warning_msg)
            data_warnings.append(warning_msg)
            df[name] = 0  
            
    if not df_gex.empty: df = df.join(df_gex, how='outer')
    else: df['Total_GEX_B'] = np.nan 
    
    if not df_debt.empty: df = df.join(df_debt, how='outer')
    else: df['debt_held_public_amt'] = np.nan
            
    # DTS 每日 TGA: 先併入 (ffill 之前)，並記下「真實」最後一筆日期
    TGA_ASOF = None
    if not df_tga_dts.empty:
        df = df.join(df_tga_dts, how='outer')
        TGA_ASOF = df_tga_dts.index[-1]
    else:
        df['TGA_DTS_B'] = np.nan
        TGA_ASOF = df_tga.index[-1] if not df_tga.empty else None
    
    # CP-EFFR 利差: ffill 之前併入，並記下真實最後一筆日期
    CP_ASOF = None
    if df_cp is not None and not df_cp.empty:
        df = df.join(df_cp, how='outer')
        CP_ASOF = df_cp.index[-1]
    else:
        data_warnings.append("⚠️ 【補充指標缺失】未能獲取 CP-EFFR 利差 (DCPF3M/DFF/CPFF)，該區塊將略過。")
    
    # SOFR-IORB 利差
    SOFR_ASOF = None
    if df_sofr is not None and not df_sofr.empty:
        df = df.join(df_sofr, how='outer')
        SOFR_ASOF = df_sofr.index[-1]
    else:
        data_warnings.append("⚠️ 【補充指標缺失】未能獲取 SOFR − IORB 利差 (SOFR/IORB)，該區塊將略過。")
    
    df = df.ffill()
    
    if 'SPY' in df.columns:
        df = df.dropna(subset=['SPY'])
    tga_dts_valid = df['TGA_DTS_B'].copy()   # fillna(0) 之前保留 NaN，用來判斷哪些日期有 DTS 實值
    cp_cols = [c for c in ['CP3M_pct', 'EFFR_pct', 'CP_EFFR_bps', 'SOFR_pct', 'IORB_pct', 'SOFR_IORB_bps'] if c in df.columns]
    cp_keep = df[cp_cols].copy() if cp_cols else None   # 利差可為 0/負值，fillna(0) 前保留 NaN 以免被誤判
    df = df.fillna(0)
    if cp_keep is not None:
        for c in cp_cols:
            df[c] = cp_keep[c]
    
    df['WALCL_B'] = df['WALCL'] / 1000
    # DTS 有實值的日期用 DTS 日值，其餘 (較早期) 用 FRED 週三水位
    df['TGA_B'] = np.where(tga_dts_valid.notna() & (tga_dts_valid > 0), tga_dts_valid, df['WDTGAL'] / 1000)
    df['RRP_B'] = df['RRPONTSYD']
    df['Reserves_B'] = df['WRBWFRBL'] / 1000
    df['M2_B'] = df['M2SL']
    df['HYOAS_bps'] = df['BAMLH0A0HYM2'] * 100  # FRED 原始單位為 %，轉換為 bps 更直覺
    
    df['Net_Liquidity'] = df['WALCL_B'] - df['TGA_B'] - df['RRP_B']
    
    # 準備金即時估算 = 最近一個週三實測值 + (現在 Net_Liquidity - 該週三 Net_Liquidity)
    # 假設自該週三起 Fed 總資產不變 (WALCL 每週才更新)，且未計流通貨幣等其他項目變動 -> 僅為估算，非官方數字
    RES_INFO = {}
    if RES_ASOF is not None:
        try:
            anchor_nl = df.loc[:RES_ASOF, 'Net_Liquidity'].iloc[-1]
            wed_b = df.loc[:RES_ASOF, 'Reserves_B'].iloc[-1]
            delta = df['Net_Liquidity'].iloc[-1] - anchor_nl
            if wed_b > 0:
                RES_INFO = {'asof': RES_ASOF, 'wed_B': wed_b, 'delta_B': delta, 'est_B': wed_b + delta, 'source': RES_SOURCE}
        except Exception as e:
            print(f"⚠️ 準備金估算失敗: {e}")
    
    if not df_tga_dts.empty:
        TGA_SOURCE = f"Treasury DTS 每日收盤 (自 {df_tga_dts.index[0].date()} 起; 更早用 FRED 週三水位)"
        # 交叉檢查: DTS 最新值 vs FRED 最近一個週三水位
        try:
            wk = df_tga['WDTGAL'].iloc[-1] / 1000
            wk_dt = df_tga.index[-1]
            dts_v = df_tga_dts['TGA_DTS_B'].iloc[-1]
            if wk > 0 and abs(dts_v - wk) / wk > 0.05:
                data_warnings.append(
                    f"ℹ️ TGA 週水位 ({wk_dt.date()}: {wk:,.1f}B) 與 DTS 最新日值 ({df_tga_dts.index[-1].date()}: {dts_v:,.1f}B) "
                    f"相差 {dts_v - wk:+,.1f}B；報表採用 DTS 日值。")
        except Exception:
            pass
    else:
        data_warnings.append("⚠️ DTS 每日 TGA 獲取失敗，TGA 僅使用 FRED 週資料，最新值可能落後最多一週。")
    
    return df, data_warnings

# ==========================================
# 🧠 流動性與 GEX 引擎 
# ==========================================

# 跨市場匯率動能 Z-Score 對照表 (供計算與「即時報價刷新」共用)
FX_MAP = {
    'AUDJPY=X': 'Z_AUDJPY',
    'JPY=X': 'Z_USDJPY',
    'TWD=X': 'Z_USDTWD',
    'KRW=X': 'Z_USDKRW',
    'CNH=X': 'Z_USDCNH',
    'EURUSD=X': 'Z_EURUSD',
    'DX-Y.NYB': 'Z_DXY',
}

def calc_z_mom(series, window=60, period=20):
    mom = series.diff(period)
    mean = mom.rolling(window, min_periods=20).mean()
    std = mom.rolling(window, min_periods=20).std().replace(0, np.nan)
    return (mom - mean) / std

def fetch_live_fx_quotes(tickers):
    """
    抓取即時匯率報價，取代 yf.download() 批次下載日K棒時可能出現的延遲/停留在前一日收盤價問題。
    使用 yf.Ticker(...).fast_info 取得最新成交價，較貼近 Yahoo 網頁上顯示的即時盤價。
    """
    live_prices = {}
    for ticker in tickers:
        try:
            fi = yf.Ticker(ticker).fast_info
            price = fi.get('last_price') if hasattr(fi, 'get') else getattr(fi, 'last_price', None)
            if price:
                live_prices[ticker] = float(price)
        except Exception as e:
            print(f"⚠️ 即時報價獲取失敗 ({ticker}): {e}")
    return live_prices

def refresh_last_row_with_live_quotes(df, fx_map=FX_MAP):
    """
    用即時報價覆蓋掉「今天」這一列的匯率價格，並針對受影響的欄位重新計算 Z-Score。
    回傳 (更新後的 df, {ticker: (舊價, 新價)} 的字典，供報表標註「即時」用)。
    """
    print("📥 刷新即時匯率報價 (取代日K棒可能的延遲值)...")
    live_tickers = list(fx_map.keys())
    # CNH 若已改用在岸 CNY / FRED 代理，不可用 CNH=X 即時價覆蓋最後一列 (來源不同會造成假跳動)
    if CNH_SOURCE not in ('CNH=X', 'USDCNH=X'):
        live_tickers = [t for t in live_tickers if t != 'CNH=X']
    live_prices = fetch_live_fx_quotes(live_tickers)
    if not live_prices:
        return df, {}

    last_idx = df.index[-1]
    updated = {}
    for ticker, new_price in live_prices.items():
        if ticker in df.columns:
            old_price = df.loc[last_idx, ticker]
            df.loc[last_idx, ticker] = new_price
            updated[ticker] = (old_price, new_price)

    # 只重算真的被更新過的欄位對應的 Z-Score
    for ticker, z_col in fx_map.items():
        if ticker in updated and ticker in df.columns and not (df[ticker] == 0).all():
            fx_series = df[ticker].replace(0, np.nan)
            df[z_col] = calc_z_mom(fx_series, period=20)

    return df, updated

def calculate_liquidity_and_gex_regime(df):
    df['Liq_Change_1M'] = df['Net_Liquidity'].diff(20)
    df['TGA_Change_1M'] = df['TGA_B'].diff(20)
    df['RRP_Change_1M'] = df['RRP_B'].diff(20)
    df['Fed_Change_1M'] = df['WALCL_B'].diff(20)
    df['Z_Liquidity'] = calc_z_mom(df['Net_Liquidity'])

    # 計算淨發債量 (Net Issuance) - 近 20 個交易日 (約一個月) 的公眾持債變化
    if 'debt_held_public_amt' in df.columns:
        df['Net_Issuance_1M'] = df['debt_held_public_amt'].diff(20)
    else:
        df['Net_Issuance_1M'] = np.nan

    m2_steps = df[['M2_B']].drop_duplicates(keep='first').copy()
    m2_steps['M2_Change_Native'] = m2_steps['M2_B'].diff(1)
    m2_mean = m2_steps['M2_Change_Native'].rolling(6, min_periods=3).mean()
    m2_std = m2_steps['M2_Change_Native'].rolling(6, min_periods=3).std().replace(0, np.nan)
    m2_steps['Z_M2_Native'] = (m2_steps['M2_Change_Native'] - m2_mean) / m2_std
    
    df = df.join(m2_steps[['M2_Change_Native', 'Z_M2_Native']])
    df['M2_Change_1M'] = df['M2_Change_Native'].ffill().fillna(0)
    df['Z_M2'] = df['Z_M2_Native'].ffill().fillna(0)

    if 'Total_GEX_B' in df.columns and not df['Total_GEX_B'].isna().all():
        df['GEX_Change_5D'] = df['Total_GEX_B'].diff(5)
        df['Z_GEX'] = calc_z_mom(df['Total_GEX_B'], period=5)
    else:
        df['GEX_Change_5D'] = np.nan
        df['Z_GEX'] = np.nan

    # 跨市場匯率動能 Z-Score (20 日變動的標準化分數，正值=近期偏強上漲，負值=近期偏弱下跌)
    for col, z_col in FX_MAP.items():
        if col in df.columns and not (df[col] == 0).all():
            fx_series = df[col].replace(0, np.nan)
            df[z_col] = calc_z_mom(fx_series, period=20)
        else:
            df[z_col] = np.nan

    # 高收益債 OAS 利差動能 Z-Score (信用市場風險胃納指標，正值=利差走升=信用趨緊)
    if 'HYOAS_bps' in df.columns and not (df['HYOAS_bps'] == 0).all():
        hyoas_series = df['HYOAS_bps'].replace(0, np.nan)
        df['HYOAS_Change_1M'] = hyoas_series.diff(20)
        df['Z_HYOAS'] = calc_z_mom(hyoas_series, period=20)
    else:
        df['HYOAS_Change_1M'] = np.nan
        df['Z_HYOAS'] = np.nan

    # CP-EFFR 利差: 水位 (bps)、20 日變化、動能 Z-Score、近 3 年 (約 756 交易日) 百分位
    if 'CP_EFFR_bps' in df.columns and not df['CP_EFFR_bps'].isna().all():
        df['CP_Change_1M'] = df['CP_EFFR_bps'].diff(20)
        df['Z_CP'] = calc_z_mom(df['CP_EFFR_bps'], period=20)
        df['CP_Pctl_3Y'] = df['CP_EFFR_bps'].rolling(756, min_periods=120).apply(lambda x: (x <= x[-1]).mean() * 100, raw=True)
    else:
        df['CP_Change_1M'] = np.nan
        df['Z_CP'] = np.nan
        df['CP_Pctl_3Y'] = np.nan

    # SOFR-IORB 利差: 水位、5 日中位數 (壓低月底/結算日單日尖峰)、20 日變化、動能 Z-Score、近 3 年百分位
    if 'SOFR_IORB_bps' in df.columns and not df['SOFR_IORB_bps'].isna().all():
        df['SOFR_IORB_5D_med'] = df['SOFR_IORB_bps'].rolling(5, min_periods=3).median()
        df['SOFR_IORB_Change_1M'] = df['SOFR_IORB_bps'].diff(20)
        df['Z_SOFR_IORB'] = calc_z_mom(df['SOFR_IORB_bps'], period=20)
        df['SOFR_IORB_Pctl_3Y'] = df['SOFR_IORB_bps'].rolling(756, min_periods=120).apply(lambda x: (x <= x[-1]).mean() * 100, raw=True)
    else:
        df['SOFR_IORB_5D_med'] = np.nan
        df['SOFR_IORB_Change_1M'] = np.nan
        df['Z_SOFR_IORB'] = np.nan
        df['SOFR_IORB_Pctl_3Y'] = np.nan

    regime = pd.Series('⚖️ 未知', index=df.index)
    for i in range(len(df)):
        z_liq = df['Z_Liquidity'].iloc[i]
        z_m2 = df['Z_M2'].iloc[i]
        if z_liq < -1.0 and z_m2 > 0.5: regime.iloc[i] = '🐊 信用背離 (官方抽水，民間放水撐盤)'
        elif z_liq > 1.5: regime.iloc[i] = '🌊 狂暴放水 (Massive Injection)'
        elif z_liq > 0.5: regime.iloc[i] = '📈 溫和擴張 (Mild Expansion)'
        elif z_liq < -1.5: regime.iloc[i] = '🩸 惡性抽水 (Severe Drain)'
        elif z_liq < -0.5: regime.iloc[i] = '📉 溫和收縮 (Mild Contraction)'
        else: regime.iloc[i] = '⚖️ 水位平穩 (Neutral)'
            
    df['Regime'] = regime
    return df

# ==========================================
# 📊 產出儀表板與發信
# ==========================================
# ==========================================
# 🧺 財政部買回 (Buyback)：交易商出清壓力 (報價/上限 倍數)
# ==========================================
BUYBACK_API = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/buybacks_operations"
BUYBACK_BUCKETS = ["10Y to 20Y", "20Y to 30Y"]   # 長端流動性支持買回 (名目公債)
BUYBACK_ASOF = None

def _buyback_prepare(records):
    """API 回傳的數字多為字串，缺值為 'null'。只留「流動性支持 + 名目公債」且已有結果的操作，金額換算成十億美元。"""
    df = pd.DataFrame(records)
    if df.empty:
        return df
    for c in ['total_par_amt_offered', 'total_par_amt_accepted', 'max_par_amt_redeemed']:
        df[c] = pd.to_numeric(df[c].replace('null', np.nan), errors='coerce') / 1e9
    df['operation_date'] = pd.to_datetime(df['operation_date'])
    df = df[(df['operation_type'] == 'Liquidity Support') & (df['security_type'] == 'Nominal Coupons')]
    df = df[(df['max_par_amt_redeemed'] > 0) & df['total_par_amt_offered'].notna() & df['total_par_amt_accepted'].notna()].copy()
    df['offer_ratio'] = df['total_par_amt_offered'] / df['max_par_amt_redeemed']
    df['fill_pct'] = df['total_par_amt_accepted'] / df['max_par_amt_redeemed'] * 100
    df['take_pct'] = df['total_par_amt_accepted'] / df['total_par_amt_offered'] * 100
    return df.sort_values('operation_date').reset_index(drop=True)

def get_buyback_data():
    """抓 Treasury Fiscal Data 的買回操作紀錄；失敗回傳 (None, 錯誤訊息)。"""
    global BUYBACK_ASOF
    try:
        r = requests.get(BUYBACK_API, params={'filter': 'operation_date:gte:2024-07-01', 'sort': '-operation_date', 'page[size]': 1000}, timeout=20)
        r.raise_for_status()
        df = _buyback_prepare(r.json()['data'])
        if df.empty:
            return None, "API 回傳空資料"
        BUYBACK_ASOF = df['operation_date'].max()
        return df, None
    except Exception as e:
        return None, str(e)

def buyback_report_lines(df, err=None, lookback_days=365, min_hist=8):
    L = []
    if df is None or df.empty:
        return [f"  ❌ 財政部買回資料獲取失敗 ({err})"]
    try:
        for bk in BUYBACK_BUCKETS:
            d = df[df['maturity_bucket'] == bk]
            if d.empty:
                L.append(f"  - {bk.replace(' to ', '–')} : 無資料")
                continue
            last = d.iloc[-1]
            hist = d[(d['operation_date'] < last['operation_date']) &
                     (d['operation_date'] >= last['operation_date'] - pd.Timedelta(days=lookback_days))]['offer_ratio']
            L.append(f"  - {bk.replace(' to ', '–')} 最新 {last['operation_date'].date()} : 報價 {last['total_par_amt_offered']:,.1f}B / 上限 {last['max_par_amt_redeemed']:,.1f}B "
                     f"= {last['offer_ratio']:.1f}x | 成交 {last['total_par_amt_accepted']:,.1f}B (佔上限 {last['fill_pct']:.0f}%，佔報價 {last['take_pct']:.0f}%)")
            recent = d['offer_ratio'].tail(3).tolist()
            L.append(f"      近{len(recent)}次倍數 : " + " → ".join(f"{x:.1f}x" for x in recent))
            if len(hist) >= min_hist:
                med, p90, p25 = hist.median(), np.percentile(hist, 90), np.percentile(hist, 25)
                rank = (hist <= last['offer_ratio']).mean() * 100
                L.append(f"      近1年倍數 (共 {len(hist)} 次) : 中位數 {med:.1f}x | 25% {p25:.1f}x | 90% {p90:.1f}x | 最新值位於 {rank:.0f}% 分位")
                if last['offer_ratio'] >= p90:
                    L.append(f"      🚨 [交易商出清壓力偏高] 報價倍數位於近1年前 10%：交易商想賣的量遠大於財政部願意買的量，常見於資產負債表/庫存吃緊，請對照 SOFR−IORB 與 Fed 常設回購用量")
                elif last['offer_ratio'] <= p25:
                    L.append(f"      🟢 [出清壓力偏低] 報價倍數位於近1年後 25%：交易商拋售意願不強 (也可能是報價偏離市價被財政部拒絕，請看佔報價比例)")
                else:
                    L.append(f"      ⚖️ [出清壓力正常] 倍數在近1年常態區間")
            else:
                L.append(f"      近1年樣本不足 ({len(hist)} 次)，略過分位數比較")
        asof = BUYBACK_ASOF.date() if BUYBACK_ASOF is not None else 'N/A'
        L.append(f"  ℹ️ 資料日期: {asof} | 來源: Treasury Fiscal Data (Buybacks Operations)。看「倍數」而非絕對金額 (單次上限曾由 2B 調到 4B、6B，金額不可跨期直接比較)。")
        L.append("  ℹ️ 買回本身是財政部付現金給交易商 (小額放水)；高倍數是『有人缺現金想賣債』的症狀，不是抽水原因。此區塊為獨立參考，未納入下方「跨維度戰略判定」。")
    except Exception as e:
        L.append(f"  ⚠️ 買回評估計算失敗: {e}")
    return L

# ==========================================
# 🛢️ RMP 補水力度評估：非 Fed 因素的月度拖累 vs RMP 規模
# ==========================================
def rmp_impact_lines(df, plan=None, lookback=252):
    """Net_Liquidity = Fed 資產 − TGA − RRP，因此「非 Fed 拖累」= 20日 TGA 變化 + 20日 RRP 變化 (正值=抽水)。
    維持水位不降所需的 Fed 淨擴表 = max(非 Fed 拖累, 0)。回傳報表文字列表。"""
    plan = plan or RMP_PLAN
    L = []
    try:
        rmp = float(plan['amount_B'])
        drain = (df['TGA_Change_1M'] + df['RRP_Change_1M'])
        valid = (df['TGA_B'] > 0)                      # fillna(0) 造成的早期假 0 值不納入
        hist = drain[valid].dropna().iloc[-lookback:]
        cur = drain.iloc[-1]
        if len(hist) < 60 or pd.isna(cur):
            return ["  ❌ 歷史資料不足，無法評估 RMP 補水力度"]

        liq_chg, fed_chg = df['Liq_Change_1M'].iloc[-1], df['Fed_Change_1M'].iloc[-1]
        try:
            d0, d1 = pd.Timestamp(plan['start']), pd.Timestamp(plan['end'])
            weeks = max((d1 - d0).days / 7.0, 1.0)
            per_week = f" (期間 {plan['start']} ~ {plan['end']}，約每週 {rmp / weeks:.1f}B)"
        except Exception:
            per_week = ""

        L.append(f"  - 本期 RMP 規模 : +{rmp:,.1f} 十億美元 (淨擴表){per_week}")
        L.append(f"  - 近30天官方淨變化 {liq_chg:+,.1f} = Fed 資產 {fed_chg:+,.1f} − 非 Fed 拖累 {cur:+,.1f} (拖累 = TGA變化 + RRP變化，正=抽水，負=放水)")
        if cur > 0:
            L.append(f"  - 維持水位不降，需 Fed 每月淨擴表 : ≈ {cur:,.1f} 十億美元  → RMP 可補 {rmp / cur * 100:,.0f}%")
        else:
            L.append(f"  - 目前非 Fed 拖累為 {cur:+,.1f} (放水)，維持水位不降所需 QE ≈ 0 → RMP 不是這個月水位的決定因素")

        q25, q50, q75, q90 = np.percentile(hist, [25, 50, 75, 90])
        pos = (hist > 0).mean() * 100
        drained = hist[hist > 0]                      # 只看「真的有抽水」的月份
        L.append(f"  - 近 {len(hist)} 個交易日 (約 1 年) 的 20日非 Fed 拖累分布 (正=抽水) : 中位數 {q50:+,.1f} | 25~75% [{q25:+,.1f}, {q75:+,.1f}] | 90% 分位 {q90:+,.1f}")
        if len(drained) >= 10:
            d50, d90 = np.percentile(drained, [50, 90])
            full = (drained <= rmp).mean() * 100
            L.append(f"      單月出現淨抽水的比例 {pos:.0f}% ；只看有抽水的月份 : 中位數 +{d50:,.1f} | 90% 分位 +{d90:,.1f}")
            L.append(f"      → 有抽水的月份中，RMP ({rmp:,.0f}B) 可補中位數抽水的 {rmp / d50 * 100:,.0f}%、補 90% 分位的 {rmp / d90 * 100:,.0f}%；"
                     f"僅 {full:.0f}% 的抽水月份 RMP 可完全抵銷")
        else:
            L.append(f"      單月出現淨抽水的比例 {pos:.0f}% (抽水樣本不足，略過條件式統計)")
        spread = np.median(np.abs(hist - np.median(hist)))
        if spread > 0:
            L.append(f"      RMP 相對月度擺盪 : 為典型擺盪幅度 (中位數絕對偏差 {spread:,.1f}B) 的 {rmp / spread:.2f} 倍")

        # 趨勢口徑：用較長期間平滑 TGA 單月噪音 (受起訖點 TGA 高低影響，僅供參考)
        stock = (df['TGA_B'] + df['RRP_B'])[valid]
        for n, lab in ((252, '1 年'), (126, '半年')):
            if len(stock) > n:
                monthly = (stock.iloc[-1] - stock.iloc[-1 - n]) / (n / 20.0)
                L.append(f"  - 趨勢口徑 (近{lab}平均) : 非 Fed 拖累月均 {monthly:+,.1f} 十億美元/月 (正=抽水，負=放水)")
        # ---- 大水漫灌警示：用腳本自己的 Z_Liquidity 口徑 (calc_z_mom: 20日變化, 60日滾動均值/標準差) ----
        # 假設額外的 Fed 淨擴表 X 一對一加到 20 日變化上 (其他項目不變)，Z' = (mom + X − mean) / std
        nl = df['Net_Liquidity']
        mom = nl.diff(20)
        mu = mom.rolling(60, min_periods=20).mean().iloc[-1]
        sd = mom.rolling(60, min_periods=20).std().iloc[-1]
        mom_now = mom.iloc[-1]
        if pd.notna(mu) and pd.notna(sd) and sd > 0:
            z_now = (mom_now - mu) / sd
            L.append("")
            L.append(f"  🌊 大水漫灌警示 (Z_Liquidity 現值 {z_now:+.2f} | 近60日 20日變化標準差 {sd:,.1f}B, 均值 {mu:+,.1f}B)")
            for z_t, lab in ((0.5, '溫和擴張'), (1.5, '狂暴放水')):
                need = mu + z_t * sd - mom_now
                if need <= 0:
                    L.append(f"      - 已越過 Z>{z_t:+.1f} ({lab})，超出 {-need:,.1f}B")
                else:
                    L.append(f"      - 距離 Z>{z_t:+.1f} ({lab}) 還需額外淨注入 ≈ {need:,.1f}B (本期 RMP {rmp:,.0f}B 佔 {rmp / need * 100:,.0f}%)")
            z_after = (mom_now + rmp - mu) / sd
            L.append(f"      - 若 RMP {rmp:,.0f}B 完全反映且其他不變 : Z ≈ {z_after:+.2f}")
            scen = '  |  '.join(f"{x}B→Z≈{(mom_now + x - mu) / sd:+.1f}" for x in (10, 40, 80, 120))
            L.append(f"      - 情境 (每月再增加 Fed 淨擴表) : {scen}")
            if z_now >= 1.5 or z_after >= 1.5:
                L.append("      🚨 水位已/將進入『狂暴放水』區，逆勢放空需特別謹慎 (請搭配 HY OAS 與價格趨勢，水位訊號≠價格訊號)")
            elif z_now >= 0.5 or z_after >= 0.5:
                L.append("      ⚠️ 水位處於擴張區，放空部位請留意流動性順風 (TGA 擺盪造成的擴張可能很快反轉，請看趨勢口徑)")
            else:
                L.append("      🟢 水位未進入擴張區")
        else:
            L.append("  ⚠️ Z_Liquidity 門檻換算資料不足")
        L.append("  ℹ️ 解讀: 單月拖累多由 TGA 擺盪主導 (稅期、發債結算)；趨勢口徑才接近「結構性漏水」。"
                 "RMP 啟動後會逐步反映在 Fed 總資產 (WALCL 每週四公布)，屆時 Fed 項會轉正。"
                 "未計流通貨幣成長等其他準備金負債項，僅為官方淨流動性口徑。")
    except Exception as e:
        L.append(f"  ⚠️ RMP 評估計算失敗: {e}")
    return L


def generate_integrated_dashboard(df, email_settings=None, warnings_list=None, live_fx_updates=None, plumbing=None):
    live_fx_updates = live_fx_updates or {}
    if df is None or df.empty: return
    print("📊 製作 整合版流動性雷達 HTML...")
    
    df_plot = df.tail(756) 
    
    n_extra = 3 if plumbing else 0   # 有資金管線數據時，多加 3 個面板 (第 5~7 列)
    sub_titles = [
        "1. 萬物定價之錨：官方流動性 (Net Liq) vs 民間信用 (M2) vs 大盤",
        "2. 水庫水位解剖 (Fed 資產, TGA, RRP, 準備金)",
        "3. 官方與民間流動性動能對決 (近一個月淨增減 Z-Score)",
        "4. 短期資金市場壓力：CP3M − EFFR 與 SOFR − IORB 利差 (bps)"
    ]
    row_h = [0.34, 0.25, 0.21, 0.20]
    if n_extra:
        sub_titles += ["5. 資金管線：EFFR − IORB (bps，越接近 0 準備金越緊；紅底 = robust z ≥ 2)",
                       "6. 資金管線：SOFR99 − IORB (bps，隔夜 repo 尾端壓力；紅底 = robust z ≥ 2)",
                       "7. 資金管線：SRF 常設回購工具使用量 ($B)"]
        row_h = [0.22, 0.16, 0.13, 0.13, 0.12, 0.12, 0.12]
    fig = make_subplots(
        rows=4 + n_extra, cols=1, shared_xaxes=True, vertical_spacing=(0.035 if n_extra else 0.05),
        subplot_titles=tuple(sub_titles),
        row_heights=row_h
    )
    
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['Net_Liquidity'], name='Net Liquidity ($B)', line=dict(color='#00FF00', width=3)), row=1, col=1)
    m2_shift = df_plot['Net_Liquidity'].iloc[0] - df_plot['M2_B'].iloc[0]
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['M2_B'] + m2_shift, name='M2 Supply (Aligned Trend)', line=dict(color='cyan', width=2, dash='dot')), row=1, col=1)
    scale_spy = df_plot['Net_Liquidity'].iloc[0] / df_plot['SPY'].iloc[0]
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['SPY'] * scale_spy, name='SPY (Scaled)', line=dict(color='white', width=1.5, dash='dash')), row=1, col=1)
    
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['WALCL_B'], name='Fed Assets (水庫上限)', line=dict(color='#4DA3FF', width=2)), row=2, col=1)
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['TGA_B'], name='TGA (財政部扣款)', line=dict(color='red', width=1.5)), row=2, col=1)
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['RRP_B'], name='RRP (閒置資金)', line=dict(color='#C77DFF', width=1.5)), row=2, col=1)
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['Reserves_B'], name='Bank Reserves (準備金週三實測)', line=dict(color='orange', width=2)), row=2, col=1)
    if RES_INFO:
        fig.add_trace(go.Scatter(x=[df_plot.index[-1]], y=[RES_INFO['est_B']], mode='markers', name='Reserves 即時估算 (非官方)',
                                 marker=dict(symbol='diamond', size=11, color='yellow', line=dict(color='orange', width=1))), row=2, col=1)
    
    fig.add_trace(go.Bar(x=df_plot.index, y=df_plot['Z_Liquidity'], name='官方流動性 Z-Mom', marker_color='rgba(0, 255, 0, 0.6)'), row=3, col=1)
    fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['Z_M2'], name='民間 M2 Z-Mom', line=dict(color='cyan', width=2)), row=3, col=1)
    
    if 'CP_EFFR_bps' in df_plot.columns and not df_plot['CP_EFFR_bps'].isna().all():
        fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['CP_EFFR_bps'], name='CP3M − EFFR (bps)', line=dict(color='#e8553d', width=1.8)), row=4, col=1)
        fig.add_hline(y=0, line_dash='dot', line_color='gray', row=4, col=1)
    if 'SOFR_IORB_bps' in df_plot.columns and not df_plot['SOFR_IORB_bps'].isna().all():
        fig.add_trace(go.Scatter(x=df_plot.index, y=df_plot['SOFR_IORB_bps'], name='SOFR − IORB (bps)', line=dict(color='#4fc3f7', width=1.4)), row=4, col=1)
    
    plumbing_js = None
    if plumbing:
        try:
            plumbing_js = add_plumbing_traces(fig, plumbing, df_plot.index[0], first_row=5)
        except Exception as e:
            print(f"⚠️ 資金管線圖表繪製失敗: {e}")
            plumbing_js = None

    fig.update_layout(title="💧 宏觀第一層：美元底層流動性、準備金與 M2 信用背離雷達", height=1250 + 250 * n_extra, template="plotly_dark", hovermode='x unified',
                      paper_bgcolor=IRON_BG, plot_bgcolor=IRON_PANEL)   # 鐵灰色背景
    fig.update_xaxes(gridcolor=IRON_GRID)
    fig.update_yaxes(gridcolor=IRON_GRID)
    
    filename = "Net_Liquidity_Radar.html" 
    fig.write_html(filename, post_script=plumbing_js, config={'scrollZoom': True, 'displaylogo': False})
    print(f"✅ HTML 已儲存: {filename}")
    
    last = df.iloc[-1]
    
    report = []
    def log(text):
        print(text)
        report.append(text)
        
    log("")
    log("==============================================")
    log(f" 💧 宏觀流動性與微觀 GEX 戰情室 ({df.index[-1].date()})")
    log("==============================================")
    
    if warnings_list:
        log("")
        log("❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗")
        log(" 🚨🚨🚨 系統資料異常警告 🚨🚨🚨")
        for w in warnings_list:
            log(f"  {w}")
        log("❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗❗")
        log("")

    log(f"【 流動性 Regime 】: {last['Regime']}")
    log(f"【 當前真實水位 (M0) 】: {last['Net_Liquidity']:,.2f} 十億美元 (近30天: {last['Liq_Change_1M']:+,.2f} | Z-Score: {last['Z_Liquidity']:+.2f})")
    log(f"【 當前廣義水位 (M2) 】: {last['M2_B']:,.2f} 十億美元 (近30天: {last['M2_Change_1M']:+,.2f} | Z-Score: {last['Z_M2']:+.2f})")
    
    log("")
    log("【 🏦 聯準會核心流動性紅線 (蒙格視角) 】")
    wed_reserves = last['Reserves_B']
    current_rrp = last['RRP_B']
    if RES_INFO:
        res_est = RES_INFO['est_B']
        res_asof = RES_INFO['asof'].strftime('%Y-%m-%d')
        log(f"  - 銀行準備金【週三實測】 : {wed_reserves:,.2f} 十億美元 (H.4.1 資料日期: {res_asof} | 來源: {RES_INFO['source']})")
        log(f"  - 銀行準備金【即時估算】 : ≈ {res_est:,.2f} 十億美元 ⚠️ 估算值，非官方數字 (危險紅線: 3,000 ~ 3,200)")
        log(f"      估算方式 = 週三實測 {wed_reserves:,.2f} + 自 {res_asof} 起官方淨流動性變化 {RES_INFO['delta_B']:+,.2f}；"
            f"假設 Fed 總資產不變、未計流通貨幣等其他項目變動，下次 H.4.1 公布後以實測為準")
        current_reserves = res_est   # 紅線警示以估算值判斷 (較貼近即時)
        if (wed_reserves < 3000) != (res_est < 3000) or (wed_reserves < 3200) != (res_est < 3200):
            log("  ℹ️ 週三實測值與即時估算值落在紅線的不同側，下列警示依【即時估算】判斷，請留意兩者差異。")
    else:
        current_reserves = wed_reserves
        log(f"  - 銀行準備金 (Reserves) : {current_reserves:,.2f} 十億美元 (危險紅線: 3,000 ~ 3,200) (⚠️ 無法計算即時估算，僅為 FRED 最近一筆資料)")
    log(f"  - 隔夜逆回購 (RRP)      : {current_rrp:,.2f} 十億美元 (流動性緩衝墊)")
    
    if current_rrp < 100 and current_reserves < 3200:
        log("  🚨 [致命流動性枯竭] RRP 緩衝墊已耗盡，且準備金逼近/跌破 3 兆美元紅線！隨時可能引發 Repo 市場危機與資產去槓桿。")
    elif current_rrp < 100:
        log("  ⚠️ [緩衝墊見底] RRP 停車場資金枯竭。未來財政部的『淨發債』將直接抽取實體銀行的心臟血液 (準備金)。")
    elif current_reserves < 3200:
        log("  ⚠️ [準備金告急] 準備金已跌至危險邊緣，市場對任何意外的資金緊縮將極度敏感。")
    else:
        log("  🟢 [流動性尚可] 準備金充裕且 RRP 仍具緩衝空間，系統性流動性風險低。")

    log("")
    log("【 🇺🇸 財政部實質發債壓力 (Net Issuance) 】")
    net_issue = last.get('Net_Issuance_1M', np.nan)
    if pd.isna(net_issue):
        log("  ❌ 財政部結算資料獲取失敗")
    else:
        # 正值代表債務增加 = 發行大於到期 = 向市場抽水
        if net_issue > 0:
            log(f"  - 近一個月市場淨吞吐 : +{net_issue:,.2f} 十億美元 (財政部淨發債吸血)")
            if current_rrp < 100:
                log("  🚨 [警報] 由於 RRP 枯竭，這筆淨發債量 100% 轉化為對銀行準備金與市場流動性的『絕對壓力』！")
        else:
            log(f"  - 近一個月市場淨吞吐 : {net_issue:,.2f} 十億美元 (淨償還/縮減，釋放資金回市場)")

    log("")
    if live_fx_updates:
        fetch_time = datetime.now().strftime("%H:%M:%S")
        log(f"【 💱 跨市場風險偏好與美元流動性指標 】 (價格已刷新為即時報價，刷新時間: {fetch_time})")
    else:
        log("【 💱 跨市場風險偏好與美元流動性指標 】 (⚠️ 即時報價刷新失敗，以下為日K批次下載價格，可能有延遲)")

    def log_fx(label, price_col, z_col, hint_pos, hint_neg):
        price = last.get(price_col, np.nan)
        z = last.get(z_col, np.nan)
        if not pd.isna(price) and price != 0:
            if pd.isna(z):
                z_str = "N/A"
                hint = "(⚠️ 數據來源異常，暫無法計算 Z-Score)"
            elif z > 0:
                z_str = f"{z:+.2f}"
                hint = hint_pos
            else:
                z_str = f"{z:+.2f}"
                hint = hint_neg
            live_tag = " 🔴即時" if price_col in live_fx_updates else ""
            log(f"  - {label}{live_tag} : {price:,.3f} (Z-Score: {z_str}) {hint}")
        else:
            log(f"  - {label} : ❌ 數據獲取失敗")

    log_fx("DXY 美元指數 (全球資金鬆緊錨)", 'DX-Y.NYB', 'Z_DXY', "(Z>0=美元走強偏全球緊縮)", "(Z<0=美元走弱偏全球寬鬆)")
    log_fx("EUR/USD (美元強弱鏡像)", 'EURUSD=X', 'Z_EURUSD', "(Z>0=歐元偏強美元偏弱)", "(Z<0=歐元偏弱美元偏強)")
    log_fx("AUD/JPY (風險溫度計)", 'AUDJPY=X', 'Z_AUDJPY', "(Z>0=近期偏強追風險)", "(Z<0=近期偏弱去槓桿)")
    log_fx("USD/JPY (日圓套利/避險)", 'JPY=X', 'Z_USDJPY', "(Z>0=日圓走弱偏套利)", "(Z<0=日圓走強偏避險)")
    log_fx("USD/TWD (台幣資金流)", 'TWD=X', 'Z_USDTWD', "(Z>0=台幣走弱資金外流)", "(Z<0=台幣走強資金回流)")
    log_fx("USD/KRW (韓元資金流)", 'KRW=X', 'Z_USDKRW', "(Z>0=韓元走弱資金外流)", "(Z<0=韓元走強資金回流)")
    log_fx("USD/CNH (人民幣資金流/中國流動性)" + (f" [來源: {CNH_SOURCE}]" if CNH_SOURCE not in ('CNH=X', None) else ""), 'CNH=X', 'Z_USDCNH', "(Z>0=人民幣走弱資金外流)", "(Z<0=人民幣走強資金回流)")

    log("")
    log("【 📉 信用市場風險指標 (HY OAS 高收益債利差) 】")
    current_hyoas = last.get('HYOAS_bps', np.nan)
    hyoas_chg = last.get('HYOAS_Change_1M', np.nan)
    z_hyoas = last.get('Z_HYOAS', np.nan)
    if pd.isna(current_hyoas) or current_hyoas == 0:
        log("  ❌ HY OAS 數據獲取失敗")
    else:
        chg_str = f"{hyoas_chg:+.1f}" if not pd.isna(hyoas_chg) else "N/A"
        z_str = f"{z_hyoas:+.2f}" if not pd.isna(z_hyoas) else "N/A"
        log(f"  - 高收益債利差 (OAS) : {current_hyoas:,.1f} bps (近30天: {chg_str} bps | Z-Score: {z_str})")
        if not pd.isna(z_hyoas) and z_hyoas > 1.0:
            log("  🚨 [信用市場示警] 利差快速走升，代表信用市場風險胃納正在萎縮，這通常比股市更早反映『資金面真的出問題』，而非單純技術性回檔。")
        elif not pd.isna(z_hyoas) and z_hyoas < -1.0:
            log("  🟢 [信用寬鬆] 利差持續收斂，信用市場風險胃納旺盛，資金面尚屬健康。")
        else:
            log("  ⚖️ [信用平穩] 利差變動在正常區間，暫無明顯信用緊縮訊號。")

    log("")
    log("【 🧾 短期資金市場：3個月期 AA 金融商業本票 − EFFR 利差 】")
    cp_bps = last.get('CP_EFFR_bps', np.nan)
    if pd.isna(cp_bps):
        log("  ❌ CP-EFFR 利差數據獲取失敗")
    else:
        cp_asof = CP_ASOF.strftime('%Y-%m-%d') if CP_ASOF is not None else 'N/A'
        cp3m, effr = last.get('CP3M_pct', np.nan), last.get('EFFR_pct', np.nan)
        detail = f" (CP 3M {cp3m:.2f}% − EFFR {effr:.2f}%)" if not (pd.isna(cp3m) or pd.isna(effr)) else ""
        z_cp, pctl, chg_cp = last.get('Z_CP', np.nan), last.get('CP_Pctl_3Y', np.nan), last.get('CP_Change_1M', np.nan)
        log(f"  - 利差水位 : {cp_bps:+.1f} bps{detail} (資料日期: {cp_asof})")
        log(f"  - 近30天變化 : {('N/A' if pd.isna(chg_cp) else f'{chg_cp:+.1f}')} bps | 動能 Z-Score: {('N/A' if pd.isna(z_cp) else f'{z_cp:+.2f}')} | 近 3 年百分位: {('N/A' if pd.isna(pctl) else f'{pctl:.0f}%')}")
        if not pd.isna(z_cp) and z_cp > 1.0:
            log("  🚨 [CP 利差走升] 銀行端短期融資成本相對政策利率明顯上升，可能反映資金趨緊，也可能反映降息預期降溫或跨年資金需求，需搭配其他指標判讀。")
        elif not pd.isna(z_cp) and z_cp < -1.0:
            log("  🟢 [CP 利差收斂] 短期融資成本相對政策利率下降，資金面趨寬鬆。")
        else:
            log("  ⚖️ [CP 利差平穩] 動能在正常區間。")
        log("  ℹ️ 此利差內含未來三個月政策利率預期與跨年需求，並非純流動性指標；本區塊為獨立參考，未納入下方「跨維度戰略判定」。")

    log("")
    log("【 🏧 隔夜 Repo 壓力：SOFR − IORB 利差 】")
    so_bps = last.get('SOFR_IORB_bps', np.nan)
    if pd.isna(so_bps):
        log("  ❌ SOFR − IORB 利差數據獲取失敗")
    else:
        so_asof = SOFR_ASOF.strftime('%Y-%m-%d') if SOFR_ASOF is not None else 'N/A'
        sofr_v, iorb_v = last.get('SOFR_pct', np.nan), last.get('IORB_pct', np.nan)
        so_detail = f" (SOFR {sofr_v:.2f}% − IORB {iorb_v:.2f}%)" if not (pd.isna(sofr_v) or pd.isna(iorb_v)) else ""
        so_med, so_chg = last.get('SOFR_IORB_5D_med', np.nan), last.get('SOFR_IORB_Change_1M', np.nan)
        so_z, so_p = last.get('Z_SOFR_IORB', np.nan), last.get('SOFR_IORB_Pctl_3Y', np.nan)
        fmt = lambda v, f: 'N/A' if pd.isna(v) else format(v, f)
        log(f"  - 利差水位 : {so_bps:+.1f} bps{so_detail} (資料日期: {so_asof}) | 近5日中位數: {fmt(so_med, '+.1f')} bps")
        log(f"  - 近30天變化 : {fmt(so_chg, '+.1f')} bps | 動能 Z-Score: {fmt(so_z, '+.2f')} | 近 3 年百分位: {fmt(so_p, '.0f')}%")
        if so_bps > 0:
            log("  🚨 [SOFR 高於 IORB] 隔夜 repo 融資成本高於準備金利率，常被視為準備金趨近稀缺的訊號；但月底、季底與財政部結算日也會造成單日尖峰，請對照近5日中位數。")
        elif not pd.isna(so_z) and so_z > 1.0:
            log("  ⚠️ [SOFR-IORB 走升] 隔夜融資成本相對準備金利率上升，仍低於 IORB；留意是否為月底等短暫因素。")
        else:
            log("  ⚖️ [隔夜 repo 平穩] SOFR 低於 IORB，準備金目前尚未顯示稀缺跡象。")
        log("  ℹ️ 本區塊為獨立參考，未納入下方「跨維度戰略判定」。")

    if plumbing:
        log("")
        for _line in plumbing_report_lines(plumbing):
            log(_line)

    log("")
    log("【 🧺 財政部買回：交易商出清壓力 (報價 / 上限 倍數) 】")
    _bb_df, _bb_err = get_buyback_data()
    for _line in buyback_report_lines(_bb_df, _bb_err):
        log(_line)

    log("")
    log("【 🌊 宏觀流動性掃描 (近 30 天) 】")
    log(f"  - Fed 總資產 : {last['Fed_Change_1M']:+,.2f} 十億美元")
    log(f"  - 財政部 TGA : {last['TGA_Change_1M']:+,.2f} 十億美元 (正值=抽水)")
    log(f"  - 隔夜 RRP   : {last['RRP_Change_1M']:+,.2f} 十億美元 (負值=放水)")
    log(f"  👉 [官方淨變化]  : {last['Liq_Change_1M']:+,.2f} 十億美元 (動能 Z-Score: {last['Z_Liquidity']:+.2f})")
    log(f"  👉 [民間淨變化]  : {last['M2_Change_1M']:+,.2f} 十億美元 (動能 Z-Score: {last['Z_M2']:+.2f})")

    log("")
    log("【 🛢️ RMP 補水力度評估 (維持水位不降所需 QE vs 儲備管理購買) 】")
    for _line in rmp_impact_lines(df):
        log(_line)

    log("")
    log("【 🔮 財政部 TGA 前瞻預測 (流動性衝擊) 】")
    current_tga = last['TGA_B']
    current_date = df.index[-1]
    
    active_target = None
    for k, v in TGA_TARGETS.items():
        target_dt = pd.to_datetime(v['date'])
        if target_dt >= current_date:
            active_target = v
            break
            
    if active_target:
        target_val = active_target['target_B']
        tga_gap = target_val - current_tga
        log(f"  - 季末目標 ({active_target['date']}) : {target_val:,.2f} 十億美元")
        asof_str = TGA_ASOF.strftime('%Y-%m-%d') if TGA_ASOF is not None else 'N/A'
        log(f"  - 當前 TGA 水位 : {current_tga:,.2f} 十億美元 (資料日期: {asof_str} | 來源: {TGA_SOURCE})")
        if tga_gap > 0:
            log(f"  🔴 剩餘抽水壓力 : {tga_gap:,.2f} 十億美元 (預期財政部將淨發債回補 TGA，流動性面臨逆風)")
        else:
            log(f"  🟢 預期放水空間 : {abs(tga_gap):,.2f} 十億美元 (財政部已達標，後續有望淨支出釋放流動性)")
    else:
        log("  - 目前無有效之未來 TGA 目標預測值。請更新 TGA_TARGETS。")
    
    log("")
    log("【 🎯 選擇權微觀結構掃描 (造市商動態) 】")
    if pd.isna(last['Total_GEX_B']):
        log("  ❌ 今日未獲取到 GEX 數據。")
    else:
        gex_status = "🔴 負 Gamma (危險！造市商助跌)" if last['Total_GEX_B'] < 0 else "🟢 正 Gamma (安全，造市商緩衝)"
        log(f"  - 總 Gamma 曝險 (GEX) : {last['Total_GEX_B']:+,.2f} 十億美元 -> {gex_status}")
        log(f"  - GEX 近 5 日淨變化 : {last['GEX_Change_5D']:+,.2f} 十億美元 (動能 Z-Score: {last['Z_GEX']:+.2f})")
        if last['Total_GEX_B'] < 0:
            log("  🚨 警告: 市場已進入 Gamma Flip 區域！任何壞消息都可能引發閃崩。")

    log("")
    log("【 🧠 跨維度戰略判定 】")
    if '🐊' in last['Regime']: log("  🚨 [信用背離] 聯準會正在縮表抽水，但市場 M2 信用依然在擴張，這解釋了大盤的抗跌。這通常是牛市末升段，風險正在累積。")
    elif last['Z_Liquidity'] > 1.5: log("  🌊 [狂暴放水] 官方水龍頭全開。無腦做多風險資產，享受流動性溢價。")
    elif last['Z_Liquidity'] < -1.5 and last['Z_M2'] < 0: log("  🩸 [全面枯竭] 官方抽水且民間信用萎縮。這是史詩級崩盤的最強共振訊號！立刻清倉！")
    elif last['Z_Liquidity'] > 0: log("  📈 [溫和擴張] 資金面支撐良好，適合逢低建倉。")
    else: log("  📉 [溫和收縮] 水位下降，大盤易受消息面驚嚇，需謹慎操作。")

    log("")
    log("【 🔍 資金面 vs 真實風險 交叉驗證 】")
    z_liq = last['Z_Liquidity']
    z_hyoas = last.get('Z_HYOAS', np.nan)
    z_dxy = last.get('Z_DXY', np.nan)
    if pd.isna(z_hyoas):
        log("  ⚖️ HY OAS 數據不足，暫無法交叉驗證信用市場是否確認流動性壓力。")
    else:
        liq_drain = z_liq < -1.0
        credit_stress = z_hyoas > 1.0
        credit_calm = z_hyoas < 0.5
        if liq_drain and credit_stress:
            log("  🚨 [真實風險確認] 官方流動性枯竭『且』信用利差同步走升，代表這不只是聯準會資產負債表的機制性抽水，而是信用市場已經開始要求更高風險溢酬——這是『真的出問題』的訊號，需高度戒備。")
        elif liq_drain and credit_calm:
            log("  🟡 [機制性抽水，非真實風險] 官方流動性雖然緊縮，但高收益債利差維持平穩，信用市場尚未恐慌。這比較像是準備金/RRP 的機制性水位問題，而非市場對信用風險重新定價，短期內較不至於引發資產拋售連鎖反應。")
        elif not liq_drain and credit_stress:
            log("  ⚠️ [信用市場獨立示警] 整體流動性尚屬正常，但高收益債利差已經走升，代表壓力來自特定信用事件或產業別風險，而非總體資金面，建議留意個別信用債/高風險資產的獨立性風險。")
        else:
            log("  🟢 [資金面與信用面雙重平穩] 流動性水位健康，信用利差也未見異常走升，目前沒有跡象顯示資金面或信用面出現真實壓力。")

        if not pd.isna(z_dxy) and z_dxy > 1.0:
            log("  ℹ️ 補充：DXY 美元指數同步走強 (Z>1)，顯示全球美元流動性正在收緊，若疊加上述任一風險訊號，海外(尤其新興市場/亞洲貨幣)資金外流壓力會更明顯。")

    log("==============================================")
    log("")
    
    if email_settings:
        subject_prefix = "【資料異常】 " if warnings_list else ""
        subject = f"{subject_prefix}💧 流動性與GEX戰報: {last['Regime']}"
        send_email_report(subject, "\n".join(report), email_settings)

if __name__ == "__main__":
    cfg = load_config()
    fred_key = cfg.get("FRED_API_KEY") if cfg else None
    email_settings = cfg.get("EMAIL_SETTINGS") if cfg else None 
    
    if not fred_key:
        print("❌ 缺少 FRED_API_KEY，請檢查 config.json。")
    else:
        df_raw, warnings_list = get_liquidity_and_gex_data(fred_key)
        if not df_raw.empty:
            df_res = calculate_liquidity_and_gex_regime(df_raw)
            df_res, live_fx_updates = refresh_last_row_with_live_quotes(df_res)
            plumbing, plumbing_warns = get_plumbing_data(fred_key)   # 資金管線 (失敗只會略過該區塊，不影響其他部分)
            warnings_list = list(warnings_list or []) + plumbing_warns
            generate_integrated_dashboard(df_res, email_settings, warnings_list, live_fx_updates, plumbing)