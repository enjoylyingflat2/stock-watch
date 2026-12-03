#!/usr/bin/env python3
"""輕量網頁版篩選引擎（僅使用 Python 標準庫）。

固定執行「大戶集中＋低檔盤整（總市值 ≥ 300 億元）」條件，
口徑與主專案離線儀表板（app/dashboard_data.py + app/filter_registry.py）完全一致。
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

# 篩選門檻（與主專案 filter_registry.py 的 chip_consolidating 組合完全一致）
THRESHOLDS = {
    'large_cap_min_yi': Decimal('300'),     # 總市值 ≥ 300 億元
    'large1000_min_pct': Decimal('40'),     # 逾 1,000 張（1,000,001 股以上，集保第 15 級）大戶持股 ≥ 40%
    'range_120d_max_pct': Decimal('35'),    # 近 120 交易日股價區間振幅 ≤ 35%
    'rally_120d_max_pct': Decimal('25'),    # 離近 120 交易日低點漲幅 ≤ 25%
    'pledge_red_pct': Decimal('30'),        # 董監質押 > 30% 亮紅燈
    'pledge_jump_pp': Decimal('10'),        # 董監質押單月大增 ≥ 10pp 亮紅燈（須相鄰兩月）
    'rally_red_pct': Decimal('50'),         # 近 120 日低點起漲 ≥ 50% 亮紅燈
    'min_valid_days_120d': 60,              # 120 日窗口至少 60 天有效收盤
    'min_valid_days_250d': 120,             # 250 日窗口至少 120 天有效收盤
}

MARKET_LABELS = {'TWSE': '上市', 'TPEX': '上櫃'}


def ex(x):
    """將數值轉為精確有理數（浮點先以 Decimal(repr(x)) 取十進位原貌）。"""
    if x is None or isinstance(x, Fraction):
        return x
    if isinstance(x, bool):
        raise TypeError('布林不是數值')
    if isinstance(x, float):
        return Fraction(Decimal(repr(x)))
    return Fraction(x)


def rounded(value, digits=2):
    if value is None or isinstance(value, (bool, int)):
        return value
    val = round(float(value), digits)
    return int(val) if val.is_integer() else val


def rally_pct(cur, base):
    if cur is None or base is None or ex(base) <= 0:
        return None
    return (ex(cur) - ex(base)) / ex(base) * 100


def ratio_pct(num, den):
    if num is None or den is None or ex(den) <= 0:
        return None
    return ex(num) / ex(den) * 100


def _week_start(day_str: str) -> dt.date:
    d = dt.date.fromisoformat(day_str)
    return d - dt.timedelta(days=d.weekday())


def _ym_shift(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[4:])
    idx = y * 12 + (m - 1) + n
    return f'{idx // 12:04d}{idx % 12 + 1:02d}'


def _load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def _load_prices(path: Path) -> dict:
    if path.exists():
        with gzip.open(path, 'rt', encoding='utf-8') as fh:
            return json.load(fh)
    plain = path.with_suffix('')
    if plain.exists():
        return json.loads(plain.read_text(encoding='utf-8'))
    raise FileNotFoundError(f'找不到輕量收盤價檔：{path}')


def _price_metrics(closes: dict, calendar: list[str], fallback_last, events: list, listed_date: str | None):
    prices = {d: px for d, px in sorted(closes.items()) if px is not None and px > 0}
    first_day = next(iter(prices), None)
    last_day = next(reversed(prices), None)
    last_px = prices.get(last_day)
    if last_day is None and fallback_last:
        last_day, last_px = fallback_last[0], fallback_last[1]

    win120 = calendar[-120:] if calendar else []
    win250 = calendar[-250:] if calendar else []
    cap120 = bool(win120) and any(win120[0] <= ev[0] <= win120[-1] for ev in events)
    cap250 = bool(win250) and any(win250[0] <= ev[0] <= win250[-1] for ev in events)

    close120 = [prices[d] for d in win120 if d in prices]
    close250 = [prices[d] for d in win250 if d in prices]

    has120 = (
        bool(win120)
        and len(close120) >= THRESHOLDS['min_valid_days_120d']
        and ((bool(listed_date) and listed_date <= win120[0])
             or (first_day is not None and first_day <= win120[0]))
    )
    has250 = (
        bool(win250)
        and len(close250) >= THRESHOLDS['min_valid_days_250d']
        and ((bool(listed_date) and listed_date <= win250[0])
             or (first_day is not None and first_day <= win250[0]))
    )

    low120 = None if cap120 or not has120 else min(close120)
    high120 = None if low120 is None else max(close120)
    rally120 = None if low120 is None else rally_pct(close120[-1], low120)
    range120 = None if rally120 is None else rally_pct(high120, low120)
    peak250 = max(close250) if has250 else None
    drawdown250 = (
        None if cap250 or peak250 is None or last_px is None
        else 100 - ratio_pct(last_px, peak250)
    )

    return {
        'price': last_px,
        'price_date': last_day,
        'low_120d': low120,
        'high_120d': high120,
        'rally_120d_pct': rally120,
        'range_120d_pct': range120,
        'drawdown_250d_pct': drawdown250,
        'cap_action_120d': cap120,
    }


def _close_in_week(prices: dict, report_day: str):
    wk_start = _week_start(report_day).isoformat()
    for day in sorted(prices, reverse=True):
        if wk_start <= day <= report_day and prices[day] is not None and prices[day] > 0:
            return prices[day]
    return None


def compute_watchlist(state_dir: Path) -> dict:
    """讀取 state_dir 內輕量狀態檔，計算「大戶集中＋低檔盤整（≥300億）」名單。"""
    companies_doc = _load_json(state_dir / 'companies.json', {})
    companies = companies_doc.get('companies', {})
    prices_doc = _load_prices(state_dir / 'prices.json.gz')
    calendars = prices_doc.get('calendars', {})
    closes_all = prices_doc.get('closes', {})
    last_prices = prices_doc.get('last_price', {})

    tdcc_doc = _load_json(state_dir / 'tdcc.json', {'weeks': [], 'by_week': {}})
    director_doc = _load_json(state_dir / 'director.json', {'months': [], 'by_month': {}})
    insiders_doc = _load_json(state_dir / 'insiders.json', {'dates': {}, 'sales': {}})
    caps_doc = _load_json(state_dir / 'cap_actions.json', {'events': {}})
    fin_doc = _load_json(state_dir / 'financials.json', {'quarter': None, 'flags': {}})
    val_doc = _load_json(state_dir / 'valuation.json', {'date': None, 'by_stock': {}})
    status_doc = _load_json(state_dir / 'status.json', {})

    twse_cal = calendars.get('TWSE', [])
    tpex_cal = calendars.get('TPEX', [])
    trade_date = min(d for d in (twse_cal[-1] if twse_cal else None, tpex_cal[-1] if tpex_cal else None) if d)

    tdcc_weeks = sorted(tdcc_doc.get('weeks', []))
    tdcc_latest_week = tdcc_weeks[-1] if tdcc_weeks else None
    tdcc_adjacent = (
        len(tdcc_weeks) >= 2
        and (_week_start(tdcc_weeks[-1]) - _week_start(tdcc_weeks[-2])).days == 7
    )

    dir_months = sorted(director_doc.get('months', []))
    dir_latest_month = dir_months[-1] if dir_months else None
    dir_adjacent = (
        len(dir_months) >= 2
        and dir_months[-2] == _ym_shift(dir_months[-1], -1)
    )

    # 彙整內部人市場賣股申報筆數（依市場涵蓋日）
    insider_dates = insiders_doc.get('dates', {})
    insider_sales_by_market = insiders_doc.get('sales', {})
    sale_counts: dict[str, dict[str, int]] = {'TWSE': {}, 'TPEX': {}}
    for market in ('TWSE', 'TPEX'):
        days = insider_dates.get(market, [])
        market_sales = insider_sales_by_market.get(market, {})
        counts: dict[str, int] = {}
        for day in days:
            for sid, cnt in market_sales.get(day, {}).items():
                counts[sid] = counts.get(sid, 0) + int(cnt)
        sale_counts[market] = counts

    fin_flags = fin_doc.get('flags', {})
    val_by_stock = val_doc.get('by_stock', {})
    cap_events = caps_doc.get('events', {})

    # 計算總市值與四項條件 + 紅燈排除
    passed_items = []
    red_excluded_count = 0
    large_cap_count = 0

    for sid, comp in sorted(companies.items()):
        market = comp['market']
        cal = calendars.get(market, [])
        closes = closes_all.get(sid, {})
        events = cap_events.get(sid, [])
        pm = _price_metrics(closes, cal, last_prices.get(sid), events, comp.get('listed_date'))

        price = pm['price']
        price_date = pm['price_date']
        # 股數口徑：與主專案一致，companies.json 已保存實際收盤日對齊股數（DR 為在台發行份數）
        shares = comp.get('shares')
        mcap_yi = (ex(price) * shares / 100_000_000) if (price is not None and shares) else None
        if mcap_yi is not None and mcap_yi >= THRESHOLDS['large_cap_min_yi']:
            large_cap_count += 1

        # 1) 總市值 ≥ 300 億元
        if mcap_yi is None or mcap_yi < THRESHOLDS['large_cap_min_yi']:
            continue

        # 2) 逾千張大戶持股 ≥ 40%
        tdcc_cur = tdcc_doc.get('by_week', {}).get(tdcc_latest_week, {}).get(sid) if tdcc_latest_week else None
        large1000 = tdcc_cur[0] if tdcc_cur and tdcc_cur[0] is not None else None
        retail20 = tdcc_cur[1] if tdcc_cur and len(tdcc_cur) > 1 else None
        if large1000 is None or ex(large1000) < THRESHOLDS['large1000_min_pct']:
            continue

        # 3) 近 120 日股價區間振幅 ≤ 35%
        range120 = pm['range_120d_pct']
        if range120 is None or range120 > THRESHOLDS['range_120d_max_pct']:
            continue

        # 4) 離近 120 日低點漲幅 ≤ 25%
        rally120 = pm['rally_120d_pct']
        if rally120 is None or rally120 > THRESHOLDS['rally_120d_max_pct']:
            continue

        # 5) 排除已確認踩中紅燈的公司
        red_hits = []

        # 紅燈 A：內部人申報市場賣股
        if insider_dates.get(market):
            if sale_counts[market].get(sid, 0) > 0:
                red_hits.append('內部人申報市場賣股')

        # 紅燈 B：本業虧錢、帳面卻賺錢
        ff = fin_flags.get(sid, {})
        if ff.get('op_loss_net_profit') is True:
            red_hits.append('本業虧錢、帳面卻賺錢')

        # 紅燈 C：帳面賺錢、營業現金流非正（金融保險業不適用）
        if not comp.get('is_finance') and ff.get('profit_no_cash') is True:
            red_hits.append('帳面賺錢、營業現金流非正')

        # 紅燈 D：董監質押偏高（> 30%）與單月大增（≥ 10pp，有相鄰兩月時）
        dir_cur = director_doc.get('by_month', {}).get(dir_latest_month, {}).get(sid) if dir_latest_month else None
        director_pct = dir_cur[0] if dir_cur and len(dir_cur) > 0 else None
        pledge_pct = dir_cur[1] if dir_cur and len(dir_cur) > 1 else None
        if pledge_pct is not None and ex(pledge_pct) > THRESHOLDS['pledge_red_pct']:
            red_hits.append('董監質押偏高')
        if dir_adjacent and pledge_pct is not None:
            dir_prev = director_doc.get('by_month', {}).get(dir_months[-2], {}).get(sid)
            prev_pledge = dir_prev[1] if dir_prev and len(dir_prev) > 1 else None
            if prev_pledge is not None and (ex(pledge_pct) - ex(prev_pledge)) >= THRESHOLDS['pledge_jump_pp']:
                red_hits.append('董監質押單月大增')

        # 紅燈 E：近 120 日低點起漲偏高（≥ 50%）
        if not pm['cap_action_120d'] and rally120 is not None and rally120 >= THRESHOLDS['rally_red_pct']:
            red_hits.append('近 120 日起漲偏高')

        # 紅燈 F：大戶減、散戶增且股價漲（有相鄰兩週時）
        if tdcc_adjacent and tdcc_cur:
            tdcc_prev = tdcc_doc.get('by_week', {}).get(tdcc_weeks[-2], {}).get(sid)
            if tdcc_prev and None not in (tdcc_prev[0], tdcc_prev[1], large1000, retail20):
                px_prev = _close_in_week(closes, tdcc_weeks[-2])
                px_cur = _close_in_week(closes, tdcc_weeks[-1])
                if px_prev is not None and px_cur is not None:
                    if (ex(large1000) < ex(tdcc_prev[0])
                            and ex(retail20) > ex(tdcc_prev[1])
                            and ex(px_cur) > ex(px_prev)):
                        red_hits.append('大戶減、散戶增且股價漲')

        if red_hits:
            red_excluded_count += 1
            continue

        # 估值欄位（顯示參考用）
        val_row = val_by_stock.get(sid) or {}
        pbr = None if ff.get('negative_equity') else val_row.get('pbr')
        yield_pct = val_row.get('yield_pct')
        pe = val_row.get('pe')

        passed_items.append({
            'stock_id': sid,
            'name': comp['name'],
            'market': market,
            'market_label': MARKET_LABELS.get(market, market),
            'industry': comp['industry'],
            'price': rounded(price),
            'price_date': price_date,
            'mcap_yi': rounded(mcap_yi),
            'issued_shares': shares,
            'large1000_pct': rounded(large1000),
            'range_120d_pct': rounded(range120),
            'rally_120d_pct': rounded(rally120),
            'low_120d': rounded(pm['low_120d']),
            'high_120d': rounded(pm['high_120d']),
            'drawdown_250d_pct': rounded(pm['drawdown_250d_pct']),
            'pbr': rounded(pbr),
            'pe': rounded(pe),
            'yield_pct': rounded(yield_pct),
            'director_pct': rounded(director_pct),
            'pledge_pct': rounded(pledge_pct),
        })

    active_red_rules = [
        '內部人申報市場賣股',
        '本業虧錢、帳面卻賺錢（近 4 季）',
        '帳面賺錢但營業現金流非正（近 4 季，金融業不適用）',
        '董監質押比率 > 30%',
        '近 120 交易日起漲 ≥ 50%',
    ]
    if dir_adjacent:
        active_red_rules.append('董監質押單月大增 ≥ 10 個百分點')
    if tdcc_adjacent:
        active_red_rules.append('大戶減、散戶增且同期股價上漲')

    twse_ins = insider_dates.get('TWSE', [])
    tpex_ins = insider_dates.get('TPEX', [])

    output = {
        'meta': {
            'title': '大戶集中＋低檔盤整（大公司名單）',
            'data_date': trade_date,
            'tdcc_date': tdcc_latest_week,
            'director_month': dir_latest_month,
            'fin_quarter': fin_doc.get('quarter'),
            'valuation_date': val_doc.get('date'),
            'insider_latest': {
                'TWSE': twse_ins[-1] if twse_ins else None,
                'TPEX': tpex_ins[-1] if tpex_ins else None,
            },
            'total_universe': len(companies),
            'large_cap_count': large_cap_count,
            'red_excluded_count': red_excluded_count,
            'passed_count': len(passed_items),
            'generated_at': status_doc.get('last_attempt_at') or f'{trade_date}T15:30:00+08:00',
            'update_status': {
                'degraded': bool(status_doc.get('degraded', False)),
                'message': status_doc.get('message', ''),
                'last_attempt_at': status_doc.get('last_attempt_at'),
                'last_success_at': status_doc.get('last_success_at'),
                'source_notes': status_doc.get('source_notes', {}),
            },
        },
        'rules': {
            'summary': [
                {'name': '大公司', 'threshold': '總市值 ≥ 300 億元', 'plain': '排除容易劇烈波動的小型股，聚焦中大型上市櫃公司（約前 280 大）。'},
                {'name': '大戶集中', 'threshold': '逾 1,000 張大戶 ≥ 40%', 'plain': '集保第 15 級（持有 1,000,001 股以上）帳戶持股占比至少 40%。'},
                {'name': '低檔整理', 'threshold': '120 日振幅 ≤ 35% 且離低點 ≤ 25%', 'plain': '近半年（120 交易日）股價在相對窄幅區間整理，且還沒從低點拉太遠。'},
                {'name': '避開紅燈', 'threshold': '排除已確認踩中紅燈者', 'plain': '排除：' + '、'.join(active_red_rules) + '。'},
            ],
            'active_red_rules': active_red_rules,
            'caveats': [
                '僅供個人研究參考，不是買賣建議，請再自行查閱公司公告與財報。',
                '近 120 日股價位置使用未還原收盤價；窗口內有減資、面額變更或大額除權（參考價驟降 ≥ 20%）的公司不計入，且須有至少 60 個有效收盤日涵蓋 120 日起點。',
                '官方殖利率（%）包含現金股利與股票股利，不等於純現金殖利率；遇高配股或非 10 元面額公司時數字可能偏高，請另核對股利公告。',
                '本網頁每日收盤後由 GitHub Actions 自動抓取公開官方資料更新；若遇休市或台灣官網暫時限制國外連線，會保留上一交易日名單並在頁首明確提示。',
            ],
        },
        'stocks': passed_items,
    }
    return output


def write_outputs(site_dir: Path, payload: dict) -> tuple[Path, Path]:
    data_dir = site_dir / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)
    json_path = data_dir / 'watchlist.json'
    js_path = data_dir / 'watchlist.js'
    text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    js_path.write_text(f'window.WATCHLIST_DATA = {text};\n', encoding='utf-8')
    return json_path, js_path


def main():
    site_dir = Path(__file__).resolve().parent.parent
    state_dir = site_dir / 'data' / 'state'
    payload = compute_watchlist(state_dir)
    json_path, js_path = write_outputs(site_dir, payload)
    meta = payload['meta']
    print(f"已產出 {meta['passed_count']} 家（資料日 {meta['data_date']}）-> {json_path.name}, {js_path.name}")


if __name__ == '__main__':
    main()
