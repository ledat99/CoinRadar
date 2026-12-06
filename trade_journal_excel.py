import os
import datetime
from collections import defaultdict

try:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False

DEFAULT_EXCEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nhat_ky_giao_dich.xlsx")

STATUS_VI = {
    'RUNNING': 'ĐANG CHẠY',
    'PENDING_LIMIT': 'CHỜ KHỚP LIMIT',
    'TP1_HIT_RISK_FREE': 'ĐÃ CHẠM TP1 (BE)',
    'CLOSED_TP2': 'THẮNG (TP)',
    'CLOSED_RUNNER': 'THẮNG (RUNNER/CROSS)',
    'CLOSED_CISD_EARLY': 'THẮNG (ĐÓNG SỚM)',
    'CLOSED_LOCK_PROFIT': 'THẮNG (KHÓA LÃI)',
    'CLOSED_BREAKEVEN': 'HÒA VỐN (BE)',
    'CLOSED_SL': 'CẮT LỖ (SL)',
    'CLOSED_MANUAL': 'ĐÓNG TAY',
    'CANCELLED_MISSED': 'HỦY (LỠ ENTRY)',
    'CANCELLED_INVALID': 'HỦY (HẾT HẠN)',
}


def _parse_date_key(t):
    ts = t.get('close_timestamp') or t.get('entry_timestamp')
    if ts:
        try:
            dt = datetime.datetime.fromtimestamp(float(ts))
            return dt.strftime('%Y-%m-%d')
        except Exception:
            pass
    raw = str(t.get('close_time') or t.get('entry_time') or '')
    # format thường gặp: "10:30 06/12" hoặc "2026-12-06 ..."
    for part in raw.split():
        if '/' in part:
            segs = part.split('/')
            if len(segs) >= 2:
                year = segs[2] if len(segs) == 3 else str(datetime.datetime.now().year)
                return f"{year}-{segs[1].zfill(2)}-{segs[0].zfill(2)}"
        if '-' in part and len(part) >= 10:
            return part[:10]
    return datetime.datetime.now().strftime('%Y-%m-%d')


def _compute_r_and_rr(t):
    sys_name = str(t.get('system', 'M5_SCALP'))
    entry = float(t.get('entry_price') or 0.0)
    orig_sl = float(t.get('orig_sl') or t.get('sl') or 0.0)
    tp2 = float(t.get('tp2') or t.get('tp1') or 0.0)
    sl_dist = float(t.get('sl_dist') or abs(entry - orig_sl) or 0.0)

    if sys_name in ['MADRID_H4', 'MADRID_D1', 'MADRID_SWING']:
        rr_plan = "Cross MMA15/90"
    elif sl_dist > 0 and tp2 > 0 and entry > 0:
        rr_plan = f"1:{abs(tp2 - entry) / sl_dist:.2f}"
    else:
        rr_plan = "-"

    status = str(t.get('status', ''))
    if status in ['RUNNING', 'PENDING_LIMIT', 'TP1_HIT_RISK_FREE', 'CANCELLED_MISSED', 'CANCELLED_INVALID']:
        return rr_plan, None

    profit = float(t.get('profit') or 0.0)
    if sl_dist > 0:
        r_val = profit / sl_dist
        if status == 'CLOSED_SL' and r_val > 0:
            r_val = -abs(r_val)
        return rr_plan, round(r_val, 2)
    return rr_plan, None


def _auto_fit_columns(ws):
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val = str(cell.value or '')
            if len(val) > max_len:
                max_len = len(val)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 34)


def export_trade_journal_excel(active_trades, history, current_balance=None, out_path=None):
    """
    Xuất và tự động cập nhật file Excel theo dõi lệnh theo ngày, theo phương pháp,
    R:R, Entry/SL/TP và trạng thái vốn hiện tại sau mỗi lệnh.
    """
    if not HAS_OPENPYXL:
        return None

    target_path = out_path or DEFAULT_EXCEL_PATH
    wb = openpyxl.Workbook()

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    win_fill = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
    loss_fill = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
    be_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
    run_fill = PatternFill(start_color="DDEBF7", end_color="DDEBF7", fill_type="solid")
    thin_border = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    # ===== SHEET 1: NHẬT KÝ LỆNH =====
    ws1 = wb.active
    ws1.title = "Nhat_Ky_Lenh"
    headers1 = [
        "STT", "Ngày giờ mở", "Ngày giờ đóng", "Phương pháp", "Tài sản", "Chiều",
        "Entry ($)", "SL Gốc ($)", "TP1 ($)", "TP2 / Mục tiêu", "Giá đóng ($)",
        "Trạng thái", "R:R Kế Hoạch", "Kết quả (R)", "Lãi/Lỗ (USD)", "Vốn hiện tại (USD)"
    ]
    ws1.append(headers1)
    for col_idx in range(1, len(headers1) + 1):
        c = ws1.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border
    ws1.freeze_panes = "A2"

    all_rows = list(history or []) + list(active_trades or [])
    daily_stats = defaultdict(lambda: {'count': 0, 'wins': 0, 'be': 0, 'losses': 0, 'r': 0.0, 'usd': 0.0, 'bal': None})
    sys_stats = defaultdict(lambda: {'count': 0, 'wins': 0, 'be': 0, 'losses': 0, 'r': 0.0, 'usd': 0.0})

    for idx, t in enumerate(all_rows, 1):
        status = str(t.get('status', 'RUNNING'))
        sys_name = str(t.get('system', 'M5_SCALP'))
        rr_plan, r_val = _compute_r_and_rr(t)
        entry = float(t.get('entry_price') or 0.0)
        orig_sl = float(t.get('orig_sl') or t.get('sl') or 0.0)
        tp1 = float(t.get('tp1') or 0.0)
        tp2 = float(t.get('tp2') or 0.0)
        close_p = float(t.get('close_price') or 0.0) if t.get('close_price') else ""
        usd_val = t.get('profit_usd')
        bal_after = t.get('balance_after')
        if bal_after is None and status in ['RUNNING', 'PENDING_LIMIT', 'TP1_HIT_RISK_FREE'] and current_balance is not None:
            bal_after = current_balance

        tp2_disp = "Cross MMA15/90" if sys_name in ['MADRID_H4', 'MADRID_D1', 'MADRID_SWING'] else (round(tp2, 2) if tp2 else "-")
        row_vals = [
            idx,
            t.get('entry_time', ''),
            t.get('close_time', 'Đang chạy' if status in ['RUNNING', 'PENDING_LIMIT', 'TP1_HIT_RISK_FREE'] else ''),
            sys_name,
            t.get('asset', ''),
            t.get('signal', ''),
            round(entry, 2) if entry else "",
            round(orig_sl, 2) if orig_sl else "",
            round(tp1, 2) if tp1 else "",
            tp2_disp,
            round(close_p, 2) if close_p != "" else "",
            STATUS_VI.get(status, status),
            rr_plan,
            r_val if r_val is not None else "",
            round(float(usd_val), 2) if usd_val is not None else "",
            round(float(bal_after), 2) if bal_after is not None else ""
        ]
        ws1.append(row_vals)
        r_idx = ws1.max_row

        row_fill = None
        if status in ['RUNNING', 'PENDING_LIMIT', 'TP1_HIT_RISK_FREE']:
            row_fill = run_fill
        elif status == 'CLOSED_BREAKEVEN':
            row_fill = be_fill
        elif status == 'CLOSED_SL' or (r_val is not None and r_val < -0.1):
            row_fill = loss_fill
        elif r_val is not None and r_val > 0.1:
            row_fill = win_fill

        for col_idx in range(1, len(headers1) + 1):
            c = ws1.cell(row=r_idx, column=col_idx)
            c.border = thin_border
            if row_fill:
                c.fill = row_fill

        # Thống kê các lệnh đã đóng (không tính kèo hủy)
        if status not in ['RUNNING', 'PENDING_LIMIT', 'TP1_HIT_RISK_FREE', 'CANCELLED_MISSED', 'CANCELLED_INVALID']:
            d_key = _parse_date_key(t)
            r_num = float(r_val or 0.0)
            u_num = float(usd_val or 0.0)
            is_be = (status == 'CLOSED_BREAKEVEN')
            is_loss = (status == 'CLOSED_SL') or (not is_be and r_num < -0.1)
            is_win = not is_be and not is_loss

            for bucket in (daily_stats[d_key], sys_stats[sys_name]):
                bucket['count'] += 1
                if is_win:
                    bucket['wins'] += 1
                elif is_be:
                    bucket['be'] += 1
                else:
                    bucket['losses'] += 1
                bucket['r'] += r_num
                bucket['usd'] += u_num

            if bal_after is not None:
                daily_stats[d_key]['bal'] = round(float(bal_after), 2)

    _auto_fit_columns(ws1)

    # ===== SHEET 2: TỔNG HỢP THEO NGÀY =====
    ws2 = wb.create_sheet(title="Theo_Ngay")
    headers2 = ["Ngày", "Số lệnh đóng", "Thắng", "Hòa (BE)", "Thua", "Tổng R", "Lãi/Lỗ (USD)", "Vốn cuối ngày (USD)"]
    ws2.append(headers2)
    for col_idx in range(1, len(headers2) + 1):
        c = ws2.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border
    ws2.freeze_panes = "A2"

    for d_key in sorted(daily_stats.keys()):
        st = daily_stats[d_key]
        ws2.append([
            d_key, st['count'], st['wins'], st['be'], st['losses'],
            round(st['r'], 2), round(st['usd'], 2),
            st['bal'] if st['bal'] is not None else (round(current_balance, 2) if current_balance is not None else "")
        ])
    _auto_fit_columns(ws2)

    # ===== SHEET 3: TỔNG HỢP THEO PHƯƠNG PHÁP =====
    ws3 = wb.create_sheet(title="Theo_Phuong_Phap")
    headers3 = ["Phương pháp", "Số lệnh đóng", "Thắng", "Hòa (BE)", "Thua", "Winrate (%)", "Tổng R", "Lãi/Lỗ (USD)"]
    ws3.append(headers3)
    for col_idx in range(1, len(headers3) + 1):
        c = ws3.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = thin_border
    ws3.freeze_panes = "A2"

    for s_name in sorted(sys_stats.keys()):
        st = sys_stats[s_name]
        wr = round(st['wins'] / st['count'] * 100.0, 1) if st['count'] > 0 else 0.0
        ws3.append([
            s_name, st['count'], st['wins'], st['be'], st['losses'],
            wr, round(st['r'], 2), round(st['usd'], 2)
        ])
    _auto_fit_columns(ws3)

    wb.save(target_path)
    return target_path
