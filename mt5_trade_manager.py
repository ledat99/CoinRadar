"""
MT5 TRADE MANAGER FOR EXNESS
Quản lý kết nối, tính toán khối lượng lệnh (Lot size) theo % rủi ro vốn,
và tự động đặt lệnh (Market / Pending Limit / Dời SL / Đóng lệnh) lên Exness MT5.
"""

import os
import time
import math
import MetaTrader5 as mt5

# Cấu hình tài khoản Exness
MT5_PATH = r"C:\Program Files\MetaTrader 5\terminal64.exe"
MT5_LOGIN = int(os.getenv("EXNESS_MT5_LOGIN", 416654611))
MT5_PASSWORD = os.getenv("EXNESS_MT5_PASSWORD", "#Nguyenlam99")
MT5_SERVER = os.getenv("EXNESS_MT5_SERVER", "Exness-MT5Trial14")

# Cấu hình Rủi ro (Risk)
RISK_PERCENT = float(os.getenv("MT5_RISK_PERCENT", 5.0)) # 5.0% vốn mỗi lệnh
MAX_RISK_USD = float(os.getenv("MT5_MAX_RISK_USD", 500.0)) # Trần rủi ro tối đa nếu có biến động
ENABLE_MT5_AUTOTRADE = os.getenv("ENABLE_MT5_AUTOTRADE", "true").lower() in ["true", "1", "yes"]

# Mapping symbol Exness Standard account (thường có hậu tố 'm')
SYMBOL_MAP = {
    'GOLD': 'XAUUSDm',
    'BTC': 'BTCUSDm',
    'ETH': 'ETHUSDm',
    'XAUUSD': 'XAUUSDm',
    'BTCUSD': 'BTCUSDm',
    'BTCUSDT': 'BTCUSDm',
    'ETHUSD': 'ETHUSDm',
    'ETHUSDT': 'ETHUSDm'
}

def ensure_mt5_connected():
    """Đảm bảo kết nối và đăng nhập tài khoản MT5 Exness."""
    if not mt5.initialize(MT5_PATH):
        print(f"[MT5] Lỗi khởi tạo terminal: {mt5.last_error()}")
        return False
        
    term_info = mt5.terminal_info()
    acc_info = mt5.account_info()
    
    if acc_info is not None and acc_info.login == MT5_LOGIN and acc_info.server == MT5_SERVER:
        return True
        
    authorized = mt5.login(login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER)
    if not authorized:
        print(f"[MT5] Đăng nhập thất bại ({MT5_LOGIN}@{MT5_SERVER}): {mt5.last_error()}")
        return False
        
    print(f"[MT5] Đã kết nối thành công: {MT5_LOGIN}@{MT5_SERVER} | Balance: ${mt5.account_info().balance:,.2f}")
    return True

def get_account_summary():
    """Lấy thông tin số dư tài khoản Exness và trạng thái lệnh mở."""
    if not ensure_mt5_connected():
        return None
    acc = mt5.account_info()
    if not acc:
        return None
    
    # Lấy danh sách lệnh đang chạy trên MT5
    positions = mt5.positions_get()
    open_positions = []
    total_floating_pnl = 0.0
    if positions:
        for p in positions:
            p_type_str = "BUY (LONG)" if p.type == mt5.POSITION_TYPE_BUY else "SELL (SHORT)"
            total_floating_pnl += p.profit
            open_positions.append({
                'ticket': p.ticket,
                'symbol': p.symbol,
                'type': p_type_str,
                'volume': p.volume,
                'open_price': p.price_open,
                'current_price': p.price_current,
                'sl': p.sl,
                'tp': p.tp,
                'profit': p.profit,
                'comment': p.comment
            })

    # Lấy danh sách lệnh Limit chờ khớp
    orders = mt5.orders_get()
    pending_orders = []
    if orders:
        for o in orders:
            o_type_str = "BUY LIMIT" if o.type == mt5.ORDER_TYPE_BUY_LIMIT else ("SELL LIMIT" if o.type == mt5.ORDER_TYPE_SELL_LIMIT else "PENDING")
            pending_orders.append({
                'ticket': o.ticket,
                'symbol': o.symbol,
                'type': o_type_str,
                'volume': o.volume_current,
                'price_open': o.price_open,
                'sl': o.sl,
                'tp': o.tp,
                'comment': o.comment
            })

    return {
        'login': acc.login,
        'server': acc.server,
        'balance': acc.balance,
        'equity': acc.equity,
        'margin': acc.margin,
        'margin_free': acc.margin_free,
        'margin_level': acc.margin_level,
        'leverage': acc.leverage,
        'currency': acc.currency,
        'total_floating_pnl': total_floating_pnl,
        'positions_count': len(open_positions),
        'positions': open_positions,
        'pending_count': len(pending_orders),
        'pending_orders': pending_orders
    }

def calculate_lot_size(asset, entry_price, sl_price, risk_percent=RISK_PERCENT):
    """
    Tính toán Volume (Lot) dựa trên % rủi ro của Vốn (Balance):
    Risk Amount = Balance * (risk_percent / 100)
    Lot = Risk Amount / (SL_Distance * Contract_Size)
    """
    if not ensure_mt5_connected():
        return 0.01

    acc = mt5.account_info()
    if not acc or acc.balance <= 0:
        return 0.01

    balance = acc.balance
    risk_usd = balance * (risk_percent / 100.0)
    if MAX_RISK_USD > 0:
        cap_mult = max(1.0, risk_percent / RISK_PERCENT) if RISK_PERCENT > 0 else 1.0
        risk_usd = min(risk_usd, MAX_RISK_USD * cap_mult)

    sl_distance = abs(entry_price - sl_price)
    if sl_distance <= 0:
        return 0.01

    mt5_sym = SYMBOL_MAP.get(asset.upper(), asset)
    s_info = mt5.symbol_info(mt5_sym)
    if not s_info:
        print(f"[MT5] Không tìm thấy thông tin symbol: {mt5_sym}")
        return 0.01

    contract_size = s_info.trade_contract_size # Vàng = 100, BTC = 1.0
    vol_min = s_info.volume_min
    vol_max = s_info.volume_max
    vol_step = s_info.volume_step

    raw_lot = risk_usd / (sl_distance * contract_size)
    
    # Làm tròn theo volume_step
    steps = round(raw_lot / vol_step)
    calculated_lot = steps * vol_step
    
    # Cắt gọn theo volume_step decimals
    step_dec = 0
    if '.' in str(vol_step):
        step_dec = len(str(vol_step).split('.')[1].rstrip('0'))
    calculated_lot = round(calculated_lot, step_dec)

    # Đảm bảo nằm trong giới hạn cho phép của sàn
    if calculated_lot < vol_min:
        calculated_lot = vol_min
    elif calculated_lot > vol_max:
        calculated_lot = vol_max

    print(f"[MT5 LOT CALC] Asset={asset} | Balance=${balance:,.2f} | Risk={risk_percent}% (${risk_usd:.2f}) | SL Dist={sl_distance:.2f} -> Lot={calculated_lot}")
    return calculated_lot

def send_mt5_order(asset, signal_type, entry_p, sl_p, tp_p, is_limit=False, comment="CoinRadar", risk_multiplier=1.0):
    """
    Gửi lệnh sang MT5 (Market Order hoặc Pending Limit Order).
    signal_type: 'BUY' / 'LONG' hoặc 'SELL' / 'SHORT'
    risk_multiplier: Hệ số nhân khối lượng động (0.5 khi thua 3 lệnh liên tiếp, 2.0 khi thắng 3 lệnh liên tiếp).
    """
    if not ENABLE_MT5_AUTOTRADE:
        print("[MT5] Chế độ AutoTrade đang TẮT. Bỏ qua đặt lệnh.")
        return None

    if not ensure_mt5_connected():
        return None

    mt5_sym = SYMBOL_MAP.get(asset.upper(), asset)
    if not mt5.symbol_select(mt5_sym, True):
        print(f"[MT5] Không thể chọn symbol: {mt5_sym}")
        return None

    s_info = mt5.symbol_info(mt5_sym)
    if not s_info:
        return None

    effective_risk = round(RISK_PERCENT * float(risk_multiplier), 4)
    lot = calculate_lot_size(asset, entry_p, sl_p, risk_percent=effective_risk)
    digits = s_info.digits
    
    is_buy = signal_type.upper() in ['BUY', 'LONG']
    
    tick = mt5.symbol_info_tick(mt5_sym)
    if not tick:
        print(f"[MT5] Không lấy được tick cho {mt5_sym}")
        return None

    request = {
        "action": mt5.TRADE_ACTION_PENDING if is_limit else mt5.TRADE_ACTION_DEAL,
        "symbol": mt5_sym,
        "volume": float(lot),
        "sl": round(float(sl_p), digits),
        "tp": round(float(tp_p), digits) if tp_p else 0.0,
        "deviation": 20,
        "magic": 998877,
        "comment": comment[:31],
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    if is_limit:
        request["price"] = round(float(entry_p), digits)
        request["type"] = mt5.ORDER_TYPE_BUY_LIMIT if is_buy else mt5.ORDER_TYPE_SELL_LIMIT
        # Pending orders in Exness usually accept RETURN or IOC
        request["type_filling"] = mt5.ORDER_FILLING_RETURN
    else:
        request["price"] = tick.ask if is_buy else tick.bid
        request["type"] = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL

    result = mt5.order_send(request)
    if result is None:
        err = mt5.last_error()
        print(f"[MT5] order_send trả về None, lỗi: {err}")
        return None

    if result.retcode != mt5.TRADE_RETCODE_DONE:
        print(f"[MT5] Đặt lệnh thất bại! Code={result.retcode}, Comment={result.comment}")
        return {
            'success': False,
            'retcode': result.retcode,
            'comment': result.comment,
            'order': result.order
        }

    print(f"[MT5] ĐẶT LỆNH THÀNH CÔNG! Ticket={result.order}, Volume={lot}, Price={result.price}")
    return {
        'success': True,
        'order': result.order,
        'volume': lot,
        'price': result.price,
        'symbol': mt5_sym
    }

def modify_mt5_sl(ticket, new_sl):
    """Dời SL cho lệnh (hoà vốn hoặc trailing lock)."""
    if not ensure_mt5_connected():
        return False

    positions = mt5.positions_get(ticket=ticket)
    if positions and len(positions) > 0:
        pos = positions[0]
        s_info = mt5.symbol_info(pos.symbol)
        digits = s_info.digits if s_info else 2
        target_sl = round(float(new_sl), digits)
        if round(float(pos.sl), digits) == target_sl:
            return True
        req = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol": pos.symbol,
            "sl": target_sl,
            "tp": pos.tp
        }
        res = mt5.order_send(req)
        if res and res.retcode == mt5.TRADE_RETCODE_DONE:
            print(f"[MT5] Dời SL thành công cho Ticket {ticket} về {new_sl}")
            return True
        else:
            print(f"[MT5] Lỗi dời SL ticket {ticket}: {res.comment if res else mt5.last_error()}")
            return False

    # Kiểm tra nếu là Pending order
    orders = mt5.orders_get(ticket=ticket)
    if orders and len(orders) > 0:
        ord_info = orders[0]
        s_info = mt5.symbol_info(ord_info.symbol)
        digits = s_info.digits if s_info else 2
        req = {
            "action": mt5.TRADE_ACTION_MODIFY,
            "order": ticket,
            "price": ord_info.price_open,
            "sl": round(float(new_sl), digits),
            "tp": ord_info.tp
        }
        res = mt5.order_send(req)
        if res and res.retcode == mt5.TRADE_RETCODE_DONE:
            return True
    return False

def close_partial_or_full(ticket, volume=None):
    """Đóng 1 phần (50% tại TP1) hoặc đóng toàn bộ lệnh."""
    if not ensure_mt5_connected():
        return False

    positions = mt5.positions_get(ticket=ticket)
    if not positions or len(positions) == 0:
        print(f"[MT5] Không tìm thấy vị thế mở ticket {ticket}")
        return False

    pos = positions[0]
    s_info = mt5.symbol_info(pos.symbol)
    digits = s_info.digits if s_info else 2
    vol_step = s_info.volume_step if s_info else 0.01

    close_vol = pos.volume if (volume is None or volume >= pos.volume) else volume
    # Làm tròn volume
    close_vol = round(round(close_vol / vol_step) * vol_step, 2)
    if close_vol <= 0:
        return False

    tick = mt5.symbol_info_tick(pos.symbol)
    if not tick:
        return False

    is_buy = (pos.type == mt5.POSITION_TYPE_BUY)
    price = tick.bid if is_buy else tick.ask
    order_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY

    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "position": ticket,
        "symbol": pos.symbol,
        "volume": float(close_vol),
        "type": order_type,
        "price": price,
        "deviation": 20,
        "magic": 998877,
        "comment": "CoinRadar Close",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }

    res = mt5.order_send(req)
    if res and res.retcode == mt5.TRADE_RETCODE_DONE:
        print(f"[MT5] Đóng lệnh thành công Ticket {ticket}, Vol={close_vol}, Giá={res.price}")
        return True
    else:
        print(f"[MT5] Đóng lệnh thất bại Ticket {ticket}: {res.comment if res else mt5.last_error()}")
        return False

def cancel_pending_order(ticket):
    """Huỷ lệnh Pending Limit khi trôi giá quá mốc TP1."""
    if not ensure_mt5_connected():
        return False
    req = {
        "action": mt5.TRADE_ACTION_REMOVE,
        "order": ticket
    }
    res = mt5.order_send(req)
    return res is not None and res.retcode == mt5.TRADE_RETCODE_DONE
