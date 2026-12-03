#!/usr/bin/env python3
"""從本機主專案的唯讀 SQLite（data/stock.db）一次性匯出輕量版所需的狀態檔至 site/data/state/。

匯出後整個 site/data/state/ 僅約 1~1.5 MB，不再依賴 1GB 的 stock.db，
可供 GitHub Pages 與 GitHub Actions 獨立運作。
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

SITE_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = SITE_DIR.parent
for _p in (str(SCRIPTS_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import screen as lite_screen  # noqa: E402
from app import core, dashboard_data as dd, screener as sc  # noqa: E402


def _write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')


def seed(root: Path = ROOT_DIR, site_dir: Path = SITE_DIR) -> dict:
    state_dir = site_dir / 'data' / 'state'
    state_dir.mkdir(parents=True, exist_ok=True)

    # 先取得與主儀表板一致的完整資料（作為精確核對與財報紅燈/股數對齊來源）
    full = dd.build_data(root=root)
    meta = full['meta']
    trade_date = meta['data_date']
    stocks_by_id = {s['stock_id']: s for s in full['stocks']}

    db_uri = (root / 'data' / 'stock.db').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(db_uri, uri=True)) as conn:
        core.register_time_sql(conn)
        conn.execute('BEGIN')
        as_of = sc.default_as_of(conn)
        companies_raw = sc.load_companies(conn, as_of)
        quote_data, calendars, _, _, old_prices = dd._quotes(conn, companies_raw, as_of, trade_date)
        directors = sc.load_director(conn, as_of)
        tdcc = sc.load_tdcc(conn, as_of)
        ins_by_market, insider_dates = dd._load_latest_insiders(root, conn, as_of, as_of[:10])
        cap_start = min((cal[-260:] or cal)[0] for cal in calendars.values())
        caps = dd._load_price_events(conn, as_of, cap_start, trade_date)

    # 1) companies.json（與儀表板同口徑之最新對齊股數）
    companies_out = {}
    for sid, c in sorted(companies_raw.items()):
        st = stocks_by_id[sid]
        shares = st.get('dr_tw_units') if st['is_dr'] else st.get('issued_shares')
        companies_out[sid] = {
            'name': c['name'],
            'market': c['market'],
            'industry': c['industry'],
            'is_dr': bool(st['is_dr']),
            'is_finance': bool(c['is_finance']),
            'listed_date': c['listed_date'],
            'shares': shares,
            'shares_date': st.get('price_date') or trade_date,
        }
    _write_json(state_dir / 'companies.json', {
        'updated_date': trade_date,
        'companies': companies_out,
    })

    # 2) prices.json.gz（保留近 260 個交易日收盤價，加上長期停牌股之 last_price）
    kept_cals = {m: cal[-260:] for m, cal in calendars.items()}
    kept_sets = {m: set(cal) for m, cal in kept_cals.items()}
    closes_out = {}
    last_price_out = {}
    for sid, c in sorted(companies_raw.items()):
        m = c['market']
        allowed = kept_sets.get(m, set())
        series = {
            day: px
            for day, (px, _) in sorted(quote_data.get(sid, {}).items())
            if day in allowed and px is not None and px > 0
        }
        if series:
            closes_out[sid] = series
        elif old_prices.get(sid):
            old_day, old_px = old_prices[sid]
            last_price_out[sid] = [old_day, old_px]

    prices_path = state_dir / 'prices.json.gz'
    with gzip.open(prices_path, 'wt', encoding='utf-8', compresslevel=9) as fh:
        json.dump(
            {'calendars': kept_cals, 'closes': closes_out, 'last_price': last_price_out},
            fh,
            ensure_ascii=False,
            separators=(',', ':'),
        )

    # 3) tdcc.json（保留最新 2 週，若某檔僅存更早一期亦記錄至 latest_by_stock 以對齊主儀表板）
    tdcc_weeks = sorted({d for s in tdcc.values() for d in s})[-2:]
    tdcc_by_week = {wk: {} for wk in tdcc_weeks}
    tdcc_carry = {}
    for sid, series in sorted(tdcc.items()):
        in_recent = False
        for wk in tdcc_weeks:
            if wk in series:
                row = series[wk]
                tdcc_by_week[wk][sid] = [
                    row.get(sc.TDCC_LARGE_COL),
                    row.get(sc.TDCC_RETAIL_COL),
                ]
                in_recent = True
        if not in_recent and series:
            last_wk = max(series)
            row = series[last_wk]
            tdcc_carry[sid] = [last_wk, row.get(sc.TDCC_LARGE_COL), row.get(sc.TDCC_RETAIL_COL)]
    tdcc_payload = {'weeks': tdcc_weeks, 'by_week': tdcc_by_week}
    if tdcc_carry:
        tdcc_payload['latest_by_stock'] = tdcc_carry
    _write_json(state_dir / 'tdcc.json', tdcc_payload)

    # 4) director.json（保留最新 2 期，若某檔僅存更早一期亦記錄至 latest_by_stock 以對齊主儀表板）
    dir_months = sorted({ym for s in directors.values() for ym in s})[-2:]
    dir_by_month = {ym: {} for ym in dir_months}
    dir_carry = {}
    for sid, series in sorted(directors.items()):
        in_recent = False
        for ym in dir_months:
            if ym in series:
                row = series[ym]
                dir_by_month[ym][sid] = [
                    row.get('director_ratio_pct'),
                    row.get('pledged_ratio_pct'),
                ]
                in_recent = True
        if not in_recent and series:
            last_ym = max(series)
            row = series[last_ym]
            dir_carry[sid] = [last_ym, row.get('director_ratio_pct'), row.get('pledged_ratio_pct')]
    dir_payload = {'months': dir_months, 'by_month': dir_by_month}
    if dir_carry:
        dir_payload['latest_by_stock'] = dir_carry
    _write_json(state_dir / 'director.json', dir_payload)

    # 5) insiders.json（僅保留近 30 個日曆日內之涵蓋申報日與市場賣股家數）
    insider_cutoff = (dt.date.fromisoformat(trade_date) - dt.timedelta(days=29)).isoformat()
    kept_ins_dates = {
        m: sorted(d for d in set(insider_dates.get(m, [])) if insider_cutoff <= d <= trade_date)
        for m in ('TWSE', 'TPEX')
    }
    sales_out = {'TWSE': {}, 'TPEX': {}}
    for market in ('TWSE', 'TPEX'):
        allowed_days = set(kept_ins_dates[market])
        for r in sc.insider_market_sales(ins_by_market.get(market, [])):
            day = r['declare_date']
            if day not in allowed_days:
                continue
            sid = r['stock_id']
            sales_out[market].setdefault(day, {})
            sales_out[market][day][sid] = sales_out[market][day].get(sid, 0) + 1
    _write_json(state_dir / 'insiders.json', {
        'dates': kept_ins_dates,
        'sales': sales_out,
    })

    # 6) cap_actions.json（260 日內減資、面額變更、大額除權）
    cap_out = {
        sid: [[ev['ex_date'], ev['label']] for ev in evs if cap_start <= ev['ex_date'] <= trade_date]
        for sid, evs in sorted(caps.items())
    }
    cap_out = {sid: evs for sid, evs in cap_out.items() if evs}
    _write_json(state_dir / 'cap_actions.json', {'updated_date': trade_date, 'events': cap_out})

    # 7) financials.json（當季財報紅燈與負權益標記，一季才變一次）
    fin_flags = {}
    for sid, st in sorted(stocks_by_id.items()):
        entry = {}
        if st.get('flag_op_loss_net_profit') is not None:
            entry['op_loss_net_profit'] = bool(st['flag_op_loss_net_profit'])
        if st.get('flag_profit_no_cash') is not None:
            entry['profit_no_cash'] = bool(st['flag_profit_no_cash'])
        if st.get('negative_equity'):
            entry['negative_equity'] = True
        if entry:
            fin_flags[sid] = entry
    _write_json(state_dir / 'financials.json', {
        'quarter': meta['fin_quarter'],
        'updated_date': trade_date,
        'flags': fin_flags,
    })

    # 8) valuation.json（官方 PBR / 本益比 / 殖利率，供網頁名單顯示參考）
    val_out = {}
    for sid, st in sorted(stocks_by_id.items()):
        if any(st.get(k) is not None for k in ('pbr', 'pe', 'yield_pct')):
            val_out[sid] = {
                'pbr': st.get('pbr'),
                'pe': st.get('pe'),
                'yield_pct': st.get('yield_pct'),
            }
    _write_json(state_dir / 'valuation.json', {'date': trade_date, 'by_stock': val_out})

    # 9) status.json（初始正常狀態）
    _write_json(state_dir / 'status.json', {
        'degraded': False,
        'level': 'none',
        'title': '',
        'message': '',
        'last_attempt_at': f'{trade_date}T15:30:00+08:00',
        'last_success_at': f'{trade_date}T15:30:00+08:00',
        'source_notes': {
            'quotes': f'已同步至 {trade_date}',
            'tdcc': f'已同步至 {tdcc_weeks[-1]}' if tdcc_weeks else '尚無資料',
            'director': f'已同步至 {dir_months[-1]}' if dir_months else '尚無資料',
            'financials': f'已同步至 {meta["fin_quarter"]}',
        },
    })

    payload = lite_screen.compute_watchlist(state_dir)
    lite_screen.write_outputs(site_dir, payload)
    return payload


def seed_financials_only(root: Path = ROOT_DIR, site_dir: Path = SITE_DIR) -> dict:
    """僅從本機 stock.db 更新 site/data/state/financials.json 並重算輸出（保留既有日行情與籌碼）。"""
    state_dir = site_dir / 'data' / 'state'
    full = dd.build_data(root=root)
    meta = full['meta']
    trade_date = meta['data_date']
    fin_flags = {}
    for st in full['stocks']:
        entry = {}
        if st.get('flag_op_loss_net_profit') is not None:
            entry['op_loss_net_profit'] = bool(st['flag_op_loss_net_profit'])
        if st.get('flag_profit_no_cash') is not None:
            entry['profit_no_cash'] = bool(st['flag_profit_no_cash'])
        if st.get('negative_equity'):
            entry['negative_equity'] = True
        if entry:
            fin_flags[st['stock_id']] = entry
    _write_json(state_dir / 'financials.json', {
        'quarter': meta['fin_quarter'],
        'updated_date': trade_date,
        'flags': fin_flags,
    })
    payload = lite_screen.compute_watchlist(state_dir)
    lite_screen.write_outputs(site_dir, payload)
    return payload


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='從本機 stock.db 匯出輕量網頁版狀態檔')
    parser.add_argument('--financials-only', action='store_true', help='僅更新財報紅燈檔 financials.json')
    args = parser.parse_args()
    res = seed_financials_only() if args.financials_only else seed()
    meta = res['meta']
    mode = '季報紅燈更新' if args.financials_only else '種籽匯出'
    print(f"{mode}完成：共 {meta['passed_count']} 家（資料日 {meta['data_date']}，財報 {meta['fin_quarter']}）")
