/* 库存行锁演练台前端逻辑（原生 JS，无构建依赖）。
 *
 * 关键交互模型：
 * - 每 1.2s 轮询 /api/state 刷新库存、事务、锁队列、事件日志；
 * - “诊断建议”是一份快照（fingerprint = 环内 [等待者, 行, 持锁者] 三元组）；
 *   快照打开期间页面其他事务仍可操作，卡片上用实时轮询结果标注关系是否仍有效；
 * - 点“确认回滚建议”时把快照指纹交给服务端做权威复核，
 *   若环内关系已变化（409 cycle_changed）则提示重新诊断，且服务端不改动任何状态。
 */
(function () {
  'use strict';

  const POLL_MS = 1200;

  const state = { data: null };
  const drafts = {};                 // 表单草稿，重渲染时保留
  let diagnosisSnap = null;          // { capturedAt, cycles: [], stale:false, serverMessage:'' }
  let staleBanner = '';
  let logStickBottom = true;
  let toastTimer = null;

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  function toast(message, kind) {
    const el = $('#toast');
    el.textContent = message;
    el.className = 'toast show' + (kind ? ' toast-' + kind : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = 'toast'; }, 4200);
  }

  async function apiPost(path, body) {
    let resp;
    try {
      resp = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (e) {
      toast('网络请求失败：' + e, 'error');
      return null;
    }
    let json = null;
    try { json = await resp.json(); } catch (e) { /* ignore */ }
    if (!resp.ok || !json || json.ok === false) {
      const msg = (json && json.error && json.error.message) ||
                  (json && json.message) || ('请求失败（HTTP ' + resp.status + '）');
      if (json && json.code === 'cycle_changed') {
        // 诊断过期：由 confirmCycle 专门处理，这里不弹通用 toast
        return json;
      }
      toast(msg, 'error');
      return json || { ok: false, error: { message: msg } };
    }
    return json;
  }

  async function refresh() {
    let resp;
    try {
      resp = await fetch('/api/state');
      state.data = await resp.json();
    } catch (e) {
      setPollStatus(false);
      return;
    }
    if (!state.data.ok) { setPollStatus(false); return; }
    setPollStatus(true);
    render();
  }

  function setPollStatus(ok) {
    const el = $('#poll-status');
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    const ss = String(now.getSeconds()).padStart(2, '0');
    el.innerHTML = '<span class="poll-dot' + (ok ? '' : ' off') + '"></span>' +
      (ok ? '实时同步中 ' + hh + ':' + mm + ':' + ss : '连接中断，重试中…');
  }

  // ---------------------------------------------------------------- rendering

  function render() {
    const s = state.data.state;
    renderTopBar(s);
    renderInventory(s);
    renderTransactions(s);
    renderDiagnosis(s);
    renderLog(s);
  }

  function renderTopBar(s) {
    $('#open-count').textContent = s.open_count + '/' + s.max_transactions;
    $('#btn-open-tx').disabled = s.open_count >= s.max_transactions;
    $('#tx-slot-hint').textContent =
      '（进行中 ' + s.open_count + ' / ' + s.max_transactions + '；已结束事务保留在下方记录）';
  }

  function renderInventory(s) {
    const body = $('#inventory-body');
    const focus = captureFocus();
    body.innerHTML = s.rows.map((r) => {
      const owner = r.lock_owner;
      let lockCell;
      if (owner) {
        lockCell = '<span class="badge badge-lock">🔒 写锁 ' + esc(owner) + '</span>';
      } else {
        lockCell = '<span class="badge badge-free">空闲</span>';
      }
      const q = r.queue;
      let queueCell;
      if (!q.length) {
        queueCell = '<span class="queue-empty">—</span>';
      } else {
        queueCell = '<div class="queue-chips">' + q.map((item, i) =>
          '<span class="badge badge-tx">' + esc(item.tx_id) + '</span>' +
          (i < q.length - 1 ? '<span class="q-arrow">→</span>' : '') +
          '<span class="q-pos">#' + (i + 1) + '</span>').join('') +
          '<span class="q-arrow" style="margin-left:4px">…</span></div>';
      }
      return '<tr class="' + (owner ? 'row-locked' : '') + '">' +
        '<td><span class="row-id">' + esc(r.row_id) + '</span></td>' +
        '<td>' + esc(r.name) + '<span class="sku">' + esc(r.sku) + '</span></td>' +
        '<td class="num"><span class="stock-num">' + r.committed + '</span></td>' +
        '<td>' + lockCell + '</td>' +
        '<td>' + queueCell + '</td>' +
        '</tr>';
    }).join('');
    restoreFocus(focus);
  }

  function txStatusPill(tx) {
    const map = {
      active: ['status-active', '进行中'],
      waiting: ['status-waiting', '等待行锁'],
      committed: ['status-committed', '已提交'],
      rolled_back: ['status-rolled_back', '已回滚'],
    };
    const [cls, text] = map[tx.status] || ['status-muted', tx.status];
    return '<span class="status-pill ' + cls + '">' + text + '</span>';
  }

  function renderTransactions(s) {
    const grid = $('#tx-grid');
    const focus = captureFocus();
    const openTxs = s.transactions.filter((t) => t.status === 'active' || t.status === 'waiting');
    const closedTxs = s.transactions.filter((t) => t.status === 'committed' || t.status === 'rolled_back');

    let html = openTxs.map((t) => renderTxCard(t, s)).join('');
    // 空槽位（最多 4 张卡）
    for (let i = openTxs.length; i < s.max_transactions; i++) {
      html += '<div class="tx-card slot-empty">' +
        '<div style="font-size:1.6rem">＋</div>' +
        '<div>空事务槽位 ' + (i + 1) + ' / ' + s.max_transactions + '</div>' +
        '<button type="button" class="btn btn-primary" data-act="open-slot" style="margin-top:4px">开启新事务</button>' +
        '</div>';
    }
    grid.innerHTML = html;

    const closedEl = $('#closed-list');
    if (closedTxs.length) {
      closedEl.hidden = false;
      closedEl.innerHTML = closedTxs.slice().reverse().map((t) => {
        const label = t.status === 'committed' ? '提交' : '回滚';
        const cls = t.status === 'committed' ? 'badge-green' : 'badge-red';
        const changes = t.changes.length ? '改动 ' + t.changed_rows + ' 行（' +
          t.changes.map((c) => c.row_id + ' ' + (c.delta > 0 ? '+' : '') + c.delta).join('，') + '）'
          : '无改动';
        return '<div class="closed-row">' +
          '<span class="tx-id">' + esc(t.id) + '</span>' +
          '<span class="badge ' + cls + '">' + label + ' · ' + esc(t.closed_wall || '') + '</span>' +
          '<span>' + esc(changes) + '</span>' +
          (t.holds && t.holds.length ? '<span class="badge badge-muted">持锁 ' + t.holds.join(',') + '</span>' : '') +
          '</div>';
      }).join('');
    } else {
      closedEl.hidden = true;
      closedEl.innerHTML = '';
    }
    restoreFocus(focus);
  }

  function renderTxCard(t, s) {
    const waiting = t.status === 'waiting';
    const closed = false; // openTxs only
    const cardCls = 'tx-card ' + (waiting ? 'is-waiting' : 'is-active');

    const holdsHtml = t.holds.length
      ? '<div class="hold-chips">' + t.holds.map((r) =>
          '<span class="badge badge-lock">🔒 ' + esc(r) + '</span>').join('') + '</div>'
      : '<div class="hold-chips"><span class="queue-empty">未持有行锁</span></div>';

    const changesHtml = t.changes.length ? (
      '<div>' +
      '<div class="tx-section-label">本事务私有改动（其他事务不可见）</div>' +
      '<table class="change-table"><thead><tr><th>行</th><th>调整</th><th class="num">已提交</th><th class="num">本事务视图</th></tr></thead>' +
      '<tbody>' + t.changes.map((c) =>
        '<tr><td><span class="row-id">' + esc(c.row_id) + '</span> ' + esc(c.name) + '</td>' +
        '<td class="' + (c.delta >= 0 ? 'delta-pos' : 'delta-neg') + '">' + (c.delta > 0 ? '+' : '') + c.delta + '</td>' +
        '<td class="num">' + c.committed_value + '</td>' +
        '<td class="num private-val">' + c.private_value + '</td></tr>').join('') +
      '</tbody></table></div>'
    ) : '<div class="tx-section-label">尚无已生效改动</div>';

    let bodyExtra = '';
    if (waiting && t.pending) {
      const p = t.pending;
      bodyExtra = '<div class="wait-box">' +
        '<div>⏳ 修改 <strong>' + esc(p.row_id) + '（' + esc(p.name) + '）' +
        (p.delta > 0 ? ' +' : ' ') + p.delta + '</strong> 的请求正在排队：</div>' +
        '<div class="wait-chain">' + esc(t.id) + ' ──等 ' + esc(p.row_id) + '──▶ 持锁者 ' + esc(p.holder) +
        '（队列第 ' + p.position + ' / ' + p.queue_length + ' 位）</div>' +
        '<div style="margin-top:4px">等锁期间该事务只能<strong>回滚</strong>；锁按 FIFO 在释放后依次授予。</div>' +
        '</div>';
    }

    // 修改表单（仅 active 可用）
    const draftRow = drafts[t.id + '::row'] || s.rows[0].row_id;
    const draftDelta = drafts[t.id + '::delta'] != null ? drafts[t.id + '::delta'] : '';
    const options = s.rows.map((r) => {
      let label = r.row_id + ' ' + r.name + '（已提交 ' + r.committed + '）';
      if (r.lock_owner && r.lock_owner !== t.id) {
        label += ' 🔒' + r.lock_owner + ' 持有';
        if (r.queue.length) label += '，队列' + r.queue.length + '人';
      } else if (r.lock_owner === t.id) {
        label += ' 🔒本事务持有';
      }
      return '<option value="' + esc(r.row_id) + '"' + (r.row_id === draftRow ? ' selected' : '') + '>' + esc(label) + '</option>';
    }).join('');

    const formHtml = waiting ? '' : (
      '<form class="modify-form" data-tx="' + esc(t.id) + '">' +
        '<div class="modify-row">' +
          '<select name="row_id" data-focus-key="' + esc(t.id) + ':row" aria-label="选择库存行">' + options + '</select>' +
          '<input name="delta" type="number" step="1" placeholder="调整量 ±" value="' + esc(draftDelta) +
                 '" data-focus-key="' + esc(t.id) + ':delta" inputmode="numeric" aria-label="库存调整量">' +
        '</div>' +
        '<div class="quick-deltas">' +
          [-10, -1, 1, 10].map((d) =>
            '<button type="button" data-quick="' + d + '" data-tx="' + esc(t.id) + '">' + (d > 0 ? '+' : '') + d + '</button>').join('') +
        '</div>' +
        '<button type="submit" class="btn btn-primary" style="padding:9px 10px">修改库存并申请行锁</button>' +
      '</form>'
    );

    const actionsHtml = waiting ? (
      '<div class="tx-actions">' +
        '<button type="button" class="btn btn-red" data-act="rollback" data-tx="' + esc(t.id) + '">↩ 回滚该事务（唯一可做操作）</button>' +
      '</div>'
    ) : (
      '<div class="tx-actions">' +
        '<button type="button" class="btn btn-green" data-act="commit" data-tx="' + esc(t.id) + '">✔ 提交</button>' +
        '<button type="button" class="btn btn-red" data-act="rollback" data-tx="' + esc(t.id) + '">↩ 回滚</button>' +
      '</div>'
    );

    return '<article class="' + cardCls + '" data-tx-card="' + esc(t.id) + '">' +
      '<div class="tx-head">' +
        '<div><span class="tx-id">' + esc(t.id) + '</span> ' + txStatusPill(t) +
        '<div class="tx-meta">开启 #' + t.seq + ' · ' + esc(t.opened_wall) +
        ' · 已改 ' + t.changed_rows + ' 行 / ' + t.change_steps + ' 步</div></div>' +
      '</div>' +
      '<div><div class="tx-section-label">持有写锁</div>' + holdsHtml + '</div>' +
      changesHtml +
      bodyExtra +
      formHtml +
      actionsHtml +
      '</article>';
  }

  // ---------------------------------------------------------------- diagnosis

  function fpKey(fp) { return fp.map((e) => e.join('|')).sort().join(';;'); }

  function renderDiagnosis(s) {
    const box = $('#diagnosis');
    const bannerEl = $('#diag-banner');
    // 陈旧横幅（确认被服务端拒绝后保留，直到重新诊断）
    let bannerHtml = '';
    if (staleBanner) {
      bannerHtml = '<div class="diag-banner" id="diag-banner">' + esc(staleBanner) + '</div>';
    }
    if (!diagnosisSnap) {
      box.innerHTML = bannerHtml + '<div class="diag-empty">正在加载诊断…</div>';
      return;
    }

    const liveFps = new Set((s.cycles || []).map((c) => fpKey(c.fingerprint)));
    const snapCycles = diagnosisSnap.cycles;

    if (!snapCycles.length) {
      box.innerHTML = bannerHtml +
        '<div class="diag-empty">✅ 当前等待图中没有等待环。<br>' +
        '可在事务卡中逐步操作制造互锁，或点击右上角「载入经典互锁」。</div>';
      return;
    }

    const cards = snapCycles.map((c) => {
      const fresh = liveFps.has(fpKey(c.fingerprint));
      const stale = !fresh || diagnosisSnap.stale;
      const chain = renderCycleChain(c);
      const memberRows = c.members.map((m) => {
        const rec = m.id === c.recommended;
        return '<tr class="' + (rec ? 'recommended-row' : '') + '">' +
          '<td><strong>' + esc(m.id) + '</strong>' + (rec ? '<span class="rec-tag">建议回滚</span>' : '') + '</td>' +
          '<td>' + m.changed_rows + ' 行</td>' +
          '<td>' + m.change_steps + ' 步</td>' +
          '<td>#' + m.seq + ' · ' + esc(m.opened_wall) + '</td>' +
          '<td>' + (m.pending ? '等待 ' + esc(m.pending.row_id) : '—') + '</td>' +
          '</tr>';
      }).join('');

      const freshness = stale
        ? '<span class="fresh-badge fresh-stale">● 环内关系已变化</span>'
        : '<span class="fresh-badge fresh-ok">● 快照仍有效（环内关系未变）</span>';

      const action = stale
        ? '<button type="button" class="btn btn-outline" data-act="rediagnose">请重新诊断</button>'
        : '<button type="button" class="btn btn-amber" data-act="confirm" data-cycle="' + esc(c.id) + '">确认按建议回滚 ' + esc(c.recommended) + '</button>';

      return '<div class="cycle-card' + (stale ? ' is-stale' : '') + '" data-cycle-card="' + esc(c.id) + '">' +
        chain +
        '<table class="cycle-members"><thead><tr><th>事务</th><th>改动行数</th><th>步数</th><th>开启</th><th>当前等待</th></tr></thead>' +
        '<tbody>' + memberRows + '</tbody></table>' +
        '<div class="recommend-box">' +
          '<p class="recommend-text">💡 ' + esc(c.recommend_reason) + '</p>' +
          '<div class="recommend-actions">' + freshness + action + '</div>' +
          (stale ? '<div class="stale-note">诊断快照已过期：请重新诊断后再确认；此期间库存与锁保持不变。</div>' :
                   '<div class="stale-note" style="color:var(--ink-3);font-weight:500">确认时服务端将再次复核指纹；环外变动不影响。</div>') +
        '</div></div>';
    }).join('');

    box.innerHTML = bannerHtml + cards;
  }

  function renderCycleChain(c) {
    // 按诊断时的环顺序：节点 --等 row--> 持锁者(下一节点)
    let html = '<div class="cycle-chain">';
    c.edges.forEach((e, i) => {
      html += '<span class="chain-node">' + esc(e.waiter) + '</span>';
      html += '<span class="chain-edge">等待</span><span class="chain-row">' + esc(e.row) + '</span>';
      html += '<span class="chain-edge">→ 锁在</span><span class="chain-node">' + esc(e.holder) + '</span>';
      if (i < c.edges.length - 1) html += '<span class="q-arrow" style="margin:0 2px">↻</span>';
    });
    html += '<span class="chain-edge" style="margin-left:4px">↺ 成环</span></div>';
    return html;
  }

  function captureDiagnosis(message) {
    if (!state.data) return;
    diagnosisSnap = {
      capturedAt: Date.now(),
      cycles: (state.data.state.cycles || []).map((c) => JSON.parse(JSON.stringify(c))),
      stale: false,
    };
    staleBanner = '';
    renderDiagnosis(state.data.state);
    if (message) toast(message, 'success');
  }

  // ---------------------------------------------------------------- log

  function renderLog(s) {
    const el = $('#event-log');
    const wasStick = logStickBottom;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
    el.innerHTML = (s.events || []).map((e) =>
      '<div class="event-line">' +
        '<span class="event-time">' + esc(e.wall) + '</span>' +
        '<span class="event-kind kind-' + esc(e.kind) + '">' + esc(kindLabel(e.kind)) + '</span>' +
        '<span class="event-text">' + esc(e.text) + '</span>' +
      '</div>').join('');
    if (wasStick || nearBottom) el.scrollTop = el.scrollHeight;
  }

  function kindLabel(k) {
    return ({
      info: '信息', open: '开启', lock: '授锁', wait: '等待', grant: '接手',
      commit: '提交', rollback: '回滚', cycle: '环', warn: '警告', ok: '确认',
    })[k] || k;
  }

  // ------------------------------------------------------------- focus draft

  function captureFocus() {
    const el = document.activeElement;
    if (el && el.dataset && el.dataset.focusKey) {
      return { key: el.dataset.focusKey, start: el.selectionStart, end: el.selectionEnd };
    }
    return null;
  }

  function restoreFocus(f) {
    if (!f) return;
    const el = document.querySelector('[data-focus-key="' + CSS.escape(f.key) + '"]');
    if (el) {
      el.focus();
      try { if (f.start != null && el.type === 'number') el.setSelectionRange(f.start, f.end); } catch (e) {}
    }
  }

  // ---------------------------------------------------------------- actions

  async function openTx() {
    const j = await apiPost('/api/transactions', {});
    if (j && j.ok) { toast('已开启新事务', 'success'); await refresh(); captureDiagnosis(); }
  }

  async function resetDrill() {
    if (!window.confirm('确定重置演练？所有事务、锁、队列与日志将清空，库存恢复初始值。')) return;
    const j = await apiPost('/api/reset', {});
    if (j && j.ok) {
      drafts = {};
      diagnosisSnap = null;
      staleBanner = '';
      toast('演练已重置为干净初始状态', 'success');
      await refresh();
      captureDiagnosis();
    }
  }

  async function loadScenario(kind) {
    const path = kind === 'classic' ? '/api/scenario/classic' : '/api/scenario/fifo';
    const j = await apiPost(path, {});
    if (j && j.ok) {
      drafts = {};
      staleBanner = '';
      toast(j.message || '场景已载入', 'success');
      await refresh();
      captureDiagnosis();
    }
  }

  async function submitModify(form) {
    const txId = form.dataset.tx;
    const rowId = form.elements.row_id.value;
    const rawDelta = form.elements.delta.value.trim();
    const delta = Number(rawDelta);
    if (rawDelta === '' || !Number.isInteger(delta) || delta === 0) {
      toast('请输入非 0 的整数调整量（正数入库，负数出库）。', 'error');
      return;
    }
    drafts[txId + '::row'] = rowId;
    drafts[txId + '::delta'] = String(delta);
    const j = await apiPost('/api/transactions/' + encodeURIComponent(txId) + '/modify',
      { row_id: rowId, delta: delta });
    if (j && j.ok) {
      const r = j.result;
      if (r.outcome === 'queued') {
        toast(txId + ' 的修改已排队，等待 ' + r.holder + ' 放锁（第 ' + r.position + ' 位）。', '');
      } else {
        toast(txId + ' 已获得 ' + rowId + ' 写锁，改动进入私有视图。', 'success');
      }
      form.elements.delta.value = '';
      drafts[txId + '::delta'] = '';
      await refresh();
    }
  }

  async function txAction(txId, act) {
    if (act === 'commit') {
      if (!window.confirm('确认提交事务 ' + txId + '？其全部改动将写入公共库存并释放所有行锁。')) return;
      const j = await apiPost('/api/transactions/' + encodeURIComponent(txId) + '/commit', {});
      if (j && j.ok) { toast(txId + ' 已提交，改动对公共库存生效。', 'success'); await refresh(); }
      return;
    }
    if (act === 'rollback') {
      if (!window.confirm('确认回滚事务 ' + txId + '？将撤销其全部改动、取消排队并释放全部锁，等待者按原顺序接手。')) return;
      const j = await apiPost('/api/transactions/' + encodeURIComponent(txId) + '/rollback', {});
      if (j && j.ok) {
        const g = (j.result.grants || []);
        toast(txId + ' 已回滚' + (g.length ? '；' + g.map((x) => x.tx_id + ' 接手 ' + x.row_id).join('、') : '。'), 'success');
        await refresh();
      }
      return;
    }
    if (act === 'open-slot') { await openTx(); return; }
    if (act === 'rediagnose') { captureDiagnosis('已按当前等待关系重新诊断。'); return; }
  }

  async function confirmCycle(btn) {
    if (!diagnosisSnap || !btn) return;
    const cycleId = btn.dataset.cycle;
    const c = diagnosisSnap.cycles.find((x) => x.id === cycleId);
    if (!c) return;
    if (!window.confirm(
      '确认按建议回滚 ' + c.recommended + '？\n' +
      '服务端会先复核环内等待关系指纹；若期间环内关系变化将拒绝执行并要求重新诊断。')) return;

    const j = await apiPost('/api/diagnose/confirm', {
      fingerprint: c.fingerprint,
      recommended: c.recommended,
    });
    if (!j) return;
    if (j.ok) {
      toast('已回滚 ' + j.rolled_back + '，等待环解除，队列按 FIFO 接手。', 'success');
      staleBanner = '';
      await refresh();
      captureDiagnosis();   // 用最新关系重建快照（可能出现其他环或无环）
    } else if (j.code === 'cycle_changed') {
      staleBanner = j.message || '环内等待关系已变化，请重新诊断。';
      diagnosisSnap.stale = true;
      await refresh();
      renderDiagnosis(state.data.state);
      toast(staleBanner, 'error');
    }
  }

  // ---------------------------------------------------------------- wiring

  function bind() {
    $('#btn-open-tx').addEventListener('click', openTx);
    $('#btn-reset').addEventListener('click', resetDrill);
    $('#btn-classic').addEventListener('click', () => loadScenario('classic'));
    $('#btn-fifo').addEventListener('click', () => loadScenario('fifo'));
    $('#btn-rediagnose').addEventListener('click', () => captureDiagnosis('已按当前等待关系重新诊断。'));
    $('#btn-log-bottom').addEventListener('click', () => {
      const el = $('#event-log');
      logStickBottom = true;
      el.scrollTop = el.scrollHeight;
    });
    $('#event-log').addEventListener('scroll', (e) => {
      const el = e.target;
      logStickBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    });

    // 事务网格事件委托
    $('#tx-grid').addEventListener('submit', (e) => {
      const form = e.target.closest('form.modify-form');
      if (form) { e.preventDefault(); submitModify(form); }
    });
    $('#tx-grid').addEventListener('click', (e) => {
      const quick = e.target.closest('button[data-quick]');
      if (quick) {
        const txId = quick.dataset.tx;
        const card = quick.closest('.tx-card');
        const input = card.querySelector('input[name="delta"]');
        const v = Number(quick.dataset.quick);
        const cur = input.value.trim() === '' ? 0 : Number(input.value);
        input.value = String((Number.isFinite(cur) ? cur : 0) + v);
        drafts[txId + '::delta'] = input.value;
        input.focus();
        return;
      }
      const btn = e.target.closest('button[data-act]');
      if (btn) {
        const txId = btn.dataset.tx;
        const act = btn.dataset.act;
        if (act === 'confirm') {
          confirmCycle(btn);
        } else if (act === 'rediagnose') {
          captureDiagnosis('已按当前等待关系重新诊断。');
        } else if (txId) {
          txAction(txId, act);
        } else if (act === 'open-slot') {
          openTx();
        }
      }
    });
    // 诊断面板内的确认按钮（不在 tx-grid 内）
    $('#diagnosis').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-act="confirm"]');
      if (btn) confirmCycle(btn);
      const reBtn = e.target.closest('button[data-act="rediagnose"]');
      if (reBtn) captureDiagnosis('已按当前等待关系重新诊断。');
    });

    // 草稿实时记录
    $('#tx-grid').addEventListener('input', (e) => {
      const el = e.target;
      const card = el.closest('.tx-card');
      if (!card) return;
      const txId = card.dataset.txCard;
      if (el.name === 'delta') drafts[txId + '::delta'] = el.value;
      if (el.name === 'row_id') drafts[txId + '::row'] = el.value;
    });
    $('#tx-grid').addEventListener('change', (e) => {
      const el = e.target;
      const card = el.closest('.tx-card');
      if (!card) return;
      const txId = card.dataset.txCard;
      if (el.name === 'row_id') drafts[txId + '::row'] = el.value;
    });
  }

  // ---------------------------------------------------------------- boot

  async function boot() {
    bind();
    await refresh();
    if (state.data && state.data.ok && diagnosisSnap === null) {
      captureDiagnosis(); // 首屏（服务端已预载经典互锁）直接给出建议快照
    }
    setInterval(refresh, POLL_MS);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') refresh();
    });
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
