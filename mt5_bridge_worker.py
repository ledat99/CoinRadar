"""
EXNESS MT5 LOCAL BRIDGE WORKER
Chạy trên máy tính Windows (nơi cài MetaTrader 5).
Worker này liên tục:
1. Lắng nghe hàng đợi lệnh từ Cloud (Render Upstash Redis) để đặt lệnh thật lên Exness MT5.
2. Đồng bộ thông tin tài khoản MT5 (Balance, Equity, Positions) lên Cloud mỗi 3 giây.
3. Giám sát các lệnh đang chạy trên MT5:
   - Khi chạm TP1: Tự động chốt 50% khối lượng và dời SL về Hoà Vốn trên sàn MT5.
   - Khi chạm SL hoặc TP hoàn tất trên MT5: Lấy CHÍNH XÁC giá khớp thực tế (deal.price)
     và số tiền lãi/lỗ thực tế (deal.profit USD) từ Exness Deal History, ghi nhận lịch sử và báo về Telegram!
"""

import os
import time
import json
import datetime
import requests
import MetaTrader5 as mt5
import mt5_trade_manager as mgr
try:
    from trade_journal_excel import export_trade_journal_excel
except Exception:
    export_trade_journal_excel = None

UPSTASH_URL = os.environ.get('UPSTASH_REDIS_REST_URL', 'https://sure-fox-217928.upstash.io')
UPSTASH_TOKEN = os.environ.get('UPSTASH_REDIS_REST_TOKEN', 'gQAAAAAAA1NIAAIgcDE3MTFiMWZhNDBlNTM0NThjOTYwNTk0YzRmZmYzNjYyNA')

TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '9051874352:AAFrnfJ8Mm0QF4wBlz8V3vYjYiqz5_sIVF8')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '6022180065')
TZ_VN = datetime.timezone(datetime.timedelta(hours=7))

def redis_cmd(command_list):
    try:
        url = f"{UPSTASH_URL}/"
        headers = {"Authorization": f"Bearer {UPSTASH_TOKEN}"}
        resp = requests.post(url, headers=headers, json=command_list, timeout=5)
        if resp.status_code == 200:
            return resp.json().get('result')
    except Exception as e:
        print(f"[Bridge Redis Error]: {e}")
    return None

def redis_get_json(key, default=None):
    res = redis_cmd(["GET", key])
    if res is not None:
        try:
            return json.loads(res)
        except Exception:
            pass
    return default

def redis_set_json(key, data):
    return redis_cmd(["SET", key, json.dumps(data, ensure_ascii=False)])

def send_telegram(text):
    """Gửi thông báo Telegram cho Admin và danh sách người dùng được duyệt."""
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        users_raw = redis_get_json('coinradar:authorized_users', [6022180065])
        if isinstance(users_raw, dict):
            user_list = [int(k) for k in users_raw.keys() if str(k).isdigit()]
        elif isinstance(users_raw, list):
            user_list = [int(u) for u in users_raw if str(u).isdigit()]
        else:
            user_list = []
        target_ids = set(user_list + [int(TELEGRAM_CHAT_ID)])
        for uid in target_ids:
            try:
                payload = {"chat_id": uid, "text": text, "parse_mode": "HTML"}
                requests.post(url, json=payload, timeout=5)
            except Exception:
                pass
    except Exception as e:
        print(f"[Telegram Send Error]: {e}")

def get_exness_dynamic_risk_multiplier(history):
    """
    Quản lý vốn động theo chuỗi thắng/thua trên Exness MT5:
    - Thắng >= 3 kèo Exness liên tiếp -> Nhân đôi Volume (2.0x = 2.0% Risk).
    - Thua >= 3 kèo Exness liên tiếp -> Giảm một nửa Volume (0.5x = 0.5% Risk).
    - Bình thường -> 1.0x (1.0% Risk).
    """
    exness_closed = [
        t for t in (history or [])
        if t.get('mt5_ticket') and t.get('status') not in ['CANCELLED_MISSED', 'CANCELLED_INVALID']
    ]
    if not exness_closed:
        return 1.0, 0, 0

    win_streak = 0
    loss_streak = 0
    for t in reversed(exness_closed):
        usd = t.get('profit_usd')
        pts = t.get('profit', 0)
        val = usd if usd is not None else pts
        status = t.get('status', '')

        is_win = (val > 0.5) or (status in ['CLOSED_TP2', 'CLOSED_RUNNER', 'CLOSED_CISD_EARLY', 'CLOSED_LOCK_PROFIT'] and val >= 0)
        is_loss = (val < -0.5) or (status == 'CLOSED_SL' and val < 0)

        if is_win:
            if loss_streak > 0:
                break
            win_streak += 1
        elif is_loss:
            if win_streak > 0:
                break
            loss_streak += 1
        else:
            # Hoà vốn thực sự (~0 USD) -> không tính vào chuỗi thua nhưng dừng đếm chuỗi
            break

    if win_streak >= 3:
        return 2.0, win_streak, 0
    if loss_streak >= 3:
        return 0.5, 0, loss_streak
    return 1.0, win_streak, loss_streak

def sync_closed_mt5_trades():
    """
    Giám sát các lệnh đang chạy có mt5_ticket.
    Nếu lệnh đã đóng trên MT5 (chạm SL hoặc TP), lấy CHÍNH XÁC giá khớp thực tế (deal.price)
    và số tiền lãi/lỗ (deal.profit USD) từ Exness Deal History để báo cáo và lưu lịch sử.
    """
    active_trades = redis_get_json('coinradar:vip_active_trades', []) or []
    if not active_trades:
        return

    still_active = []
    closed_any = False
    updated_active = False
    history = redis_get_json('coinradar:vip_trade_history', []) or []

    for t in active_trades:
        ticket = t.get('mt5_ticket')
        if not ticket:
            still_active.append(t)
            continue

        # Kiểm tra xem position còn mở trên MT5 không
        pos = mt5.positions_get(ticket=ticket)
        if pos and len(pos) > 0:
            # Lệnh vẫn đang mở -> Kiểm tra dời SL và chốt 50% khi chạm TP1
            p = pos[0]
            entry_p = t.get('entry_price', p.price_open)
            tp1 = t.get('tp1', 0.0)
            tp2 = t.get('tp2', 0.0)
            signal = t.get('signal', 'LONG')
            curr_price = p.price_current
            sym_name = "Vàng (XAUUSDm)" if "XAU" in str(t.get('symbol', '')) else ("Ethereum (ETHUSDm)" if "ETH" in str(t.get('symbol', '')) else "Bitcoin (BTCUSDm)")
            sys_name = t.get('system', '')
            is_madrid = sys_name in ['MADRID_H4', 'MADRID_D1', 'MADRID_SWING']

            # Với Madrid Swing: Không chốt 50%, giữ nguyên 100% gồng dài; chỉ dời SL Entry ở +1.5R (GOLD) hoặc +2.5R (BTC/ETH)
            if is_madrid:
                if not t.get('tp1_hit'):
                    is_gold = "XAU" in str(t.get('symbol', ''))
                    is_eth = "ETH" in str(t.get('symbol', ''))
                    risk_pts = t.get('sl_dist') or abs(entry_p - t.get('orig_sl', entry_p)) or 1.0
                    cur_r = ((curr_price - entry_p) / risk_pts) if signal == 'LONG' else ((entry_p - curr_price) / risk_pts)
                    be_req = 1.5 if is_gold else 2.5
                    if cur_r >= be_req:
                        t['tp1_hit'] = True
                        updated_active = True
                        cushion = 0.3 if is_gold else (0.5 if is_eth else 10.0)
                        be_sl = round(entry_p + cushion, 2) if signal == 'LONG' else round(entry_p - cushion, 2)
                        print(f"🛡️ [Madrid Swing BE +{be_req}R] Ticket {ticket} -> Dời SL Entry: {be_sl}")
                        mgr.modify_mt5_sl(ticket, new_sl=be_sl)
                        t['sl'] = be_sl
                        send_telegram(f"🛡️ <b>[MADRID SWING MT5: ĐẠT +{be_req}R - DỜI SL VỀ ENTRY]</b>\n• Tài sản: <b>{sym_name}</b>\n• Entry: <code>${entry_p:,.2f}</code> | SL mới: <code>${be_sl:,.2f}</code>\n• Giữ nguyên 100% vị thế gồng tới khi MMA15 cắt ngược MMA90!")
                still_active.append(t)
                continue

            # Kiểm tra TP1 (cho M5 Scalp / Momentum)
            if not t.get('tp1_hit') and tp1 > 0:
                is_tp1_hit = (curr_price >= tp1) if signal == 'LONG' else (curr_price <= tp1)
                if is_tp1_hit:
                    t['tp1_hit'] = True
                    updated_active = True
                    # 1. Chốt 50% khối lượng nếu volume > 0.01 Lot
                    half_vol = round(p.volume / 2.0, 2)
                    if half_vol >= 0.01 and p.volume > 0.01:
                        print(f"🎯 [TP1 Hit] Ticket {ticket}: Chốt 50% ({half_vol} Lot)")
                        mgr.close_partial_or_full(ticket, volume=half_vol)

                    # 2. Dời SL về Hoà Vốn (có đệm Spread +0.3 giá cho BUY, -0.3 giá cho SELL để không bao giờ bị âm phí)
                    is_gold = "XAU" in str(t.get('symbol', ''))
                    spread_cushion = 0.3 if is_gold else 10.0
                    be_sl = round(entry_p + spread_cushion, 2) if signal == 'LONG' else round(entry_p - spread_cushion, 2)
                    print(f"🛡️ [Dời SL Hoà Vốn MT5] Ticket {ticket} -> SL mới: {be_sl}")
                    mgr.modify_mt5_sl(ticket, new_sl=be_sl)
                    t['sl'] = be_sl

                    msg_tp1 = f"""🎯 <b>[VIP CHẠM TP1 TRÊN EXNESS MT5 - ĐÃ BẢO TOÀN LÃI]</b> 🎯
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b>
🎯 Phương pháp: <b>{sys_name}</b>
📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | 🎯 <b>TP1:</b> <code>${tp1:,.2f}</code>
💵 <b>Giá Hiện Tại:</b> <b>${curr_price:,.2f}</b>
━━━━━━━━━━━━━━━━━━
✅ <b>ĐÃ THỰC HIỆN TRÊN EXNESS MT5:</b>
1. Đã bảo toàn lợi nhuận TP1!
2. Đã dời SL về Hoà Vốn Dương (<code>${be_sl:,.2f}</code>) - RỦI RO = 0!
🚀 Tiếp tục gồng phần còn lại về TP2: <code>${tp2:,.2f}</code>!"""
                    send_telegram(msg_tp1)

            # Kiểm tra TP2: Dời SL lên TP1 để giữ chặt lãi và gồng dài
            if t.get('tp1_hit') and not t.get('tp2_hit') and tp2 > 0 and tp1 > 0:
                is_tp2_hit = (curr_price >= tp2) if signal == 'LONG' else (curr_price <= tp2)
                if is_tp2_hit:
                    t['tp2_hit'] = True
                    updated_active = True
                    t['runner_active'] = True
                    t['sl'] = tp1
                    print(f"🚀 [TP2 Hit] Ticket {ticket}: Dời SL lên TP1 ({tp1}) để khóa lãi và gồng dài!")
                    mgr.modify_mt5_sl(ticket, new_sl=tp1)

                    msg_tp2 = f"""🚀 <b>[VIP ĐÃ ĐẠT TP2 TRÊN EXNESS MT5 - DỜI SL LÊN TP1]</b> 🚀
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b>
🎯 Phương pháp: <b>{sys_name}</b>
📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | 🎯 <b>TP2:</b> <code>${tp2:,.2f}</code> (✅ Đã Chạm)
🛡️ <b>SL Mới (Khóa Lãi):</b> <code>${tp1:,.2f}</code> (Đã dời lên mốc TP1!)
💵 <b>Giá Hiện Tại:</b> <b>${curr_price:,.2f}</b>
━━━━━━━━━━━━━━━━━━
✅ Đã dời SL lên đúng mốc <b>TP1 (${tp1:,.2f})</b> trên sàn Exness MT5 để khóa chặt lợi nhuận và tiếp tục gồng dài!"""
                    send_telegram(msg_tp2)

            # Kiểm tra TP3 (+3.0R): Dời SL lên TP2 để khóa chặt lãi và gồng dài tới khi có CISD
            if t.get('tp2_hit') and not t.get('tp3_hit') and tp2 > 0:
                orig_sl = t.get('orig_sl', t.get('sl', 0.0))
                tp3_risk = abs(entry_p - orig_sl) if abs(entry_p - orig_sl) > 0 else abs(tp1 - entry_p) / 1.2
                tp3 = round(entry_p + (tp3_risk * 3.0), 2) if signal == 'LONG' else round(entry_p - (tp3_risk * 3.0), 2)
                is_tp3_hit = (curr_price >= tp3) if signal == 'LONG' else (curr_price <= tp3)
                if is_tp3_hit:
                    t['tp3_hit'] = True
                    updated_active = True
                    t['sl'] = tp2
                    print(f"🔥 [TP3 Hit] Ticket {ticket}: Dời SL lên TP2 ({tp2}) để khóa lãi!")
                    mgr.modify_mt5_sl(ticket, new_sl=tp2)

                    msg_tp3 = f"""🔥 <b>[VIP ĐẠT TP3 (+3.0R) TRÊN EXNESS MT5 - DỜI SL LÊN TP2]</b> 🔥
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b> | 📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | 🎯 <b>TP3:</b> <code>${tp3:,.2f}</code> (✅ Đã Chạm)
🛡️ <b>SL Mới (Khóa Lãi):</b> <code>${tp2:,.2f}</code> (Đã dời lên mốc TP2!)
🚀 Tiếp tục gồng Runner tới khi có tín hiệu đảo chiều <b>CISD M15</b>!"""
                    send_telegram(msg_tp3)

            still_active.append(t)
            continue

        # Position đã đóng trên MT5!
        deals = mt5.history_deals_get(position=ticket)
        if not deals:
            # Có thể lệnh limit bị hủy hoặc chưa có deal
            still_active.append(t)
            continue

        exit_deals = [d for d in deals if d.entry == mt5.DEAL_ENTRY_OUT or d.entry == 1]
        if not exit_deals:
            still_active.append(t)
            continue

        exit_deal = exit_deals[-1]
        actual_close_p = exit_deal.price
        actual_profit_usd = exit_deal.profit
        deal_comment = exit_deal.comment or ""
        close_time_str = datetime.datetime.fromtimestamp(exit_deal.time, TZ_VN).strftime('%H:%M %d/%m')

        entry_p = t.get('entry_price', 0.0)
        orig_sl = t.get('orig_sl', t.get('sl', 0.0))
        tp1 = t.get('tp1', 0.0)
        tp2 = t.get('tp2', 0.0)
        vol = t.get('mt5_volume', exit_deal.volume)
        signal = t.get('signal', 'LONG')
        sym_name = "Vàng (XAUUSDm)" if "XAU" in str(t.get('symbol', '')) else "Bitcoin (BTCUSDm)"
        sys_name = t.get('system', '')

        # Tính tổng lợi nhuận của toàn bộ vị thế (bao gồm cả các deal chốt 50% TP1 trước đó)
        total_pos_profit = round(sum(d.profit for d in deals), 2)
        had_tp1 = t.get('tp1_hit', False) or any(d.entry == mt5.DEAL_ENTRY_OUT and d.profit > 0 for d in deals[:-1])

        # Xác định trạng thái đóng lệnh
        if had_tp1:
            status = 'CLOSED_BREAKEVEN'
            t['status'] = status
            t['close_price'] = actual_close_p
            t['profit_usd'] = total_pos_profit
            t['close_time'] = close_time_str
            t['profit'] = round(abs(actual_close_p - entry_p), 2)
            t['close_comment'] = deal_comment

            msg = f"""🛡️ <b>[VIP ĐÓNG LỆNH HOÀ VỐN - BẢO TOÀN LÃI TP1 TRÊN MT5]</b> 🛡️
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b>
🎯 Phương pháp: <b>{sys_name}</b>
📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | <b>Vol Ban Đầu:</b> <code>{vol} Lot</code>
🛡️ <b>SL Gốc:</b> <code>${orig_sl:,.2f}</code> (Đã dời về Hoà Vốn: <code>${t.get('sl', entry_p):,.2f}</code>)
🛑 <b>Giá Khớp Hoà Vốn (MT5):</b> <b>${actual_close_p:,.2f}</b>
━━━━━━━━━━━━━━━━━━
🎉 <b>KẾT QUẢ KÈO NÀY: VẪN CÓ LÃI DƯƠNG!</b>
• Khối lượng đầu đã chốt lời đút túi tại TP1.
• Khối lượng còn lại chạm mốc Hoà Vốn thoát an toàn (đã tính chênh lệch spread sàn: {actual_profit_usd:+,.2f} USD).
🔥 <b>TỔNG LỢI NHUẬN THỰC TẾ (EXNESS): {total_pos_profit:+,.2f} USD</b>!
📝 <i>Ticket MT5: #{ticket} | Khớp deal: {deal_comment}</i>
━━━━━━━━━━━━━━━━━━
🛡️ Kỷ luật tuyệt đối: Không để một lệnh đã chạm TP1 bị biến thành lệnh lỗ!"""
        elif '[sl' in deal_comment.lower() or actual_profit_usd < 0:
            status = 'CLOSED_SL'
            t['status'] = status
            t['close_price'] = actual_close_p
            t['profit_usd'] = round(actual_profit_usd, 2)
            t['close_time'] = close_time_str
            t['profit'] = -round(abs(actual_close_p - entry_p), 2)
            t['close_comment'] = deal_comment

            msg = f"""⚠️ <b>[VIP CHẠM CẮT LỖ (SL) - KHỚP TRÊN SÀN EXNESS MT5]</b> ⚠️
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b>
🎯 Phương pháp: <b>{sys_name}</b>
📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | <b>Vol:</b> <code>{vol} Lot</code>
🛡️ <b>Cắt Lỗ (SL Đặt):</b> <code>${orig_sl:,.2f}</code>
🎯 <b>TP Dự Kiến:</b> <code>${tp2:,.2f}</code>
🛑 <b>Giá Khớp SL Thực Tế MT5:</b> <b>${actual_close_p:,.2f}</b>
🔥 <b>Lợi Nhuận Thực Tế (Exness): {actual_profit_usd:+,.2f} USD ({t['profit']:+,.2f} giá)</b>
📝 <i>Ticket MT5: #{ticket} | Khớp lệnh: {deal_comment}</i>
━━━━━━━━━━━━━━━━━━
🛡️ Sàn Exness đã kích hoạt cắt lỗ bảo vệ tài khoản chuẩn xác 100%!"""
        elif '[tp' in deal_comment.lower() or actual_profit_usd > 0:
            status = 'CLOSED_TP2'
            t['status'] = status
            t['close_price'] = actual_close_p
            t['profit_usd'] = round(actual_profit_usd, 2)
            t['close_time'] = close_time_str
            t['profit'] = round(abs(actual_close_p - entry_p), 2)
            t['close_comment'] = deal_comment

            msg = f"""🎯 <b>[VIP CHỐT LỜI (TP) - KHỚP TRÊN SÀN EXNESS MT5]</b> 🎯
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b>
🎯 Phương pháp: <b>{sys_name}</b>
📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | <b>Vol:</b> <code>{vol} Lot</code>
🛡️ <b>SL Gốc:</b> <code>${orig_sl:,.2f}</code>
🎯 <b>Giá Khớp TP Thực Tế MT5:</b> <b>${actual_close_p:,.2f}</b>
🎉 <b>LỢI NHUẬN THỰC TẾ (EXNESS): {actual_profit_usd:+,.2f} USD (+{abs(t['profit']):,.2f} giá)!</b>
📝 <i>Ticket MT5: #{ticket} | Khớp lệnh: {deal_comment}</i>
━━━━━━━━━━━━━━━━━━
🚀 Xin chúc mừng! Kèo đã hoàn tất mục tiêu chốt lời trên sàn Exness!"""
        else:
            status = 'CLOSED_MANUAL'
            t['status'] = status
            t['close_price'] = actual_close_p
            t['profit_usd'] = round(actual_profit_usd, 2)
            t['close_time'] = close_time_str
            t['profit'] = round(actual_close_p - entry_p if signal == 'LONG' else entry_p - actual_close_p, 2)
            t['close_comment'] = deal_comment

            msg = f"""ℹ️ <b>[VIP ĐÃ ĐÓNG VỊ THẾ TRÊN EXNESS MT5]</b> ℹ️
━━━━━━━━━━━━━━━━━━
💰 Tài sản: <b>{sym_name}</b>
📈 Lệnh: <b>{'🟢 LONG' if signal == 'LONG' else '🔴 SHORT'}</b>
👉 <b>Entry:</b> <code>${entry_p:,.2f}</code> | <b>Vol:</b> <code>{vol} Lot</code>
🛑 <b>Giá Đóng Lệnh MT5:</b> <b>${actual_close_p:,.2f}</b>
💵 <b>Lợi Nhuận: {actual_profit_usd:+,.2f} USD ({t['profit']:+,.2f} giá)</b>
━━━━━━━━━━━━━━━━━━"""

        acc_after = mgr.get_account_summary()
        bal_val = float(acc_after.get('balance', 0.0)) if acc_after else None
        eq_val = float(acc_after.get('equity', 0.0)) if acc_after else None
        curr_lbl = acc_after.get('currency', 'USD') if acc_after else 'USD'
        if bal_val is not None:
            t['balance_after'] = round(bal_val, 2)
            msg += f"\n💼 <b>Vốn hiện tại:</b> <code>${bal_val:,.2f} {curr_lbl}</code> (Equity: <code>${eq_val:,.2f} {curr_lbl}</code>)"

        history.append(t)
        closed_any = True
        print(f"📊 [MT5 Closed Deal] Ticket {ticket}: Price={actual_close_p}, Profit=${actual_profit_usd}, Comment={deal_comment}")
        send_telegram(msg)

    if closed_any or updated_active:
        redis_set_json('coinradar:vip_active_trades', still_active)
    if closed_any:
        redis_set_json('coinradar:vip_trade_history', history)
        if export_trade_journal_excel:
            try:
                acc_now = mgr.get_account_summary()
                export_trade_journal_excel(still_active, history, current_balance=(acc_now.get('balance') if acc_now else None))
            except Exception as ex_xls:
                print(f"Lỗi xuất Excel: {ex_xls}")

def run_bridge():
    print("=" * 55)
    print("🚀 EXNESS MT5 LOCAL BRIDGE ĐANG KHỞI ĐỘNG...")
    print("=" * 55)

    if not mgr.ensure_mt5_connected():
        print("❌ Không thể kết nối MT5! Vui lòng bật terminal MT5.")
        return

    acc = mgr.get_account_summary()
    print(f"✅ ĐÃ KẾT NỐI EXNESS MT5: {acc['login']}@{acc['server']}")
    print(f"💰 Balance: ${acc['balance']:,.2f} | Equity: ${acc['equity']:,.2f}")
    print("📡 Đang lắng nghe tín hiệu vào lệnh & giám sát khớp lệnh sàn...")
    print("=" * 55)

    last_sync_time = 0
    executed_order_ids = set()

    while True:
        try:
            now = time.time()

            # 1. Đồng bộ thông tin tài khoản MT5 lên Cloud mỗi 3 giây
            if now - last_sync_time >= 3:
                acc_summary = mgr.get_account_summary()
                if acc_summary:
                    redis_set_json('coinradar:mt5_live_account_summary', acc_summary)
                last_sync_time = now

            # 2. Giám sát các vị thế MT5 đã đóng (SL/TP) để đồng bộ giá và tiền USD chuẩn xác
            sync_closed_mt5_trades()

            # 3. Kiểm tra hàng đợi lệnh từ Cloud
            queue = redis_get_json('coinradar:mt5_order_queue', []) or []
            if queue and len(queue) > 0:
                print(f"🔔 Phát hiện {len(queue)} lệnh trong hàng đợi Cloud!")
                remaining_queue = []
                for item in queue:
                    item_id = item.get('id')
                    action = item.get('action')

                    if item_id in executed_order_ids:
                        continue

                    # Bỏ qua lệnh quá cũ (> 15 phút) để tránh vào lại giá lỗi thời
                    if item.get('timestamp') and (now - float(item.get('timestamp')) > 900):
                        print(f"⏭️ [Bridge] Bỏ qua lệnh quá hạn (>15p): {item_id}")
                        executed_order_ids.add(item_id)
                        continue

                    if action == 'OPEN_ORDER':
                        bot_state = redis_get_json('coinradar:bot_active_status', {'active': True})
                        if isinstance(bot_state, dict) and not bot_state.get('active', True):
                            print(f"⏸️ [Bridge] Bot đang TẮT trên Telegram -> bỏ qua {item_id}")
                            executed_order_ids.add(item_id)
                            continue
                        asset = item.get('asset')
                        signal = item.get('signal')
                        entry_p = item.get('entry_p')
                        sl_p = item.get('sl_p')
                        tp_p = item.get('tp_p')
                        is_limit = item.get('is_limit', False)
                        comment = item.get('comment', 'CoinRadar')
                        sys_name_q = item.get('system', '')

                        # Cho phép hệ thống M5, Wyckoff M15, Breakout-Retest M15, Order Flow BTC và Madrid Ribbon Swing tự động vào MT5
                        allowed_sys = {'M5_SCALP', 'MOMENTUM_M5', 'WYCKOFF_M15', 'BREAKOUT_RETEST_M15', 'ORDER_FLOW_BTC', 'MADRID_H4', 'MADRID_D1'}
                        is_legacy_comment = any(tag in str(comment).upper() for tag in ['H1_MANU', 'FIBO', 'THUAN_TRAN'])
                        if (sys_name_q and sys_name_q not in allowed_sys) or is_legacy_comment:
                            print(f"ℹ️ [Bridge] Bỏ qua {item_id} ({sys_name_q or comment}) vì không nằm trong danh sách tự trade MT5!")
                            executed_order_ids.add(item_id)
                            continue

                        # Chặn vào lệnh Vàng khi thị trường đóng cửa hoặc sắp đóng cửa (giờ VN)
                        if asset == 'GOLD':
                            now_vn = datetime.datetime.now(TZ_VN)
                            wd = now_vn.weekday()
                            hm = now_vn.hour * 60 + now_vn.minute
                            if (wd == 5 and hm >= 180) or wd == 6 or (wd == 0 and hm < 315) or (180 <= hm < 315):
                                print(f"⛔ [Bridge] Bỏ qua lệnh {asset} {signal} vì thị trường Vàng đang đóng cửa / sắp đóng cửa!")
                                executed_order_ids.add(item_id)
                                continue

                        # Kiểm tra chống "Long đỉnh Short đáy" (Chỉ cho Hedge ngắn khi lệnh chính ĐÃ CÓ LÃI và ĐÃ FREE-RISK)
                        live_pos = mt5.positions_get()
                        has_unsafe_opposite = False
                        if live_pos:
                            for lp in live_pos:
                                is_same = ("XAU" in lp.symbol and asset == 'GOLD') or ("BTC" in lp.symbol and asset == 'BTC') or ("ETH" in lp.symbol and asset == 'ETH')
                                if is_same:
                                    lp_dir = 'LONG' if lp.type == mt5.POSITION_TYPE_BUY else 'SHORT'
                                    # Nếu đang có lệnh cùng hệ thống & cùng tài sản -> không vào trùng
                                    if comment and lp.comment and comment[:8] in lp.comment:
                                        print(f"⛔ [Bridge Chống Trùng Lệnh]: Đã có vị thế {lp.comment} (#{lp.ticket}) đang chạy trên MT5!")
                                        has_unsafe_opposite = True
                                        executed_order_ids.add(item_id)
                                        break
                                    if lp_dir != signal:
                                        # Kiểm tra xem vị thế ngược chiều đã có lãi & Free-risk chưa
                                        is_safe = False
                                        if lp_dir == 'LONG' and lp.sl >= lp.price_open and lp.profit > 0:
                                            is_safe = True
                                        elif lp_dir == 'SHORT' and lp.sl <= lp.price_open and lp.sl > 0 and lp.profit > 0:
                                            is_safe = True

                                        if not is_safe:
                                            print(f"⛔ [Bridge Chống Long Đỉnh Short Đáy]: Bỏ qua {signal} {asset} vì vị thế {lp_dir} (#{lp.ticket}) đang ÂM (${lp.profit:.2f}) hoặc chưa Free-Risk!")
                                            has_unsafe_opposite = True
                                            executed_order_ids.add(item_id)
                                            break
                        if has_unsafe_opposite:
                            continue

                        history_now = redis_get_json('coinradar:vip_trade_history', []) or []
                        risk_mult, w_strk, l_strk = get_exness_dynamic_risk_multiplier(history_now)
                        print(f"⚡ ĐANG ĐẶT LỆNH THẬT LÊN EXNESS: {asset} {signal} @ {entry_p} | SL: {sl_p} | TP: {tp_p} | RiskMult: {risk_mult}x (WinStreak={w_strk}, LossStreak={l_strk})")
                        res = mgr.send_mt5_order(
                            asset=asset,
                            signal_type=signal,
                            entry_p=entry_p,
                            sl_p=sl_p,
                            tp_p=tp_p,
                            is_limit=is_limit,
                            comment=comment,
                            risk_multiplier=risk_mult
                        )

                        if res and res.get('success'):
                            executed_order_ids.add(item_id)
                            ticket = res.get('order')
                            vol = res.get('volume')
                            print(f"🎉 KHỚP LỆNH THÀNH CÔNG! Ticket: {ticket} | Vol: {vol}")

                            # Cập nhật ticket vào danh sách active trades trên Redis
                            active_trades = redis_get_json('coinradar:vip_active_trades', []) or []
                            for t in active_trades:
                                if t.get('id') == item_id:
                                    t['mt5_ticket'] = ticket
                                    t['mt5_volume'] = vol
                                    break
                            redis_set_json('coinradar:vip_active_trades', active_trades)
                        else:
                            print(f"❌ Đặt lệnh thất bại (bỏ qua, không thử lại): {res}")
                            executed_order_ids.add(item_id)

                    elif action == 'MODIFY_SL':
                        ticket = item.get('ticket')
                        new_sl = item.get('new_sl')
                        print(f"🔄 ĐANG DỜI SL TRÊN MT5: Ticket #{ticket} -> {new_sl}")
                        res = mgr.modify_mt5_sl(ticket, new_sl)
                        executed_order_ids.add(item_id)

                    elif action == 'CLOSE_PARTIAL':
                        ticket = item.get('ticket')
                        vol = item.get('volume')
                        print(f"✂️ ĐANG CHỐT BỚT {vol} Lot TRÊN MT5: Ticket #{ticket}")
                        res = mgr.close_partial_or_full(ticket, volume=vol)
                        executed_order_ids.add(item_id)

                    elif action == 'CLOSE_FULL':
                        ticket = item.get('ticket')
                        print(f"🚪 ĐANG ĐÓNG VỊ THẾ TRÊN MT5: Ticket #{ticket}")
                        res = mgr.close_partial_or_full(ticket)
                        executed_order_ids.add(item_id)

                    elif action == 'CLOSE_ALL':
                        print("🚨 [Bridge] NHẬN LỆNH KHẨN CẤP: ĐÓNG TOÀN BỘ VỊ THẾ TRÊN EXNESS MT5!")
                        live_pos = mt5.positions_get()
                        if live_pos:
                            for lp in live_pos:
                                mgr.close_partial_or_full(lp.ticket)
                                print(f"   • Đã đóng Ticket #{lp.ticket} ({lp.symbol} {lp.volume} Lot)")
                        live_ord = mt5.orders_get()
                        if live_ord:
                            for lo in live_ord:
                                mgr.cancel_pending_order(lo.ticket)
                                print(f"   • Đã hủy lệnh chờ Ticket #{lo.ticket}")
                        executed_order_ids.add(item_id)

                    elif action == 'CANCEL_ORDER':
                        ticket = item.get('ticket')
                        print(f"❌ ĐANG HỦY LỆNH TRÊN MT5: Ticket #{ticket}")
                        res = mgr.cancel_pending_order(ticket)
                        executed_order_ids.add(item_id)

                    else:
                        remaining_queue.append(item)

                redis_set_json('coinradar:mt5_order_queue', remaining_queue)

            time.sleep(1)

        except KeyboardInterrupt:
            print("\n🛑 Dừng Bridge.")
            break
        except Exception as e:
            print(f"[Bridge Loop Error]: {e}")
            time.sleep(2)

    mt5.shutdown()

if __name__ == '__main__':
    run_bridge()
