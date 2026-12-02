/* 可选前端表单链路验证（jsdom）：开启事务 -> 填表修改 -> 快捷量 -> 提交。
 * 运行方式：NODE_PATH=<jsdom node_modules> node tests/ui_form_check.js [BASE]
 */

const BASE = process.argv[2] || 'http://127.0.0.1:8000';

async function main() {
  let JSDOM;
  try { ({ JSDOM } = require('jsdom')); } catch (e) {
    console.error('未找到 jsdom。'); process.exit(2);
  }
  const failures = [];
  let checks = 0;
  const check = (c, label) => { checks++; console.log(`  [${c ? 'PASS' : 'FAIL'}] ${label}`); if (!c) failures.push(label); };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function waitFor(pred, timeout = 6000, label) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      let v;
      try { v = await pred(); } catch (_) { v = false; }
      if (v) return true;
      await sleep(120);
    }
    console.log(`  [FAIL] 等待超时：${label}`); failures.push('timeout ' + label); return false;
  }
  const apiState = async () => (await (await fetch(BASE + '/api/state')).json()).state;

  await fetch(BASE + '/api/reset', { method: 'POST' });
  const html = await (await fetch(BASE + '/')).text();
  const dom = new JSDOM(html, { url: BASE + '/', runScripts: 'outside-only' });
  const { window } = dom;
  window.confirm = () => true;
  window.alert = () => {};
  window.CSS = window.CSS || {};
  window.CSS.escape = window.CSS.escape || ((s) => String(s).replace(/[^a-zA-Z0-9_-]/g, '\\$&'));
  window.fetch = (p, opts) => fetch(new URL(p, BASE + '/').toString(), opts);
  window.eval(await (await fetch(BASE + '/static/app.js')).text());
  window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
  const doc = window.document;
  const card = () => doc.querySelector('.tx-card[data-tx-card="T1"]');

  await waitFor(() => doc.querySelectorAll('#inventory-body tr').length === 6, 6000, '库存表渲染');
  check(doc.querySelector('#open-count').textContent.trim() === '0/4', '重置后计数 0/4');

  doc.querySelector('#btn-open-tx').click();
  await waitFor(() => !!card() && !!card().querySelector('form.modify-form'), 6000, 'T1 卡片与表单出现');

  // 填表 R3 +5 并提交
  let form = card().querySelector('form.modify-form');
  form.elements.row_id.value = 'R3';
  form.elements.delta.value = '5';
  form.dispatchEvent(new window.Event('submit', { bubbles: true, cancelable: true }));

  await waitFor(() => {
    const pv = card() && card().querySelector('.private-val');
    return pv && pv.textContent === '205';
  }, 6000, '卡片私有视图 R3=205');
  let st = await apiState();
  let t1 = st.transactions.find((t) => t.id === 'T1');
  check(t1.holds.includes('R3') && t1.changed_rows === 1, '服务端 T1 持有 R3、改动 1 行');
  check(st.rows.find((r) => r.row_id === 'R3').committed === 200, '未提交前公共库存 R3=200');
  check(card().querySelector('.private-val').textContent === '205', '卡片显示本事务视图 205');

  // 快捷增量 +10 只填入当前表单草稿（不自动提交）
  card().querySelector('button[data-quick="10"]').click();
  check(card().querySelector('input[name="delta"]').value === '10', '快捷 +10 填入调整量输入框');

  // 提交事务（已生效的改动只有 +5）
  card().querySelector('button[data-act="commit"]').click();
  await waitFor(async () => (await apiState()).rows.find((r) => r.row_id === 'R3').committed === 205,
    6000, '提交后 R3=205');
  st = await apiState();
  check(st.rows.find((r) => r.row_id === 'R3').committed === 205, '提交后公共库存 R3=205（+5 生效；快捷 +10 仅草稿未提交）');
  check(st.transactions.find((t) => t.id === 'T1').status === 'committed', 'T1 状态已提交');
  await waitFor(() => doc.querySelector('#closed-list').textContent.includes('T1'), 5000, '已结束列表出现 T1');
  check(doc.querySelector('#closed-list').textContent.includes('T1'), '已结束事务记录包含 T1');
  check(doc.querySelector('#open-count').textContent.trim() === '0/4', '提交后开放计数回到 0/4');

  console.log(`\njsdom 表单验证完成：${checks} 项检查，失败 ${failures.length} 项`);
  if (failures.length) { console.log('失败：' + failures.join('；')); process.exit(1); }
  console.log('RESULT: UI FORM CHECKS PASSED ✅');
  process.exit(0);
}
main().catch((e) => { console.error(e); process.exit(1); });
