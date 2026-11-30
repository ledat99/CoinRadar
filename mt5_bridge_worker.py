"""
EXNESS MT5 LOCAL BRIDGE WORKER
Chạy trên máy tính Windows (nơi cài MetaTrader 5).
Worker này liên tục lắng nghe hàng đợi lệnh từ Cloud (Render Upstash Redis),
khi có tín hiệu mới sẽ ngay lập tức gửi lệnh thật lên sàn Exness MT5!
Đồng thời đồng bộ trạng thái tài khoản (Balance, Equity, Positions) lên Cloud.
"""

import os
import time
import json
import requests
import MetaTrader5 as mt5
import mt5_trade_manager as mgr

UPSTASH_URL = os.environ.get('UPSTASH_REDIS_REST_URL', 'https://sure-fox-217928.upstash.io')
UPSTASH_TOKEN = os.environ.get('UPSTASH_REDIS_REST_TOKEN', 'gQAAAAAAA1NIAAIgcDE3MTFiMWZhNDBlNTM0NThjOTYwNTk0YzRmZmYzNjYyNA')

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
    print("📡 Đang lắng nghe tín hiệu vào lệnh từ Cloud...")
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

            # 2. Kiểm tra hàng đợi lệnh từ Cloud
            queue = redis_get_json('coinradar:mt5_order_queue', []) or []
            if queue and len(queue) > 0:
                print(f"🔔 Phát hiện {len(queue)} lệnh trong hàng đợi Cloud!")
                remaining_queue = []
                for item in queue:
                    item_id = item.get('id')
                    action = item.get('action')

                    if item_id in executed_order_ids:
                        continue

                    if action == 'OPEN_ORDER':
                        asset = item.get('asset')
                        signal = item.get('signal')
                        entry_p = item.get('entry_p')
                        sl_p = item.get('sl_p')
                        tp_p = item.get('tp_p')
                        is_limit = item.get('is_limit', False)
                        comment = item.get('comment', 'CoinRadar')

                        print(f"⚡ ĐANG ĐẶT LỆNH THẬT LÊN EXNESS: {asset} {signal} @ {entry_p} | SL: {sl_p} | TP: {tp_p}")
                        res = mgr.send_mt5_order(
                            asset=asset,
                            signal_type=signal,
                            entry_p=entry_p,
                            sl_p=sl_p,
                            tp_p=tp_p,
                            is_limit=is_limit,
                            comment=comment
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
                            print(f"❌ Đặt lệnh thất bại: {res}")
                            remaining_queue.append(item)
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
