import pandas as pd
import numpy as np

# Load 3-year M15 data
print("Loading 3-year M15 data for Reversal / Inversion Testing...")
df_15m = pd.read_csv('cache_BTC_USDT_15m_3y.csv')
df_15m['datetime'] = pd.to_datetime(df_15m['timestamp'], unit='ms')
df_15m.set_index('datetime', inplace=True)

df_30m = df_15m.resample('30min').agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}).dropna()
df_1h = df_15m.resample('1h').agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}).dropna()
df_4h = df_15m.resample('4h').agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last'}).dropna()
df_1d = df_15m.resample('1D').agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last'}).dropna()

df_4h['ema20'] = df_4h['close'].ewm(span=20, adjust=False).mean()
df_4h['ema50'] = df_4h['close'].ewm(span=50, adjust=False).mean()
h4_bull = (df_4h['ema20'] > df_4h['ema50']).reindex(df_30m.index, method='ffill')

STARTING_CAPITAL = 1000.0
RISK_USD = 10.0 # 1% vốn = 10u mỗi lệnh SL

def run_simulation(signals_df, invert=False):
    bars = signals_df.dropna().reset_index()
    capital = STARTING_CAPITAL
    equity_curve = [capital]
    trades = []
    in_trade = False
    active = None
    
    for i in range(1, len(bars)):
        row = bars.iloc[i]
        
        if in_trade:
            t = active
            c_high = row['high']
            c_low = row['low']
            
            if t['side'] == 'BUY':
                if c_low <= t['curr_sl']:
                    pnl_r = (t['curr_sl'] - t['entry']) / t['sl_dist'] * t['remaining_vol']
                    pnl_usd = pnl_r * RISK_USD
                    t['pnl_r'] += pnl_r
                    t['pnl_usd'] += pnl_usd
                    t['exit_reason'] = 'SL_BE' if t['tp1_hit'] else 'SL'
                    capital += t['pnl_usd']
                    equity_curve.append(capital)
                    trades.append(t)
                    in_trade = False
                    continue
                if not t['tp1_hit'] and c_high >= t['tp1']:
                    t['tp1_hit'] = True
                    r_tp1 = 1.0 * 0.5 # Chốt 50% tại TP1 (1R)
                    t['pnl_r'] += r_tp1
                    t['pnl_usd'] += r_tp1 * RISK_USD
                    t['remaining_vol'] = 0.5
                    t['curr_sl'] = t['entry'] # Kéo BE
                if t['tp1_hit'] and c_high >= t['tp2']:
                    r_tp2 = 2.0 * 0.5 # Chốt 50% tại TP2 (2R)
                    t['pnl_r'] += r_tp2
                    t['pnl_usd'] += r_tp2 * RISK_USD
                    t['exit_reason'] = 'TP2'
                    capital += t['pnl_usd']
                    equity_curve.append(capital)
                    trades.append(t)
                    in_trade = False
                    continue
            elif t['side'] == 'SELL':
                if c_high >= t['curr_sl']:
                    pnl_r = (t['entry'] - t['curr_sl']) / t['sl_dist'] * t['remaining_vol']
                    pnl_usd = pnl_r * RISK_USD
                    t['pnl_r'] += pnl_r
                    t['pnl_usd'] += pnl_usd
                    t['exit_reason'] = 'SL_BE' if t['tp1_hit'] else 'SL'
                    capital += t['pnl_usd']
                    equity_curve.append(capital)
                    trades.append(t)
                    in_trade = False
                    continue
                if not t['tp1_hit'] and c_low <= t['tp1']:
                    t['tp1_hit'] = True
                    r_tp1 = 1.0 * 0.5
                    t['pnl_r'] += r_tp1
                    t['pnl_usd'] += r_tp1 * RISK_USD
                    t['remaining_vol'] = 0.5
                    t['curr_sl'] = t['entry']
                if t['tp1_hit'] and c_low <= t['tp2']:
                    r_tp2 = 2.0 * 0.5
                    t['pnl_r'] += r_tp2
                    t['pnl_usd'] += r_tp2 * RISK_USD
                    t['exit_reason'] = 'TP2'
                    capital += t['pnl_usd']
                    equity_curve.append(capital)
                    trades.append(t)
                    in_trade = False
                    continue
            continue
            
        sig = row.get('signal')
        if sig in ['BUY', 'SELL']:
            orig_sig = sig
            if invert:
                sig = 'SELL' if orig_sig == 'BUY' else 'BUY'
                
            entry = row['close']
            sl_dist = abs(entry - row['sl'])
            if sl_dist <= 0:
                continue
            
            if sig == 'BUY':
                sl = entry - sl_dist
                tp1 = entry + 1.0 * sl_dist
                tp2 = entry + 2.0 * sl_dist
            else:
                sl = entry + sl_dist
                tp1 = entry - 1.0 * sl_dist
                tp2 = entry - 2.0 * sl_dist
                
            active = {
                'side': sig, 'entry': entry, 'sl': sl, 'curr_sl': sl, 'sl_dist': sl_dist,
                'tp1': tp1, 'tp2': tp2, 'tp1_hit': False, 'remaining_vol': 1.0,
                'pnl_r': 0.0, 'pnl_usd': 0.0
            }
            in_trade = True
            
    total_trades = len(trades)
    if total_trades == 0:
        return {'trades': 0, 'winrate': 0, 'pnl_usd': 0, 'pf': 0, 'max_dd_pct': 0}
        
    wins = len([t for t in trades if t['pnl_usd'] > 0])
    losses = len([t for t in trades if t['pnl_usd'] < 0])
    be = len([t for t in trades if t['pnl_usd'] == 0])
    win_rate = (wins / total_trades) * 100
    total_pnl_usd = capital - STARTING_CAPITAL
    
    eq = np.array(equity_curve)
    peak = np.maximum.accumulate(eq)
    dd = (eq - peak) / peak * 100
    max_dd_pct = abs(np.min(dd)) if len(dd) > 0 else 0
    
    gross_win = sum([t['pnl_usd'] for t in trades if t['pnl_usd'] > 0])
    gross_loss = abs(sum([t['pnl_usd'] for t in trades if t['pnl_usd'] < 0]))
    pf = (gross_win / gross_loss) if gross_loss > 0 else 999.0
    
    return {
        'trades': total_trades, 'wins': wins, 'losses': losses, 'be': be,
        'winrate': win_rate, 'pnl_usd': total_pnl_usd, 'final_cap': capital,
        'pf': pf, 'max_dd_pct': max_dd_pct
    }

# ==========================================
# 1. FIBO SÓNG HỒI M30
# ==========================================
def gen_fibo_wave_signals():
    df = df_30m.copy()
    df['h4_bull'] = h4_bull
    rolling_period = 20
    df['sw_high'] = df['high'].shift(1).rolling(rolling_period).max()
    df['sw_low'] = df['low'].shift(1).rolling(rolling_period).min()
    df['wave_range'] = df['sw_high'] - df['sw_low']
    df['signal'] = None
    df['sl'] = 0.0
    
    for i in range(rolling_period + 2, len(df)):
        h4_b = df['h4_bull'].iloc[i]
        c = df['close'].iloc[i]
        o = df['open'].iloc[i]
        h = df['high'].iloc[i]
        l = df['low'].iloc[i]
        sw_h = df['sw_high'].iloc[i]
        sw_l = df['sw_low'].iloc[i]
        rng = df['wave_range'].iloc[i]
        
        if rng < 500.0: continue
        fibo_50 = sw_h - 0.500 * rng
        fibo_618 = sw_h - 0.618 * rng
        fibo_382 = sw_l + 0.382 * rng
        
        if h4_b and (l <= fibo_50) and (c >= fibo_618) and (c > o):
            df.at[df.index[i], 'signal'] = 'BUY'
            df.at[df.index[i], 'sl'] = max(sw_l, c - 400.0)
        elif (not h4_b) and (h >= fibo_50) and (c <= fibo_382) and (c < o):
            df.at[df.index[i], 'signal'] = 'SELL'
            df.at[df.index[i], 'sl'] = min(sw_h, c + 400.0)
    return df

# ==========================================
# 2. MA NỮ C7TT (SWEEP M30)
# ==========================================
def gen_manu_c7tt_signals():
    df = df_30m.copy()
    rolling_period = 10
    prev_h = df['high'].shift(1).rolling(rolling_period).max()
    prev_l = df['low'].shift(1).rolling(rolling_period).min()
    df['signal'] = None
    df['sl'] = 0.0
    
    for i in range(rolling_period + 2, len(df)):
        c = df['close'].iloc[i]
        o = df['open'].iloc[i]
        l = df['low'].iloc[i]
        h = df['high'].iloc[i]
        ph = prev_h.iloc[i]
        pl = prev_l.iloc[i]
        
        if (l < pl) and (c > pl) and (c > o):
            df.at[df.index[i], 'signal'] = 'BUY'
            df.at[df.index[i], 'sl'] = c - max(abs(c - l) + 40.0, 250.0)
        elif (h > ph) and (c < ph) and (c < o):
            df.at[df.index[i], 'signal'] = 'SELL'
            df.at[df.index[i], 'sl'] = c + max(abs(h - c) + 40.0, 250.0)
    return df

# ==========================================
# 3. THUẬN TRẦN ALA TRADING M30
# ==========================================
def gen_thuan_tran_signals():
    df = df_30m.copy()
    df['h4_bull'] = h4_bull
    df['ema20'] = df['close'].ewm(span=20, adjust=False).mean()
    df['signal'] = None
    df['sl'] = 0.0
    
    for i in range(5, len(df)):
        h4_b = df['h4_bull'].iloc[i]
        c = df['close'].iloc[i]
        o = df['open'].iloc[i]
        ema = df['ema20'].iloc[i]
        c1_c, c1_o, c1_h, c1_l = df['close'].iloc[i-1], df['open'].iloc[i-1], df['high'].iloc[i-1], df['low'].iloc[i-1]
        c2_c = df['close'].iloc[i-2]
        c3_c = df['close'].iloc[i-3]
        body1 = abs(c1_c - c1_o)
        rng1 = max(c1_h - c1_l, 0.01)
        
        if h4_b and (c >= ema):
            is_full = (c1_c > c1_o) and (body1 >= 0.58 * rng1) and (c1_l <= ema * 1.002)
            is_3n = (c1_c > c2_c > c3_c) and (min(c1_l, c2_c, c3_c) <= ema * 1.002)
            if is_full or is_3n:
                df.at[df.index[i], 'signal'] = 'BUY'
                df.at[df.index[i], 'sl'] = c - max(abs(c - c1_l) + 50.0, 300.0)
        elif (not h4_b) and (c <= ema):
            is_full = (c1_c < c1_o) and (body1 >= 0.58 * rng1) and (c1_h >= ema * 0.998)
            is_3n = (c1_c < c2_c < c3_c) and (max(c1_h, c2_c, c3_c) >= ema * 0.998)
            if is_full or is_3n:
                df.at[df.index[i], 'signal'] = 'SELL'
                df.at[df.index[i], 'sl'] = c + max(abs(c1_h - c) + 50.0, 300.0)
    return df

print("1. Running Fibo Wave normal vs inverted...")
df_fibo = gen_fibo_wave_signals()
r_fibo_norm = run_simulation(df_fibo, invert=False)
r_fibo_inv = run_simulation(df_fibo, invert=True)

print("2. Running Ma Nu C7TT normal vs inverted...")
df_manu = gen_manu_c7tt_signals()
r_manu_norm = run_simulation(df_manu, invert=False)
r_manu_inv = run_simulation(df_manu, invert=True)

print("3. Running Thuan Tran M30 normal vs inverted...")
df_tt = gen_thuan_tran_signals()
r_tt_norm = run_simulation(df_tt, invert=False)
r_tt_inv = run_simulation(df_tt, invert=True)

print("\n" + "="*80)
print("📊 BẢNG SO SÁNH ĐỐI CHỨNG: ĐÁNH THUẬN VS ĐẢO NGƯỢC TÍN HIỆU (VỐN 1000U - SL 10U)")
print("="*80)

def fmt(r, label):
    pnl_str = f"{'+' if r['pnl_usd'] >= 0 else ''}${r['pnl_usd']:,.2f}"
    return f"{label:<30} | {r['trades']:>5} kèo | Win: {r['winrate']:>5.1f}% | PnL: {pnl_str:>10} | PF: {r['pf']:>4.2f} | DD: -{r['max_dd_pct']:>5.1f}%"

print(fmt(r_fibo_norm, "1. Fibo Sóng Hồi (GỐC)"))
print(fmt(r_fibo_inv,  "   ➔ ĐẢO NGƯỢC (FIBO INVERTED)"))
print("-" * 80)
print(fmt(r_manu_norm, "2. Ma Nữ C7TT (GỐC)"))
print(fmt(r_manu_inv,  "   ➔ ĐẢO NGƯỢC (MA NỮ INVERTED)"))
print("-" * 80)
print(fmt(r_tt_norm,   "3. Thuận Trần M30 (GỐC)"))
print(fmt(r_tt_inv,    "   ➔ ĐẢO NGƯỢC (THUẬN TRẦN INVERTED)"))
print("="*80)
