(() => {
  'use strict';

  const state = {
    data: window.WATCHLIST_DATA || null,
    query: '',
    sortKey: 'stock_id',
    sortDir: 'asc',
    expandedId: null,
  };

  const $ = (sel) => document.querySelector(sel);

  function esc(val) {
    return String(val ?? '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;');
  }

  function fmtNum(val, digits = 2, suffix = '') {
    if (val == null || Number.isNaN(Number(val))) return '—';
    const num = Number(val);
    return num.toLocaleString('zh-TW', {
      minimumFractionDigits: 0,
      maximumFractionDigits: digits,
    }) + suffix;
  }

  function fmtInt(val) {
    if (val == null || Number.isNaN(Number(val))) return '—';
    return Number(val).toLocaleString('zh-TW');
  }

  function fmtMonth(ym) {
    if (!ym || !/^\d{6}$/.test(ym)) return ym || '—';
    return `${ym.slice(0, 4)} 年 ${Number(ym.slice(4))} 月`;
  }

  function fmtTimestamp(iso) {
    if (!iso) return '—';
    return iso.replace('T', ' ').replace('+08:00', '（台灣時間）');
  }

  function initFontSize() {
    const saved = localStorage.getItem('lite_font_size') || 'normal';
    applyFont(saved);
    document.querySelectorAll('[data-font]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const size = btn.dataset.font;
        applyFont(size);
        try { localStorage.setItem('lite_font_size', size); } catch (_) {}
      });
    });
  }

  function applyFont(size) {
    document.documentElement.dataset.font = size;
    document.querySelectorAll('[data-font]').forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.font === size));
    });
  }

  function filteredAndSorted() {
    const stocks = state.data?.stocks || [];
    const tokens = state.query
      .trim()
      .toLowerCase()
      .split(/[\s,，、]+/)
      .filter(Boolean);

    const matched = !tokens.length
      ? stocks.slice()
      : stocks.filter((s) => {
          const hay = `${s.stock_id} ${s.name} ${s.industry} ${s.market_label}`.toLowerCase();
          return tokens.some((tk) => hay.includes(tk));
        });

    const key = state.sortKey;
    const mult = state.sortDir === 'desc' ? -1 : 1;
    matched.sort((a, b) => {
      const va = a[key];
      const vb = b[key];
      if (va == null && vb == null) return a.stock_id.localeCompare(b.stock_id);
      if (va == null) return 1;
      if (vb == null) return -1;
      if (typeof va === 'number' && typeof vb === 'number') {
        if (va !== vb) return (va - vb) * mult;
        return a.stock_id.localeCompare(b.stock_id);
      }
      return String(va).localeCompare(String(vb), 'zh-Hant') * mult;
    });
    return matched;
  }

  function renderHeader() {
    const meta = state.data.meta;
    const rules = state.data.rules;

    $('#page-title').textContent = meta.title || '大戶集中＋低檔盤整名單';
    $('#meta-count').textContent = `共 ${fmtInt(meta.passed_count)} 家`;
    $('#meta-date').textContent = `收盤行情：${meta.data_date || '—'}`;
    $('#meta-tdcc').textContent = `集保大戶：${meta.tdcc_date || '—'}`;
    $('#meta-director').textContent = `董監質押：${fmtMonth(meta.director_month)}`;
    $('#meta-fin').textContent = `財報紅燈：${meta.fin_quarter || '—'}`;

    const up = meta.update_status || {};
    const banner = $('#degraded-banner');
    if (up.degraded) {
      banner.hidden = false;
      const defaultTitle = up.level === 'partial'
        ? '提醒：今日收盤行情已更新，但部分官方資料暫時沿用前期'
        : '提醒：今日未取得最新官方行情，目前完整沿用上一交易日名單';
      const titleEl = $('#degraded-title');
      if (titleEl) titleEl.textContent = up.title || defaultTitle;
      $('#degraded-message').textContent = up.message || `已保留上一交易日（${meta.data_date}）結果。`;
    } else {
      banner.hidden = true;
    }

    $('#rules-grid').innerHTML = (rules.summary || [])
      .map(
        (r) => `<div class="rule-chip">
          <span class="rule-name">${esc(r.name)}</span>
          <span class="rule-val">${esc(r.threshold)}</span>
        </div>`
      )
      .join('');

    const summaryList = (rules.summary || [])
      .map((r) => `<li><strong>${esc(r.name)}（${esc(r.threshold)}）</strong>：${esc(r.plain)}</li>`)
      .join('');
    const caveatList = (rules.caveats || [])
      .map((c) => `<li>${esc(c)}</li>`)
      .join('');
    const srcNotes = Object.entries(up.source_notes || {})
      .map(([k, v]) => `<li><code>${esc(k)}</code>：${esc(v)}</li>`)
      .join('');

    $('#rules-more-body').innerHTML = `
      <p><strong>本期範圍：</strong>全市場上市櫃共 ${fmtInt(meta.total_universe)} 家，其中總市值 ≥ 300 億元共 ${fmtInt(meta.large_cap_count)} 家；同時符合大戶集中與低檔盤整但因踩中紅燈被排除者共 ${fmtInt(meta.red_excluded_count)} 家，最終保留 <strong>${fmtInt(meta.passed_count)} 家</strong>。</p>
      <p><strong>四項條件白話說明：</strong></p>
      <ul>${summaryList}</ul>
      <p><strong>注意事項與限制：</strong></p>
      <ul>${caveatList}</ul>
      ${srcNotes ? `<p><strong>各資料來源最近同步狀態：</strong></p><ul>${srcNotes}</ul>` : ''}
    `;

    $('#footer-sync').textContent =
      `最近自動檢查：${fmtTimestamp(up.last_attempt_at || meta.generated_at)}` +
      (up.last_success_at ? `｜最近成功同步行情：${fmtTimestamp(up.last_success_at)}` : '');
  }

  function detailBlockHtml(s) {
    const mopsUrl = `https://mops.twse.com.tw/mops/web/t146sb05?encodeURIComponent=1&step=1&firstin=1&off=1&co_id=${encodeURIComponent(s.stock_id)}`;
    const goodinfoUrl = `https://tw.stock.yahoo.com/quote/${encodeURIComponent(s.stock_id)}.${s.market === 'TPEX' ? 'TWO' : 'TW'}`;
    return `
      <div class="detail-grid">
        <div><span>收盤日：</span>${esc(s.price_date || '—')}</div>
        <div><span>120 日最低／最高：</span>${fmtNum(s.low_120d, 2, ' 元')} ／ ${fmtNum(s.high_120d, 2, ' 元')}</div>
        <div><span>離 250 日高點回檔：</span>${fmtNum(s.drawdown_250d_pct, 2, '%')}</div>
        <div><span>董監持股：</span>${fmtNum(s.director_pct, 2, '%')}</div>
        <div><span>本益比：</span>${fmtNum(s.pe, 2, ' 倍')}</div>
        <div><span>發行股數：</span>${fmtInt(s.issued_shares)} 股</div>
      </div>
      <div class="detail-links">
        <a href="${mopsUrl}" target="_blank" rel="noopener noreferrer">到公開資訊觀測站查公告 ↗</a>
        <a href="${goodinfoUrl}" target="_blank" rel="noopener noreferrer">到 Yahoo 股市看即時行情 ↗</a>
      </div>
    `;
  }

  function staleTag(s, dataDate) {
    if (!s.price_date || s.price_date === dataDate) return '';
    return `<span class="stale-tag">（${esc(s.price_date)} 收盤）</span>`;
  }

  const SORT_COL_META = {
    stock_id: { label: '代號', asc: '由小到大', desc: '由大到小' },
    price: { label: '收盤價', asc: '由低到高', desc: '由高到低' },
    mcap_yi: { label: '總市值', asc: '由小到大', desc: '由大到小' },
    large1000_pct: { label: '逾千張大戶', asc: '由低到高', desc: '由高到低' },
    range_120d_pct: { label: '120 日振幅', asc: '由低到高', desc: '由高到低' },
    rally_120d_pct: { label: '離低點漲幅', asc: '由低到高', desc: '由高到低' },
    pbr: { label: 'PBR', asc: '由低到高', desc: '由高到低' },
    yield_pct: { label: '官方殖利率', asc: '由低到高', desc: '由高到低' },
    pledge_pct: { label: '董監質押', asc: '由低到高', desc: '由高到低' },
  };

  function syncSortSelect() {
    const sel = $('#sort-select');
    if (!sel) return;
    sel.querySelectorAll('option[data-dynamic="1"]').forEach((opt) => opt.remove());
    const optVal = `${state.sortKey}:${state.sortDir}`;
    if ([...sel.options].some((o) => o.value === optVal)) {
      sel.value = optVal;
      return;
    }
    const meta = SORT_COL_META[state.sortKey] || { label: state.sortKey, asc: '由小到大', desc: '由大到小' };
    const dirLabel = state.sortDir === 'desc' ? meta.desc : meta.asc;
    const dyn = document.createElement('option');
    dyn.value = optVal;
    dyn.dataset.dynamic = '1';
    dyn.textContent = `${meta.label}（${dirLabel}）`;
    sel.appendChild(dyn);
    sel.value = optVal;
  }

  function renderList() {
    syncSortSelect();
    const meta = state.data.meta;
    const list = filteredAndSorted();
    const total = (state.data.stocks || []).length;

    $('#list-status').textContent = state.query.trim()
      ? `搜尋「${state.query.trim()}」找到 ${list.length} 家（全部 ${total} 家）；點選任一家可展開核對細節與官方連結。`
      : `顯示全部 ${list.length} 家；點選任一家可展開核對細節與官方連結。`;

    const empty = $('#empty-msg');
    empty.hidden = list.length > 0;

    // 桌機表頭排序箭頭
    document.querySelectorAll('[data-sort-col]').forEach((btn) => {
      const col = btn.dataset.sortCol;
      const th = btn.closest('th');
      if (col === state.sortKey) {
        th.setAttribute('aria-sort', state.sortDir === 'asc' ? 'ascending' : 'descending');
      } else {
        th.removeAttribute('aria-sort');
      }
      const arrow = col === state.sortKey ? (state.sortDir === 'asc' ? ' ↑' : ' ↓') : '';
      const existing = btn.querySelector('.sort-arrow');
      if (existing) existing.remove();
      if (arrow) {
        const sp = document.createElement('span');
        sp.className = 'sort-arrow';
        sp.textContent = arrow;
        btn.appendChild(sp);
      }
    });

    // 桌機表格
    const tbody = $('#table-body');
    const rowsHtml = [];
    for (const s of list) {
      const expanded = state.expandedId === s.stock_id;
      const stale = staleTag(s, meta.data_date);
      rowsHtml.push(`
        <tr class="stock-row" data-stock-id="${esc(s.stock_id)}" aria-expanded="${expanded}" tabindex="0">
          <td>
            <span class="stock-id">${esc(s.stock_id)}</span><span class="stock-name">${esc(s.name)}</span>
            <span class="stock-sub">${esc(s.market_label)} · ${esc(s.industry)}</span>
          </td>
          <td class="num">${fmtNum(s.price, 2)}${stale}</td>
          <td class="num">${fmtNum(s.mcap_yi, 1)}${stale}</td>
          <td class="num">${fmtNum(s.large1000_pct, 2)}</td>
          <td class="num">${fmtNum(s.range_120d_pct, 2)}</td>
          <td class="num">${fmtNum(s.rally_120d_pct, 2)}</td>
          <td class="num">${fmtNum(s.pbr, 2)}</td>
          <td class="num">${fmtNum(s.yield_pct, 2)}</td>
          <td class="num">${fmtNum(s.pledge_pct, 2)}</td>
        </tr>
      `);
      if (expanded) {
        rowsHtml.push(`<tr class="detail-row"><td colspan="9">${detailBlockHtml(s)}</td></tr>`);
      }
    }
    tbody.innerHTML = rowsHtml.join('');

    // 手機卡片
    const cardList = $('#card-list');
    cardList.innerHTML = list
      .map((s) => {
        const stale = staleTag(s, meta.data_date);
        return `
        <article class="stock-card" data-card-id="${esc(s.stock_id)}">
          <div class="card-head">
            <div>
              <div class="card-title"><span class="stock-id">${esc(s.stock_id)}</span>${esc(s.name)}</div>
              <span class="stock-sub">${esc(s.market_label)} · ${esc(s.industry)}</span>
            </div>
            <div class="card-price">${fmtNum(s.price, 2, ' 元')}${stale}</div>
          </div>
          <div class="card-metrics">
            <div class="metric-item"><span class="k">總市值</span><span class="v">${fmtNum(s.mcap_yi, 1, ' 億')}</span></div>
            <div class="metric-item"><span class="k">逾千張大戶</span><span class="v">${fmtNum(s.large1000_pct, 2, '%')}</span></div>
            <div class="metric-item"><span class="k">120日振幅</span><span class="v">${fmtNum(s.range_120d_pct, 2, '%')}</span></div>
            <div class="metric-item"><span class="k">離低點漲幅</span><span class="v">${fmtNum(s.rally_120d_pct, 2, '%')}</span></div>
            <div class="metric-item"><span class="k">PBR</span><span class="v">${fmtNum(s.pbr, 2, ' 倍')}</span></div>
            <div class="metric-item"><span class="k">官方殖利率</span><span class="v">${fmtNum(s.yield_pct, 2, '%')}</span></div>
            <div class="metric-item"><span class="k">董監質押</span><span class="v">${fmtNum(s.pledge_pct, 2, '%')}</span></div>
          </div>
          <details class="card-details">
            <summary>展開核對細節與官方公告連結</summary>
            <div class="card-details-body">${detailBlockHtml(s)}</div>
          </details>
        </article>`;
      })
      .join('');
  }

  function bindEvents() {
    $('#search-input').addEventListener('input', (e) => {
      state.query = e.target.value;
      renderList();
    });

    $('#sort-select').addEventListener('change', (e) => {
      const [key, dir] = e.target.value.split(':');
      state.sortKey = key;
      state.sortDir = dir;
      renderList();
    });

    document.querySelectorAll('[data-sort-col]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const col = btn.dataset.sortCol;
        if (state.sortKey === col) {
          state.sortDir = state.sortDir === 'asc' ? 'desc' : 'asc';
        } else {
          state.sortKey = col;
          state.sortDir = ['mcap_yi', 'large1000_pct', 'yield_pct', 'price'].includes(col) ? 'desc' : 'asc';
        }
        renderList();
      });
    });

    $('#table-body').addEventListener('click', (e) => {
      const row = e.target.closest('tr.stock-row');
      if (!row) return;
      const id = row.dataset.stockId;
      state.expandedId = state.expandedId === id ? null : id;
      renderList();
    });

    $('#table-body').addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const row = e.target.closest('tr.stock-row');
      if (!row) return;
      e.preventDefault();
      const id = row.dataset.stockId;
      state.expandedId = state.expandedId === id ? null : id;
      renderList();
    });

    $('#print-btn').addEventListener('click', () => window.print());
  }

  async function tryFreshJson() {
    if (window.location.protocol === 'file:') return;
    try {
      const res = await fetch(`data/watchlist.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!res.ok) return;
      const fresh = await res.json();
      if (fresh && fresh.meta && Array.isArray(fresh.stocks)) {
        state.data = fresh;
        renderHeader();
        renderList();
      }
    } catch (_) {
      // 保留 watchlist.js 已載入的資料
    }
  }

  function boot() {
    initFontSize();
    bindEvents();
    if (state.data && state.data.meta) {
      renderHeader();
      renderList();
    } else {
      $('#list-status').textContent = '找不到名單資料檔（data/watchlist.js 或 data/watchlist.json）。';
    }
    tryFreshJson();
  }

  boot();
})();
