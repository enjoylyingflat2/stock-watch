#!/usr/bin/env python3
"""輕量網頁版每日收盤後自動更新腳本（僅使用 Python 標準庫，零外部依賴）。

設計重點：
1. 由 GitHub Actions 排程於收盤後自動執行，不依賴任何個人電腦或 1GB 資料庫。
2. 台灣官方站點可能對國外（如美國 GitHub runner）IP 限流或暫時封鎖：
   - 每個來源獨立容錯重試，並對上市／上櫃收盤行情提供主＋備援端點。
   - 若當日上市或上櫃任一邊收盤行情抓取失敗或日期不同步，絕不寫入殘缺資料，
     而是完整保留前一交易日的名單與資料，並在 status.json 與網頁頁首明確標示。
3. 財報類紅燈一季才變動一次，平時每日排程沿用 financials.json，
   每季財報公布後可透過 --update-financials（或手動觸發 workflow）嘗試更新。
"""

from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import gzip
import http.client
import io
import json
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
SITE_DIR = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import screen as lite_screen  # noqa: E402

TW_TZ = dt.timezone(dt.timedelta(hours=8))
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

# 官方產業別對照表（與主專案 app/ingest/parsers.py 一致）
INDUSTRY_MAP = {
    '01': '01 水泥工業', '02': '02 食品工業', '03': '03 塑膠工業', '04': '04 紡織纖維',
    '05': '05 電機機械', '06': '06 電器電纜', '08': '08 玻璃陶瓷', '09': '09 造紙工業',
    '10': '10 鋼鐵工業', '11': '11 橡膠工業', '12': '12 汽車工業', '14': '14 建材營造',
    '15': '15 航運業', '16': '16 觀光餐旅', '17': '17 金融保險', '18': '18 貿易百貨',
    '19': '19 綜合', '20': '20 其他', '21': '21 化學工業', '22': '22 生技醫療業',
    '23': '23 油電燃氣業', '24': '24 半導體業', '25': '25 電腦及週邊設備業', '26': '26 光電業',
    '27': '27 通信網路業', '28': '28 電子零組件業', '29': '29 電子通路業', '30': '30 資訊服務業',
    '31': '31 其他電子業', '32': '32 文化創意業', '33': '33 農業科技業', '34': '34 電子商務',
    '35': '35 綠能環保', '36': '36 數位雲端', '37': '37 運動休閒', '38': '38 居家生活',
    '91': '91 存託憑證',
}

MARKET_SALE_METHODS = {
    '一般交易', '盤後定價交易', '鉅額逐筆交易', '鉅額配對交易',
    '鉅額交易', '零股交易', '拍賣', '標購',
}
DIRECTOR_ROLES = {
    '董事長本人', '副董事長本人', '常務董事本人', '董事本人', '監察人本人', '獨立董事本人',
}
MAJOR_EX_RIGHT_MAX_RATIO = Decimal('0.80')


def now_tw() -> dt.datetime:
    return dt.datetime.now(TW_TZ)


def now_tw_iso() -> str:
    return now_tw().replace(microsecond=0).isoformat()


def _ssl_context() -> ssl.SSLContext:
    """建立安全 SSL Context：維持憑證與主機驗證，但放寬 OpenSSL 3.5+ 的 X509_STRICT（台灣官網憑證缺 SKI）。"""
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~getattr(ssl, 'VERIFY_X509_STRICT', 0)
    return ctx


def _is_ipv6_unreachable(exc: BaseException) -> bool:
    """判斷是否為無 IPv6 路由環境（如 GitHub Actions runner）連到 AAAA 造成的網路不可達錯誤。"""
    cur: BaseException | None = exc
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        errno_val = getattr(cur, 'errno', None)
        if errno_val in (101, 10051):  # Linux ENETUNREACH=101, Windows WSAENETUNREACH=10051
            return True
        msg = str(cur).lower()
        if 'network is unreachable' in msg or 'errno 101' in msg:
            return True
        cur = getattr(cur, 'reason', None) or cur.__cause__ or cur.__context__
    return False


def _fetch_bytes_ipv4(
    url: str,
    *,
    headers: dict[str, str],
    data: bytes | None,
    timeout: int,
    ctx: ssl.SSLContext,
    max_redirects: int = 5,
) -> bytes:
    """強制透過 IPv4（AF_INET）建立 HTTP/HTTPS 連線，並保留完整 TLS SNI 與主機憑證驗證。"""
    cur_url = url
    method = 'POST' if data is not None else 'GET'
    payload = data
    for _ in range(max_redirects + 1):
        parsed = urllib.parse.urlsplit(cur_url)
        host = parsed.hostname
        if not host:
            raise ValueError(f'無效網址：{cur_url}')
        scheme = parsed.scheme.lower()
        port = parsed.port or (443 if scheme == 'https' else 80)
        path = parsed.path or '/'
        if parsed.query:
            path = f'{path}?{parsed.query}'

        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        if not infos:
            raise OSError(f'查無 IPv4 位址：{host}')

        last_sock_err: Exception | None = None
        raw_sock: socket.socket | None = None
        for af, socktype, proto, _, sa in infos:
            s = socket.socket(af, socktype, proto)
            s.settimeout(timeout)
            try:
                s.connect(sa)
                raw_sock = s
                break
            except Exception as err:
                last_sock_err = err
                s.close()
        if raw_sock is None:
            raise last_sock_err or OSError(f'IPv4 連線失敗：{host}:{port}')

        conn = (
            http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
            if scheme == 'https'
            else http.client.HTTPConnection(host, port, timeout=timeout)
        )
        try:
            if scheme == 'https':
                conn.sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            else:
                conn.sock = raw_sock
            req_headers = dict(headers)
            req_headers.setdefault('Host', host if parsed.port is None else f'{host}:{port}')
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader('Location')
                resp.read()
                if not loc:
                    raise urllib.error.HTTPError(cur_url, resp.status, 'redirect without Location', resp.headers, None)
                cur_url = urllib.parse.urljoin(cur_url, loc)
                if resp.status == 303:
                    method = 'GET'
                    payload = None
                continue
            if resp.status != 200:
                raise urllib.error.HTTPError(cur_url, resp.status, 'non-200', resp.headers, None)
            body = resp.read()
            if not body:
                raise ValueError('空回應')
            return body
        finally:
            conn.close()
    raise RuntimeError(f'IPv4 重導次數過多：{url}')


def fetch_bytes(url: str, *, data: bytes | None = None, timeout: int = 25, retries: int = 3) -> bytes:
    """帶重試、指數退避與 IPv4 退路的 HTTP 抓取（支援 GET / POST）。"""
    ctx = _ssl_context()
    headers = {
        'User-Agent': USER_AGENT,
        'Accept': 'application/json, text/csv, text/html, */*',
        'Accept-Language': 'zh-TW,zh;q=0.9,en;q=0.8',
    }
    if data is not None:
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                if resp.status != 200:
                    raise urllib.error.HTTPError(url, resp.status, 'non-200', resp.headers, None)
                body = resp.read()
                if not body:
                    raise ValueError('空回應')
                return body
        except Exception as exc:
            if _is_ipv6_unreachable(exc):
                try:
                    return _fetch_bytes_ipv4(url, headers=headers, data=data, timeout=timeout, ctx=ctx)
                except Exception as v4_exc:
                    exc = v4_exc
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'抓取失敗（{url}）：{last_err}')


# ------------------------------------------------------------------ 通用解析工具

def clean(value) -> str:
    return '' if value is None else str(value).lstrip('\ufeff').strip().replace('\u3000', '').strip()


def parse_date(raw) -> str | None:
    """支援 YYYYMMDD、YYYY-MM-DD、YYYY/MM/DD、YYYMMDD（民國7碼）、YYY/MM/DD。"""
    s = clean(raw)
    if not s:
        return None
    digits = re.sub(r'[^\d]', '', s)
    if len(digits) == 8:
        y, m, d = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
    elif len(digits) == 7:
        y, m, d = int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7])
    else:
        parts = re.findall(r'\d+', s)
        if len(parts) != 3:
            return None
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        if y < 1911:
            y += 1911
    try:
        return dt.date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_num(raw) -> float | None:
    s = clean(raw).replace(',', '').replace('%', '')
    if not s or s in ('-', '--', '---', '----', 'N/A', 'NA', '除息', '除權', '除權息'):
        return None
    try:
        val = float(s)
        return val if val == val else None
    except ValueError:
        return None


def parse_int(raw) -> int | None:
    s = clean(raw).replace(',', '')
    if not s or s in ('-', '--', '---', 'N/A'):
        return None
    try:
        return int(Decimal(s))
    except Exception:
        return None


def is_equity_code(code: str) -> bool:
    return bool(re.fullmatch(r'\d{4,6}', code)) and not code.startswith('00')


def load_json_body(raw: bytes):
    return json.loads(raw.decode('utf-8-sig'))


def _read_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def _write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')


def _read_prices(path: Path) -> dict:
    with gzip.open(path, 'rt', encoding='utf-8') as fh:
        return json.load(fh)


def _write_prices(path: Path, obj: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, 'wt', encoding='utf-8', compresslevel=9) as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(',', ':'))


# ------------------------------------------------------------------ 1. 每日收盤行情（主＋備援＋缺漏日補洞）

MAX_BACKFILL_WEEKDAYS = 15


def _maybe_sleep(fetcher, seconds: float = 0.3):
    """僅在真實連網抓取時適度限流，避免單元測試拖慢。"""
    if fetcher is fetch_bytes:
        time.sleep(seconds)


def fetch_twse_quotes_on_date(day_str: str, fetcher=fetch_bytes) -> tuple[str, dict[str, float]]:
    """查詢指定日期之證交所 MI_INDEX 收盤價，區分開市（open）與休市（holiday）。"""
    ymd = day_str.replace('-', '')
    url = (
        'https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX'
        f'?date={ymd}&type=ALLBUT0999&response=json'
    )
    body = load_json_body(fetcher(url))
    if not isinstance(body, dict) or 'stat' not in body:
        raise ValueError(f'TWSE MI_INDEX({day_str}) 回應格式異常')
    stat = clean(body.get('stat'))
    if stat != 'OK':
        if any(k in stat for k in ('沒有符合條件', '無資料', 'No data')):
            return 'holiday', {}
        raise ValueError(f'TWSE MI_INDEX({day_str}) 狀態異常：{stat}')

    ret_date = parse_date(body.get('date'))
    if ret_date and ret_date != day_str:
        raise ValueError(f'TWSE MI_INDEX({day_str}) 回傳日期不符：{ret_date}')
    target = next(
        (t for t in body.get('tables', []) if '每日收盤行情' in (t.get('title') or '')),
        None,
    )
    if not target:
        raise ValueError(f'TWSE MI_INDEX({day_str}) 缺少每日收盤行情表')
    fields = [clean(f) for f in target.get('fields', [])]
    ci = fields.index('證券代號')
    pi = fields.index('收盤價')
    closes = {}
    for row in target.get('data', []):
        code = clean(row[ci])
        px = parse_num(row[pi])
        if code and px is not None and px > 0:
            closes[code] = px
    if len(closes) < 800:
        raise ValueError(f'TWSE MI_INDEX({day_str}) 收盤家數異常（{len(closes)}）')
    return 'open', closes


def fetch_tpex_quotes_on_date(day_str: str, fetcher=fetch_bytes) -> tuple[str, dict[str, float]]:
    """查詢指定日期之櫃買中心 dailyQuotes 收盤價，區分開市（open）與休市（holiday）。"""
    ymd_slash = day_str.replace('-', '/')
    url = (
        'https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes'
        f'?date={ymd_slash}&response=json'
    )
    body = load_json_body(fetcher(url))
    if not isinstance(body, dict):
        raise ValueError(f'TPEx dailyQuotes({day_str}) 回應格式異常')
    stat = clean(body.get('stat'))
    if stat.lower() != 'ok':
        if any(k in stat.lower() for k in ('沒有', '無資料', 'no data')):
            return 'holiday', {}
        raise ValueError(f'TPEx dailyQuotes({day_str}) 狀態異常：{stat}')

    ret_date = parse_date(body.get('date'))
    if ret_date and ret_date != day_str:
        raise ValueError(f'TPEx dailyQuotes({day_str}) 回傳日期不符：{ret_date}')

    tables = body.get('tables') or []
    if not tables or not (tables[0].get('data') or []):
        return 'holiday', {}

    t0 = tables[0]
    t0_date = parse_date(t0.get('date'))
    if t0_date and t0_date != day_str:
        raise ValueError(f'TPEx dailyQuotes({day_str}) 表格日期不符：{t0_date}')
    fields = [clean(f) for f in t0.get('fields', [])]
    ci = fields.index('代號')
    pi = fields.index('收盤')
    closes = {}
    for row in t0.get('data', []):
        code = clean(row[ci])
        px = parse_num(row[pi])
        if code and px is not None and px > 0:
            closes[code] = px
    if len(closes) < 600:
        raise ValueError(f'TPEx dailyQuotes({day_str}) 收盤家數異常（{len(closes)}）')
    return 'open', closes


def backfill_missing_quotes(
    prev_trade_date: str,
    active_trade_date: str,
    fetcher=fetch_bytes,
    *,
    max_weekdays: int = MAX_BACKFILL_WEEKDAYS,
) -> list[tuple[str, dict[str, float], dict[str, float]]]:
    """檢查 prev_trade_date 與 active_trade_date 之間是否有漏抓交易日，並補齊歷史收盤價。

    任一中間平日無法確認開／休市或補抓失敗時，立即拋出例外以阻止寫入缺口行情。
    """
    start_d = dt.date.fromisoformat(prev_trade_date) + dt.timedelta(days=1)
    end_d = dt.date.fromisoformat(active_trade_date)
    weekdays: list[str] = []
    cur = start_d
    while cur < end_d:
        if cur.weekday() < 5:
            weekdays.append(cur.isoformat())
        cur += dt.timedelta(days=1)

    if not weekdays:
        return []
    if len(weekdays) > max_weekdays:
        raise RuntimeError(
            f'與前次交易日（{prev_trade_date}）相隔 {len(weekdays)} 個平日，'
            f'超過自動補洞上限（{max_weekdays} 天），請改由本機重匯狀態檔'
        )

    filled: list[tuple[str, dict[str, float], dict[str, float]]] = []
    for day_str in weekdays:
        _maybe_sleep(fetcher, 0.35)
        twse_state, twse_closes = fetch_twse_quotes_on_date(day_str, fetcher=fetcher)
        _maybe_sleep(fetcher, 0.35)
        tpex_state, tpex_closes = fetch_tpex_quotes_on_date(day_str, fetcher=fetcher)
        if twse_state != tpex_state:
            raise RuntimeError(
                f'缺漏日 {day_str} 上市（{twse_state}）與上櫃（{tpex_state}）開市狀態不一致'
            )
        if twse_state == 'open':
            filled.append((day_str, twse_closes, tpex_closes))
    return filled


def fetch_twse_quotes(fetcher=fetch_bytes) -> tuple[str, dict[str, float]]:
    """抓取證交所當日收盤價（主：STOCK_DAY_ALL，備援：MI_INDEX）。"""
    errors = []
    # 主端點：OpenAPI STOCK_DAY_ALL（約 0.3 MB）
    try:
        recs = load_json_body(fetcher('https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL'))
        if not isinstance(recs, list) or not recs:
            raise ValueError('STOCK_DAY_ALL 回傳空資料')
        days = set()
        closes = {}
        for r in recs:
            day = parse_date(r.get('Date'))
            if day:
                days.add(day)
            code = clean(r.get('Code'))
            px = parse_num(r.get('ClosingPrice'))
            if code and px is not None and px > 0:
                closes[code] = px
        if len(days) != 1 or len(closes) < 800:
            raise ValueError(f'STOCK_DAY_ALL 日期或家數異常（days={sorted(days)}, n={len(closes)}）')
        return days.pop(), closes
    except Exception as exc:
        errors.append(f'STOCK_DAY_ALL: {exc}')

    # 備援端點：MI_INDEX（往前試最近 5 天）
    today = now_tw().date()
    for offset in range(5):
        day_obj = today - dt.timedelta(days=offset)
        if day_obj.weekday() >= 5:
            continue
        day_str = day_obj.isoformat()
        try:
            state, closes = fetch_twse_quotes_on_date(day_str, fetcher=fetcher)
            if state == 'open':
                return day_str, closes
        except Exception as exc:
            errors.append(f'MI_INDEX({day_str}): {exc}')
    raise RuntimeError('上市收盤行情主／備援皆失敗：' + '；'.join(errors[-2:]))


def fetch_tpex_quotes(fetcher=fetch_bytes) -> tuple[str, dict[str, float]]:
    """抓取櫃買中心當日收盤價（主：OpenAPI daily_close_quotes，備援：dailyQuotes）。"""
    errors = []
    # 主端點：TPEx OpenAPI（約 5 MB）
    try:
        recs = load_json_body(fetcher('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes'))
        if not isinstance(recs, list) or not recs:
            raise ValueError('tpex_mainboard_daily_close_quotes 回傳空資料')
        days = set()
        closes = {}
        for r in recs:
            day = parse_date(r.get('Date'))
            if day:
                days.add(day)
            code = clean(r.get('SecuritiesCompanyCode'))
            px = parse_num(r.get('Close'))
            if code and px is not None and px > 0:
                closes[code] = px
        if len(days) != 1 or len(closes) < 600:
            raise ValueError(f'TPEx OpenAPI 日期或家數異常（days={sorted(days)}, n={len(closes)}）')
        return days.pop(), closes
    except Exception as exc:
        errors.append(f'TPEx OpenAPI: {exc}')

    # 備援端點：dailyQuotes（往前試最近 5 天）
    today = now_tw().date()
    for offset in range(5):
        day_obj = today - dt.timedelta(days=offset)
        if day_obj.weekday() >= 5:
            continue
        day_str = day_obj.isoformat()
        try:
            state, closes = fetch_tpex_quotes_on_date(day_str, fetcher=fetcher)
            if state == 'open':
                return day_str, closes
        except Exception as exc:
            errors.append(f'dailyQuotes({day_str}): {exc}')
    raise RuntimeError('上櫃收盤行情主／備援皆失敗：' + '；'.join(errors[-2:]))


# ------------------------------------------------------------------ 2. 公司主檔與當日發行股數

def fetch_companies(fetcher=fetch_bytes) -> dict[str, dict]:
    """抓取上市與上櫃公司基本資料。"""
    twse = load_json_body(fetcher('https://openapi.twse.com.tw/v1/opendata/t187ap03_L'))
    tpex = load_json_body(fetcher('https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O'))
    if not isinstance(twse, list) or len(twse) < 800 or not isinstance(tpex, list) or len(tpex) < 600:
        raise ValueError('公司基本資料筆數異常')

    out = {}
    for r in twse:
        sid = clean(r.get('公司代號'))
        if not sid:
            continue
        ind_code = clean(r.get('產業別')).zfill(2) if clean(r.get('產業別')).isdigit() else clean(r.get('產業別'))
        ind_label = INDUSTRY_MAP.get(ind_code, f'{ind_code} 未知' if ind_code else '未知')
        out[sid] = {
            'name': clean(r.get('公司簡稱')) or clean(r.get('公司名稱')),
            'market': 'TWSE',
            'industry': ind_label,
            'is_dr': ind_code == '91',
            'is_finance': ind_code == '17',
            'listed_date': parse_date(r.get('上市日期')),
            'base_shares': parse_int(r.get('已發行普通股數或TDR原股發行股數')),
        }

    for r in tpex:
        sid = clean(r.get('SecuritiesCompanyCode'))
        if not sid:
            continue
        ind_code = clean(r.get('SecuritiesIndustryCode')).zfill(2) if clean(r.get('SecuritiesIndustryCode')).isdigit() else clean(r.get('SecuritiesIndustryCode'))
        ind_label = INDUSTRY_MAP.get(ind_code, f'{ind_code} 未知' if ind_code else '未知')
        out[sid] = {
            'name': clean(r.get('CompanyAbbreviation')) or clean(r.get('CompanyName')),
            'market': 'TPEX',
            'industry': ind_label,
            'is_dr': ind_code == '91',
            'is_finance': ind_code == '17',
            'listed_date': parse_date(r.get('DateOfListing')),
            'base_shares': parse_int(r.get('IssueShares')),
        }
    return out


def fetch_market_shares_on_date(market: str, trade_date: str, fetcher=fetch_bytes) -> dict[str, int]:
    """嚴格抓取指定市場與交易日之官方外資持股統計表發行股數（DR 為在台發行份數）。"""
    ymd = trade_date.replace('-', '')
    ymd_slash = trade_date.replace('-', '/')
    out: dict[str, int] = {}

    if market == 'TWSE':
        body = load_json_body(fetcher(
            f'https://www.twse.com.tw/rwd/zh/fund/MI_QFIIS?date={ymd}&selectType=ALLBUT0999&response=json'
        ))
        if not isinstance(body, dict) or body.get('stat') != 'OK':
            raise ValueError(f'TWSE MI_QFIIS({trade_date}) 狀態異常：{body.get("stat") if isinstance(body, dict) else "格式錯誤"}')
        ret_date = parse_date(body.get('date'))
        if ret_date != trade_date:
            raise ValueError(f'TWSE MI_QFIIS 要 {trade_date} 卻回傳 {ret_date}')
        fields = [clean(f) for f in body.get('fields', [])]
        ci = fields.index('證券代號')
        si = fields.index('發行股數')
        for row in body.get('data', []):
            code = clean(row[ci])
            qty = parse_int(row[si])
            if code and qty and qty > 0:
                out[code] = qty
        if not out:
            raise ValueError(f'TWSE MI_QFIIS({trade_date}) 沒有發行股數資料')
        return out

    if market == 'TPEX':
        body = load_json_body(fetcher(
            f'https://www.tpex.org.tw/www/zh-tw/insti/qfii?date={ymd_slash}&response=json'
        ))
        tables = body.get('tables') or [] if isinstance(body, dict) else []
        if not tables:
            raise ValueError(f'TPEx qfii({trade_date}) 缺少表格')
        ret_date = parse_date(tables[0].get('date'))
        if ret_date != trade_date:
            raise ValueError(f'TPEx qfii 要 {trade_date} 卻回傳 {ret_date}')
        fields = [clean(f) for f in tables[0].get('fields', [])]
        ci = fields.index('代號')
        si = fields.index('發行股數(A)')
        for row in tables[0].get('data', []):
            code = clean(row[ci])
            qty = parse_int(row[si])
            if code and qty and qty > 0:
                out[code] = qty
        if not out:
            raise ValueError(f'TPEx qfii({trade_date}) 沒有發行股數資料')
        return out

    raise ValueError(f'未知市場：{market}')


def fetch_daily_shares_with_status(
    trade_date: str,
    fetcher=fetch_bytes,
) -> tuple[dict[tuple[str, str], int], dict[str, str]]:
    """抓取指定交易日之上市／上櫃外資持股統計表發行股數，並明確回報失敗市場。"""
    shares: dict[tuple[str, str], int] = {}
    errors: dict[str, str] = {}
    for market in ('TWSE', 'TPEX'):
        try:
            for code, qty in fetch_market_shares_on_date(market, trade_date, fetcher=fetcher).items():
                shares[(market, code)] = qty
        except Exception as exc:
            errors[market] = str(exc)
    return shares, errors


def fetch_daily_shares(trade_date: str, fetcher=fetch_bytes) -> dict[tuple[str, str], int]:
    """抓取指定交易日之上市／上櫃外資持股統計表發行股數（DR 為在台發行份數）。"""
    shares, _ = fetch_daily_shares_with_status(trade_date, fetcher=fetcher)
    return shares


# ------------------------------------------------------------------ 3. 集保 1-5（每週，主＋備援）

def _build_tdcc_ratios(days: set[str], tiers: dict[str, dict[int, int | None]], source_label: str) -> tuple[str, dict[str, list[float | None]]]:
    days_clean = {d for d in days if d}
    if len(days_clean) != 1 or not tiers:
        raise ValueError(f'{source_label} 日期或家數異常（days={sorted(days_clean)}, n={len(tiers)}）')
    day = parse_date(days_clean.pop())
    if not day:
        raise ValueError(f'{source_label} 日期無法解析')

    out = {}
    for code, t in tiers.items():
        total = t.get(17)
        if not total or total <= 0:
            # 與主版 parsers.tdcc 一致：最新一期該股缺總股數時記為 [None, None]（資料不足），不回溯沿用前期
            out[code] = [None, None]
            continue
        ge1000 = t.get(15)
        le20_vals = [t.get(i) for i in range(1, 6)]
        le20 = None if None in le20_vals else sum(le20_vals)
        large_pct = (ge1000 / total * 100) if ge1000 is not None else None
        retail_pct = (le20 / total * 100) if le20 is not None else None
        out[code] = [large_pct, retail_pct]
    if not any(v[0] is not None or v[1] is not None for v in out.values()):
        raise ValueError(f'{source_label} 沒有有效個股分級資料')
    return day, out


def _fetch_tdcc_openapi(fetcher=fetch_bytes) -> tuple[str, dict[str, list[float | None]]]:
    """主端點：集保 OpenAPI JSON（openapi.tdcc.com.tw，純 IPv4 Azure 端點）。"""
    recs = load_json_body(fetcher('https://openapi.tdcc.com.tw/v1/opendata/1-5', timeout=45))
    if not isinstance(recs, list) or not recs:
        raise ValueError('集保 OpenAPI 1-5 回傳空資料')

    tiers: dict[str, dict[int, int | None]] = collections.defaultdict(dict)
    days: set[str] = set()
    for raw_rec in recs:
        if not isinstance(raw_rec, dict):
            continue
        r = {clean(k): v for k, v in raw_rec.items()}
        day_raw = clean(r.get('資料日期'))
        if day_raw:
            days.add(day_raw)
        code = clean(r.get('證券代號'))
        if is_equity_code(code):
            tier_raw = clean(r.get('持股分級'))
            if tier_raw.isdigit():
                tiers[code][int(tier_raw)] = parse_int(r.get('股數'))
    return _build_tdcc_ratios(days, tiers, '集保 OpenAPI 1-5')


def _fetch_tdcc_csv(fetcher=fetch_bytes) -> tuple[str, dict[str, list[float | None]]]:
    """備援端點：集保 smart.tdcc.com.tw 1-5 CSV。"""
    raw = fetcher('https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5')
    reader = csv.reader(io.StringIO(raw.decode('utf-8-sig')))
    header = [clean(h) for h in next(reader, [])]
    if header[:5] != ['資料日期', '證券代號', '持股分級', '人數', '股數']:
        raise ValueError(f'集保 1-5 欄頭不符：{header}')

    tiers: dict[str, dict[int, int | None]] = collections.defaultdict(dict)
    days: set[str] = set()
    for row in reader:
        if len(row) < 5:
            continue
        days.add(clean(row[0]))
        code = clean(row[1])
        if is_equity_code(code):
            tier = int(clean(row[2]))
            tiers[code][tier] = parse_int(row[4])
    return _build_tdcc_ratios(days, tiers, '集保 CSV 1-5')


def fetch_tdcc(fetcher=fetch_bytes) -> tuple[str, dict[str, list[float | None]]]:
    """抓取集保 1-5 股權分散表（主：openapi.tdcc.com.tw JSON，備援：smart.tdcc.com.tw CSV）。"""
    errors: list[str] = []
    for label, fn in (('OpenAPI', _fetch_tdcc_openapi), ('CSV', _fetch_tdcc_csv)):
        try:
            return fn(fetcher=fetcher)
        except Exception as exc:
            errors.append(f'{label}: {exc}')
    raise RuntimeError('集保 1-5 主／備援皆失敗：' + '；'.join(errors))


# ------------------------------------------------------------------ 4. 董監持股與質押（每月）

def _parse_director_records(recs: list[dict], shares_lookup: dict[str, int | None]) -> tuple[str | None, dict[str, list[float | None]]]:
    people: dict[str, dict[str, set]] = collections.defaultdict(lambda: collections.defaultdict(set))
    yms: set[str] = set()
    for raw_rec in recs:
        r = {clean(k): v for k, v in raw_rec.items()}
        code = clean(r.get('公司代號'))
        if not code:
            continue
        ym_raw = clean(r.get('資料年月'))
        if not re.fullmatch(r'\d{3}(0[1-9]|1[0-2])', ym_raw):
            continue
        ym = f'{int(ym_raw[:3]) + 1911}{ym_raw[3:]}'
        yms.add(ym)
        people.setdefault(code, collections.defaultdict(set))
        role = clean(r.get('職稱'))
        if role in DIRECTOR_ROLES:
            name = clean(r.get('姓名'))
            people[code][name].add((parse_int(r.get('目前持股')), parse_int(r.get('設質股數'))))

    if len(yms) != 1:
        return None, {}
    ym = yms.pop()
    out = {}
    for code, who in people.items():
        ok = bool(who) and all(len(v) == 1 and None not in next(iter(v)) for v in who.values())
        if not ok:
            # 與主版 parsers.director_holdings 一致：本期有人缺值或股數衝突時記為 [None, None]（資料不足），
            # 絕不跳過導致 screen.py 回溯沿用前一期舊紅燈！
            out[code] = [None, None]
            continue
        held_total = sum(next(iter(v))[0] for v in who.values())
        pledged_total = sum(next(iter(v))[1] for v in who.values())
        base = shares_lookup.get(code)
        dir_pct = (held_total / base * 100) if (base and held_total <= base) else None
        pledge_pct = (pledged_total / held_total * 100) if held_total > 0 else None
        out[code] = [dir_pct, pledge_pct]
    return ym, out


def month_end_trading_day_from_calendar(calendar: list[str], ym: str) -> str | None:
    """從既有市場交易日曆查出指定月份（YYYYMM）的最後一個交易日。"""
    if not ym or not re.fullmatch(r'\d{6}', ym):
        return None
    prefix = f'{ym[:4]}-{ym[4:]}-'
    days = [d for d in calendar if d.startswith(prefix)]
    return max(days) if days else None


def _extract_director_ym(recs: list[dict]) -> str | None:
    if not isinstance(recs, list):
        raise ValueError('董監申報格式錯誤')
    yms: set[str] = set()
    for raw_rec in recs:
        r = {clean(k): v for k, v in raw_rec.items()}
        if not clean(r.get('公司代號')):
            continue
        ym_raw = clean(r.get('資料年月'))
        if not re.fullmatch(r'\d{3}(0[1-9]|1[0-2])', ym_raw):
            continue
        yms.add(f'{int(ym_raw[:3]) + 1911}{ym_raw[3:]}')
    if len(yms) != 1:
        return None
    return yms.pop()


def fetch_directors(
    calendars: dict[str, list[str]],
    active_trade_date: str,
    fetcher=fetch_bytes,
) -> tuple[str | None, dict[str, list[float | None]]]:
    """抓取上市櫃董監持股與質押，並依主儀表板口徑取該資料月份月底交易日之官方發行股數作為分母。"""
    market_urls = (
        ('TWSE', 'https://openapi.twse.com.tw/v1/opendata/t187ap11_L'),
        ('TPEX', 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap11_O'),
    )
    fetched: list[tuple[str, list[dict], str | None]] = []
    yms: set[str] = set()
    for market, url in market_urls:
        recs = load_json_body(fetcher(url))
        ym = _extract_director_ym(recs)
        fetched.append((market, recs, ym))
        if ym:
            yms.add(ym)
    if len(yms) != 1 or any(ym is None for _, _, ym in fetched):
        raise ValueError(f'董監資料年月異常：{sorted(yms)}')

    dir_ym = yms.pop()
    active_ym = active_trade_date[:4] + active_trade_date[5:7]
    if dir_ym >= active_ym:
        raise ValueError(f'董監資料年月（{dir_ym}）尚未結束，無法決定月底交易日分母')

    combined: dict[str, list[float | None]] = {}
    for market, recs, _ in fetched:
        month_end_day = month_end_trading_day_from_calendar(calendars.get(market, []), dir_ym)
        if not month_end_day:
            raise ValueError(f'缺少 {market} {dir_ym} 月底交易日曆，無法取得同月發行股數')
        _maybe_sleep(fetcher, 0.25)
        month_shares = fetch_market_shares_on_date(market, month_end_day, fetcher=fetcher)
        parsed_ym, parsed = _parse_director_records(recs, month_shares)
        if parsed_ym != dir_ym:
            raise ValueError(f'{market} 董監資料年月不一致：{parsed_ym} != {dir_ym}')
        combined.update(parsed)

    if not combined:
        raise ValueError(f'董監資料（{dir_ym}）為空')
    return dir_ym, combined


# ------------------------------------------------------------------ 5. 內部人申報賣股（每日）

def fetch_insiders(fetcher=fetch_bytes) -> dict[str, tuple[str | None, dict[str, int]]]:
    out = {}
    configs = [
        ('TWSE', 'https://openapi.twse.com.tw/v1/opendata/t187ap12_L', '公司代號', '出表日期'),
        ('TPEX', 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap12_O', 'SecuritiesCompanyCode', 'Date'),
    ]
    for market, url, code_k, date_k in configs:
        recs = load_json_body(fetcher(url))
        if not isinstance(recs, list):
            raise ValueError(f'{market} 內部人申報格式錯誤')
        day = None
        sales: dict[str, int] = {}
        for raw_rec in recs:
            r = {clean(k): v for k, v in raw_rec.items()}
            d = parse_date(r.get(date_k))
            if d:
                day = d
            code = clean(r.get(code_k))
            if not code:
                continue
            method = clean(r.get('預定轉讓方式及股數-轉讓方式'))
            if method in MARKET_SALE_METHODS:
                sales[code] = sales.get(code, 0) + 1
        out[market] = (day, sales)
    return out


# ------------------------------------------------------------------ 6. 官方估值（顯示參考用）

def fetch_valuation(
    expected_date: str | None = None,
    fetcher=fetch_bytes,
) -> tuple[str, dict[str, dict]]:
    """抓取上市與上櫃官方估值（PBR／本益比／殖利率），嚴格要求兩市場同日且與行情日一致。"""
    twse = load_json_body(fetcher('https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL'))
    if not isinstance(twse, list) or not twse:
        raise ValueError('上市官方估值回傳空資料')
    twse_days: set[str] = set()
    twse_out: dict[str, dict] = {}
    for r in twse:
        d = parse_date(r.get('Date'))
        if d:
            twse_days.add(d)
        code = clean(r.get('Code'))
        if code:
            twse_out[code] = {
                'pbr': parse_num(r.get('PBratio')),
                'pe': parse_num(r.get('PEratio')),
                'yield_pct': parse_num(r.get('DividendYield')),
            }
    if len(twse_days) != 1 or not twse_out:
        raise ValueError(f'上市官方估值日期異常：{sorted(twse_days)}')
    twse_day = twse_days.pop()

    tpex = load_json_body(fetcher('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis'))
    if not isinstance(tpex, list) or not tpex:
        raise ValueError('上櫃官方估值回傳空資料')
    tpex_days: set[str] = set()
    tpex_out: dict[str, dict] = {}
    for r in tpex:
        d = parse_date(r.get('Date'))
        if d:
            tpex_days.add(d)
        code = clean(r.get('SecuritiesCompanyCode'))
        if code:
            tpex_out[code] = {
                'pbr': parse_num(r.get('PriceBookRatio')),
                'pe': parse_num(r.get('PriceEarningRatio')),
                'yield_pct': parse_num(r.get('YieldRatio')),
            }
    if len(tpex_days) != 1 or not tpex_out:
        raise ValueError(f'上櫃官方估值日期異常：{sorted(tpex_days)}')
    tpex_day = tpex_days.pop()

    if twse_day != tpex_day:
        raise ValueError(f'上市（{twse_day}）與上櫃（{tpex_day}）官方估值日期不一致，暫不混用')
    if expected_date and twse_day != expected_date:
        raise ValueError(f'官方估值日（{twse_day}）尚未同步至行情日（{expected_date}）')

    out = dict(twse_out)
    out.update(tpex_out)
    return twse_day, out


# ------------------------------------------------------------------ 7. 公司行動（減資／面額變更／大額除權）

def fetch_recent_cap_actions(end_date: str, days_back: int = 35, fetcher=fetch_bytes) -> dict[str, list[list[str]]]:
    end = dt.date.fromisoformat(end_date)
    start = end - dt.timedelta(days=days_back)
    s_twse, e_twse = start.strftime('%Y%m%d'), end.strftime('%Y%m%d')
    s_tpex, e_tpex = start.strftime('%Y/%m/%d'), end.strftime('%Y/%m/%d')

    events: dict[str, list[list[str]]] = collections.defaultdict(list)
    errors: list[str] = []

    def _add(sid: str, day: str | None, label: str):
        if sid and day and [day, label] not in events[sid]:
            events[sid].append([day, label])

    # TWSE 減資 / 面額變更 / 大額除權
    for path, label, is_exright in (
        ('reducation/TWTAUU', '減資', False),
        ('change/TWTB8U', '面額變更', False),
        ('exRight/TWT49U', '大額除權', True),
    ):
        try:
            url = f'https://www.twse.com.tw/rwd/zh/{path}?startDate={s_twse}&endDate={e_twse}&response=json'
            body = load_json_body(fetcher(url))
            if not isinstance(body, dict) or 'stat' not in body:
                raise ValueError('回應格式異常')
            stat = clean(body.get('stat'))
            if stat != 'OK':
                if any(k in stat for k in ('沒有符合條件', '無資料', 'No data')):
                    continue
                raise ValueError(f'狀態異常：{stat}')
            fields = [clean(f) for f in body.get('fields', [])]
            for row in body.get('data', []):
                row_map = dict(zip(fields, row))
                sid = clean(row_map.get('股票代號') or row_map.get('證券代號'))
                day = parse_date(
                    row_map.get('恢復買賣日期') or row_map.get('換發新股上市日期') or row_map.get('資料日期')
                )
                if not is_exright:
                    _add(sid, day, label)
                else:
                    kind = clean(row_map.get('權/息') or row_map.get('權息'))
                    if '權' not in kind:
                        continue
                    prev_px = parse_num(row_map.get('除權息前收盤價'))
                    ref_px = parse_num(row_map.get('除權息參考價'))
                    if prev_px and prev_px > 0 and ref_px is not None:
                        if Decimal(str(ref_px)) / Decimal(str(prev_px)) <= MAJOR_EX_RIGHT_MAX_RATIO:
                            _add(sid, day, label)
        except Exception as exc:
            errors.append(f'TWSE {label}: {exc}')

    # TPEx 減資 / 面額變更 / 大額除權
    for path, label, is_exright in (
        ('revivt', '減資', False),
        ('pvChgRslt', '面額變更', False),
        ('exDailyQ', '大額除權', True),
    ):
        try:
            url = f'https://www.tpex.org.tw/www/zh-tw/bulletin/{path}?startDate={s_tpex}&endDate={e_tpex}&response=json'
            body = load_json_body(fetcher(url))
            if not isinstance(body, dict) or 'stat' not in body:
                raise ValueError('回應格式異常')
            stat = clean(body.get('stat'))
            if stat.lower() != 'ok':
                if any(k in stat.lower() for k in ('沒有', '無資料', 'no data')):
                    continue
                raise ValueError(f'狀態異常：{stat}')
            tables = body.get('tables')
            if not isinstance(tables, list):
                raise ValueError('缺少 tables 欄位')
            if not tables:
                continue
            fields = [clean(f) for f in tables[0].get('fields', [])]
            for row in tables[0].get('data', []):
                row_map = dict(zip(fields, row))
                sid = clean(row_map.get('股票代號') or row_map.get('證券代號') or row_map.get('代號'))
                day = parse_date(
                    row_map.get('恢復買賣日期') or row_map.get('除權息日期') or row_map.get('日期')
                )
                if not is_exright:
                    _add(sid, day, label)
                else:
                    kind = clean(row_map.get('除權/除息') or row_map.get('權/息') or '')
                    if '權' not in kind:
                        continue
                    prev_px = parse_num(row_map.get('除權息前收盤價'))
                    ref_px = parse_num(row_map.get('除權息參考價'))
                    if prev_px and prev_px > 0 and ref_px is not None:
                        if Decimal(str(ref_px)) / Decimal(str(prev_px)) <= MAJOR_EX_RIGHT_MAX_RATIO:
                            _add(sid, day, label)
        except Exception as exc:
            errors.append(f'TPEx {label}: {exc}')

    if errors:
        raise RuntimeError('；'.join(errors[:2]))

    return dict(events)


# ------------------------------------------------------------------ 主流程：安全更新＋降級保護

def run_update(
    site_dir: Path = SITE_DIR,
    state_dir: Path | None = None,
    output_dir: Path | None = None,
    *,
    recompute_only: bool = False,
    allow_same_date: bool = False,
    fetcher=fetch_bytes,
    today: dt.date | str | None = None,
) -> dict:
    """執行每日更新並重算輸出，回傳最新 watchlist payload。"""
    state_dir = state_dir or (site_dir / 'data' / 'state')
    output_dir = output_dir or site_dir
    attempt_ts = now_tw_iso()
    today_str = (
        today.isoformat() if isinstance(today, dt.date)
        else str(today) if today is not None
        else now_tw().date().isoformat()
    )

    if recompute_only:
        payload = lite_screen.compute_watchlist(state_dir)
        lite_screen.write_outputs(output_dir, payload)
        return payload

    companies_doc = _read_json(state_dir / 'companies.json', {'updated_date': None, 'companies': {}})
    prices_doc = _read_prices(state_dir / 'prices.json.gz')
    tdcc_doc = _read_json(state_dir / 'tdcc.json', {'weeks': [], 'by_week': {}})
    director_doc = _read_json(state_dir / 'director.json', {'months': [], 'by_month': {}})
    insiders_doc = _read_json(state_dir / 'insiders.json', {'dates': {'TWSE': [], 'TPEX': []}, 'sales': {'TWSE': {}, 'TPEX': {}}})
    caps_doc = _read_json(state_dir / 'cap_actions.json', {'updated_date': None, 'events': {}})
    fin_doc = _read_json(state_dir / 'financials.json', {'quarter': None, 'flags': {}})
    val_doc = _read_json(state_dir / 'valuation.json', {'date': None, 'by_stock': {}})
    prev_status = _read_json(state_dir / 'status.json', {})

    prev_twse_day = prices_doc['calendars']['TWSE'][-1] if prices_doc['calendars'].get('TWSE') else None
    prev_tpex_day = prices_doc['calendars']['TPEX'][-1] if prices_doc['calendars'].get('TPEX') else None
    prev_trade_date = min(d for d in (prev_twse_day, prev_tpex_day) if d)

    source_notes = dict(prev_status.get('source_notes') or {})
    frozen_reasons: list[str] = []
    partial_failures: list[str] = []
    active_trade_date = prev_trade_date

    # 1) 抓取上市與上櫃收盤行情（必須兩邊皆成功、同日且無漏抓缺口才寫入，否則原封不動凍結舊日名單！）
    twse_res = tpex_res = None
    try:
        twse_res = fetch_twse_quotes(fetcher=fetcher)
    except Exception as exc:
        frozen_reasons.append('上市收盤行情暫時無法連線')
        source_notes['quotes_twse'] = f'抓取失敗，沿用 {prev_twse_day}（{exc}）'

    _maybe_sleep(fetcher, 0.3)
    try:
        tpex_res = fetch_tpex_quotes(fetcher=fetcher)
    except Exception as exc:
        frozen_reasons.append('上櫃收盤行情暫時無法連線')
        source_notes['quotes_tpex'] = f'抓取失敗，沿用 {prev_tpex_day}（{exc}）'

    quotes_updated = False
    if twse_res and tpex_res:
        twse_day, twse_closes = twse_res
        tpex_day, tpex_closes = tpex_res
        if twse_day != tpex_day:
            frozen_reasons.append(f'上市（{twse_day}）與上櫃（{tpex_day}）行情日尚未同步')
            source_notes['quotes'] = f'日期未同步，暫保留 {prev_trade_date}'
        elif twse_day < prev_trade_date:
            frozen_reasons.append(f'官方回傳舊交易日（{twse_day} < {prev_trade_date}）')
            source_notes['quotes'] = f'官方回傳舊日，維持 {prev_trade_date}'
        elif twse_day == prev_trade_date and twse_day < today_str and not allow_same_date:
            frozen_reasons.append(f'官方尚未發布新交易日行情（上市與上櫃皆仍回傳 {twse_day}）')
            source_notes['quotes'] = f'官方尚未更新，維持 {prev_trade_date}'
        else:
            # 若與前次交易日之間存在中間平日，必須先補齊缺漏交易日（並確認國定假日確實休市）
            backfilled: list[tuple[str, dict[str, float], dict[str, float]]] = []
            gap_ok = True
            if twse_day > prev_trade_date:
                try:
                    backfilled = backfill_missing_quotes(prev_trade_date, twse_day, fetcher=fetcher)
                except Exception as exc:
                    gap_ok = False
                    frozen_reasons.append(f'補抓缺漏交易日失敗（{exc}）')
                    source_notes['quotes'] = f'缺漏日補抓失敗，為避免 120 日振幅失真暫保留 {prev_trade_date}'

            if gap_ok:
                active_trade_date = twse_day
                quotes_updated = True
                days_to_apply = [*backfilled, (twse_day, twse_closes, tpex_closes)]
                for day, day_twse, day_tpex in days_to_apply:
                    for market, market_closes in (('TWSE', day_twse), ('TPEX', day_tpex)):
                        cal = prices_doc['calendars'].setdefault(market, [])
                        if day not in cal:
                            cal.append(day)
                            cal.sort()
                        if len(cal) > 260:
                            cal[:] = cal[-260:]
                        for sid, px in market_closes.items():
                            prices_doc['closes'].setdefault(sid, {})[day] = px
                # 裁切所有超過 260 交易日視窗的舊收盤價，保持檔案體積恆定輕量
                kept_all = set(prices_doc['calendars'].get('TWSE', [])) | set(prices_doc['calendars'].get('TPEX', []))
                for series in prices_doc['closes'].values():
                    for old_d in list(series.keys()):
                        if old_d not in kept_all:
                            series.pop(old_d, None)
                _write_prices(state_dir / 'prices.json.gz', prices_doc)
                if backfilled:
                    filled_days = '、'.join(d for d, _, _ in backfilled)
                    source_notes['quotes'] = f'已補齊缺漏日（{filled_days}）並同步至 {active_trade_date}'
                else:
                    source_notes['quotes'] = f'已同步至 {active_trade_date}'
                source_notes.pop('quotes_twse', None)
                source_notes.pop('quotes_tpex', None)

    # 若今日行情凍結，仍預存「日期晚於凍結行情日（> prev_trade_date）」的新內部人賣股申報；
    # screen.py 只計入 <= trade_date 的紀錄，因此凍結當天 100% 不會換股，
    # 但隔天補齊行情時不會漏掉凍結當天的賣股紅燈！
    if not quotes_updated:
        try:
            _maybe_sleep(fetcher, 0.2)
            ins_res = fetch_insiders(fetcher=fetcher)
            changed_ins = False
            for market, (day, sales) in ins_res.items():
                if not day or day <= prev_trade_date:
                    continue
                raw_dates = set(insiders_doc.setdefault('dates', {}).get(market, []))
                m_sales = insiders_doc.setdefault('sales', {}).setdefault(market, {})
                prev_had_day = day in raw_dates
                prev_day_sales = m_sales.get(day)
                raw_dates.add(day)
                if sales:
                    m_sales[day] = sales
                else:
                    m_sales.pop(day, None)
                if not prev_had_day or prev_day_sales != m_sales.get(day):
                    changed_ins = True
                insiders_doc['dates'][market] = sorted(raw_dates)
            if changed_ins:
                _write_json(state_dir / 'insiders.json', insiders_doc)
        except Exception:
            # 凍結期間預存內部人申報若暫時失敗，維持靜默與原檔不動
            pass

    # 僅在收盤行情完整更新成功時，才同步其餘官方資料來源；
    # 若行情未更新，整份資料快照完整凍結，避免「頁首說沿用舊日，實際名單卻換股」！
    if quotes_updated:
        # 2) 更新公司基本資料與當日發行股數（若本輪有補洞日且個股於最新日停牌，亦補查該補洞日發行股數以對齊收盤日）
        try:
            _maybe_sleep(fetcher, 0.3)
            fresh_companies = fetch_companies(fetcher=fetcher)
            daily_shares, share_errors = fetch_daily_shares_with_status(active_trade_date, fetcher=fetcher)
            backfilled_day_set = {d for d, _, _ in backfilled}
            latest_price_days: dict[str, str | None] = {}
            needed_backfill_shares: set[tuple[str, str]] = set()
            for sid, info in fresh_companies.items():
                valid_days = [
                    d for d, px in prices_doc['closes'].get(sid, {}).items()
                    if px is not None and px > 0
                ]
                last_day = max(valid_days) if valid_days else None
                latest_price_days[sid] = last_day
                if last_day and last_day in backfilled_day_set and last_day != active_trade_date:
                    needed_backfill_shares.add((info['market'], last_day))

            backfill_shares: dict[tuple[str, str], dict[str, int]] = {}
            backfill_share_errors: dict[tuple[str, str], str] = {}
            for mkt, bday in sorted(needed_backfill_shares):
                try:
                    _maybe_sleep(fetcher, 0.2)
                    backfill_shares[(mkt, bday)] = fetch_market_shares_on_date(mkt, bday, fetcher=fetcher)
                except Exception as exc:
                    backfill_share_errors[(mkt, bday)] = str(exc)

            existing = companies_doc.get('companies', {})
            merged_companies = {}
            for sid, info in sorted(fresh_companies.items()):
                market = info['market']
                prev_comp = existing.get(sid, {})
                last_day = latest_price_days.get(sid)
                if last_day == active_trade_date:
                    ref_day = active_trade_date
                    ref_shares = daily_shares.get((market, sid))
                    ref_failed = market in share_errors
                elif last_day and last_day in backfilled_day_set:
                    ref_day = last_day
                    ref_shares = backfill_shares.get((market, last_day), {}).get(sid)
                    ref_failed = (market, last_day) in backfill_share_errors
                else:
                    ref_day = None
                    ref_shares = None
                    ref_failed = False

                if info['is_dr']:
                    shares = ref_shares if (ref_day and ref_shares) else prev_comp.get('shares')
                    shares_date = ref_day if (ref_day and ref_shares) else prev_comp.get('shares_date', active_trade_date)
                elif ref_day:
                    if ref_shares:
                        shares = ref_shares
                        shares_date = ref_day
                    elif ref_failed and prev_comp.get('shares'):
                        # 官方外資持股統計表（發行股數）抓失敗時，絕不悄悄改用 base_shares 導致市值跳動
                        shares = prev_comp.get('shares')
                        shares_date = prev_comp.get('shares_date', prev_trade_date)
                    else:
                        shares = prev_comp.get('shares') if ref_failed else info['base_shares']
                        if shares is None:
                            shares = info['base_shares']
                        shares_date = prev_comp.get('shares_date', prev_trade_date) if ref_failed else ref_day
                else:
                    shares = prev_comp.get('shares') or info['base_shares']
                    shares_date = prev_comp.get('shares_date', active_trade_date)
                merged_companies[sid] = {
                    'name': info['name'],
                    'market': market,
                    'industry': info['industry'],
                    'is_dr': info['is_dr'],
                    'is_finance': info['is_finance'],
                    'listed_date': info['listed_date'],
                    'shares': shares,
                    'shares_date': shares_date,
                }
            companies_doc = {'updated_date': active_trade_date, 'companies': merged_companies}
            _write_json(state_dir / 'companies.json', companies_doc)
            all_share_err_labels: list[str] = []
            all_share_err_details: list[str] = []
            for m, err in share_errors.items():
                all_share_err_labels.append('上市當日' if m == 'TWSE' else '上櫃當日')
                all_share_err_details.append(f'{m}: {err}')
            for (m, bday), err in sorted(backfill_share_errors.items()):
                mkt_label = '上市' if m == 'TWSE' else '上櫃'
                all_share_err_labels.append(f'{mkt_label}補洞日 {bday} ')
                all_share_err_details.append(f'{m}({bday}): {err}')
            if all_share_err_labels:
                failed_mkts = '、'.join(all_share_err_labels)
                err_detail = '；'.join(all_share_err_details)
                source_notes['companies'] = f'已同步 {len(merged_companies)} 家（{active_trade_date}），但{failed_mkts}發行股數沿用前期（{err_detail}）'
                partial_failures.append(f'{failed_mkts}發行股數（沿用前期，未更動既定股數）')
            else:
                source_notes['companies'] = f'已同步 {len(merged_companies)} 家（{active_trade_date}）'
        except Exception as exc:
            prev_c_date = companies_doc.get('updated_date') or prev_trade_date
            source_notes['companies'] = f'沿用 {prev_c_date}（本次抓取失敗：{exc}）'
            partial_failures.append(f'公司基本資料與股數（沿用 {prev_c_date}）')

        # 3) 更新集保 1-5 大戶持股（每週公布；保留近 2 週＋個股最近一期補缺以對齊主儀表板）
        try:
            _maybe_sleep(fetcher, 0.3)
            tdcc_day, tdcc_rows = fetch_tdcc(fetcher=fetcher)
            by_week = tdcc_doc.setdefault('by_week', {})
            prev_latest = dict(tdcc_doc.get('latest_by_stock') or {})
            for old_wk in sorted(by_week.keys()):
                for sid, vals in by_week[old_wk].items():
                    prev_latest[sid] = [old_wk, vals[0], vals[1]]
            by_week[tdcc_day] = tdcc_rows
            for sid, vals in tdcc_rows.items():
                prev_latest[sid] = [tdcc_day, vals[0], vals[1]]
            weeks = sorted(by_week.keys())[-2:]
            kept_by_week = {wk: by_week[wk] for wk in weeks}
            in_kept = {sid for wk_map in kept_by_week.values() for sid in wk_map}
            carry_tdcc = {sid: rec for sid, rec in prev_latest.items() if sid not in in_kept}
            tdcc_doc = {'weeks': weeks, 'by_week': kept_by_week}
            if carry_tdcc:
                tdcc_doc['latest_by_stock'] = carry_tdcc
            _write_json(state_dir / 'tdcc.json', tdcc_doc)
            source_notes['tdcc'] = f'已同步至 {weeks[-1]}'
        except Exception as exc:
            last_wk = tdcc_doc['weeks'][-1] if tdcc_doc.get('weeks') else '無'
            source_notes['tdcc'] = f'沿用 {last_wk}（本次未取得：{exc}）'
            partial_failures.append(f'集保 1-5 大戶資料（沿用 {last_wk}）')

        # 4) 更新董監持股與質押（每月公布，採同月月底交易日之官方發行股數作為分母）
        try:
            _maybe_sleep(fetcher, 0.3)
            dir_ym, dir_rows = fetch_directors(prices_doc['calendars'], active_trade_date, fetcher=fetcher)
            if dir_ym and dir_rows:
                by_month = director_doc.setdefault('by_month', {})
                prev_dir_latest = dict(director_doc.get('latest_by_stock') or {})
                for old_m in sorted(by_month.keys()):
                    for sid, vals in by_month[old_m].items():
                        prev_dir_latest[sid] = [old_m, vals[0], vals[1]]
                by_month[dir_ym] = dir_rows
                for sid, vals in dir_rows.items():
                    prev_dir_latest[sid] = [dir_ym, vals[0], vals[1]]
                months = sorted(by_month.keys())[-2:]
                kept_by_month = {m: by_month[m] for m in months}
                in_kept_m = {sid for m_map in kept_by_month.values() for sid in m_map}
                carry_dir = {sid: rec for sid, rec in prev_dir_latest.items() if sid not in in_kept_m}
                director_doc = {'months': months, 'by_month': kept_by_month}
                if carry_dir:
                    director_doc['latest_by_stock'] = carry_dir
                _write_json(state_dir / 'director.json', director_doc)
                source_notes['director'] = f'已同步至 {months[-1]}'
        except Exception as exc:
            last_m = director_doc['months'][-1] if director_doc.get('months') else '無'
            source_notes['director'] = f'沿用 {last_m}（本次未取得：{exc}）'
            partial_failures.append(f'董監持股與質押（沿用 {last_m}）')

        # 5) 更新內部人申報賣股（每日；嚴格保留近 30 個日曆日內申報，含凍結期間預存之申報日）
        try:
            _maybe_sleep(fetcher, 0.3)
            ins_res = fetch_insiders(fetcher=fetcher)
            insider_cutoff = (
                dt.date.fromisoformat(active_trade_date)
                - dt.timedelta(days=lite_screen.THRESHOLDS['insider_lookback_days'] - 1)
            ).isoformat()
            for market, (day, sales) in ins_res.items():
                raw_dates = set(insiders_doc.setdefault('dates', {}).get(market, []))
                m_sales = insiders_doc.setdefault('sales', {}).setdefault(market, {})
                if day:
                    raw_dates.add(day)
                    if sales:
                        m_sales[day] = sales
                    else:
                        m_sales.pop(day, None)
                dates = sorted(d for d in raw_dates if d >= insider_cutoff)
                insiders_doc['dates'][market] = dates
                allowed_days = set(dates)
                insiders_doc['sales'][market] = {d: v for d, v in m_sales.items() if d in allowed_days}
            _write_json(state_dir / 'insiders.json', insiders_doc)
            source_notes['insiders'] = f'已同步至 {active_trade_date}'
        except Exception as exc:
            source_notes['insiders'] = f'沿用舊紀錄（本次未取得：{exc}）'
            partial_failures.append('內部人賣股申報（沿用舊紀錄）')

        # 6) 更新近 35 天公司行動（減資／面額變更／大額除權）
        try:
            _maybe_sleep(fetcher, 0.3)
            recent_caps = fetch_recent_cap_actions(active_trade_date, fetcher=fetcher)
            oldest_kept = min(
                (cal[0] for cal in prices_doc['calendars'].values() if cal),
                default='2000-01-01',
            )
            events = caps_doc.get('events', {})
            for sid, ev_list in recent_caps.items():
                cur = events.setdefault(sid, [])
                for ev in ev_list:
                    if ev not in cur:
                        cur.append(ev)
            cleaned = {}
            for sid, ev_list in sorted(events.items()):
                kept = sorted(ev for ev in ev_list if oldest_kept <= ev[0] <= active_trade_date)
                if kept:
                    cleaned[sid] = kept
            caps_doc = {'updated_date': active_trade_date, 'events': cleaned}
            _write_json(state_dir / 'cap_actions.json', caps_doc)
            source_notes['cap_actions'] = f'已同步至 {active_trade_date}'
        except Exception as exc:
            source_notes['cap_actions'] = f'沿用舊紀錄（本次未取得：{exc}）'
            partial_failures.append('減資／除權等公司行動（沿用舊紀錄）')

        # 7) 更新官方估值（顯示參考用，嚴格要求上市櫃同日且與行情日一致）
        try:
            _maybe_sleep(fetcher, 0.3)
            val_day, val_rows = fetch_valuation(expected_date=active_trade_date, fetcher=fetcher)
            if val_rows:
                val_doc = {'date': val_day, 'by_stock': val_rows}
                _write_json(state_dir / 'valuation.json', val_doc)
                source_notes['valuation'] = f'已同步至 {val_doc["date"]}'
            else:
                raise ValueError('官方估值回傳空資料')
        except Exception as exc:
            prev_v_date = val_doc.get('date') or prev_trade_date
            source_notes['valuation'] = f'沿用 {prev_v_date}（本次未取得：{exc}）'
            partial_failures.append(f'官方估值 PBR／殖利率（沿用 {prev_v_date}）')

    source_notes['financials'] = f'維持季報 {fin_doc.get("quarter")}（每季更新）'

    if not quotes_updated:
        degraded = True
        level = 'frozen'
        title = '提醒：今日未取得最新官方行情，目前完整沿用上一交易日名單'
        message = (
            f'今日自動抓取未取得最新完整收盤行情（{"；".join(frozen_reasons)}），'
            f'已自動保留上一交易日 {prev_trade_date} 的完整名單（未變動任何持股）。'
        )
    elif partial_failures:
        degraded = True
        level = 'partial'
        title = '提醒：今日收盤行情已更新，但部分官方資料暫時沿用前期'
        message = (
            f'收盤行情已更新至 {active_trade_date}，但本次有部分官方來源暫時無法取得、已沿用前期資料：'
            f'{"、".join(partial_failures)}。'
        )
    else:
        degraded = False
        level = 'none'
        title = ''
        message = ''

    status_doc = {
        'degraded': degraded,
        'level': level,
        'title': title,
        'message': message,
        'last_attempt_at': attempt_ts,
        'last_success_at': attempt_ts if quotes_updated else prev_status.get('last_success_at'),
        'source_notes': source_notes,
    }
    _write_json(state_dir / 'status.json', status_doc)

    payload = lite_screen.compute_watchlist(state_dir)
    lite_screen.write_outputs(output_dir, payload)
    return payload


def main():
    parser = argparse.ArgumentParser(description='輕量網頁版每日收盤後自動更新程式')
    parser.add_argument('--recompute-only', action='store_true', help='不連網，僅依現有輕量狀態檔重算名單')
    parser.add_argument('--allow-same-date', action='store_true', help='盤中手動補同步用：允許以最近交易日重抓輔助來源')
    parser.add_argument('--state-dir', type=Path, default=None, help='自訂狀態檔目錄（測試用）')
    parser.add_argument('--output-dir', type=Path, default=None, help='自訂輸出目錄（測試用）')
    args = parser.parse_args()

    payload = run_update(
        site_dir=SITE_DIR,
        state_dir=args.state_dir,
        output_dir=args.output_dir,
        recompute_only=args.recompute_only,
        allow_same_date=args.allow_same_date,
    )
    meta = payload['meta']
    st = meta['update_status']
    level = st.get('level')
    flag = (
        '【凍結沿用舊日】' if level == 'frozen'
        else '【部分來源沿用前期】' if level == 'partial'
        else '【正常】'
    )
    print(f"{flag} 資料日 {meta['data_date']}｜符合 {meta['passed_count']} 家｜集保 {meta['tdcc_date']}｜財報 {meta['fin_quarter']}")
    if st['message']:
        print('提示：', st['message'])


if __name__ == '__main__':
    main()
