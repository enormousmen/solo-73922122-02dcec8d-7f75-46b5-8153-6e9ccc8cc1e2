/* 可选的前端 DOM 交互验证（交付前自检用）。
 *
 * 用 jsdom 加载运行中 Flask 服务返回的真实页面，执行 app.js，
 * 对接真实 /api/* 接口，模拟：首屏诊断卡渲染 -> 点击「确认回滚 T2」
 * -> 解环后诊断区变为无环；以及诊断快照在环内变化后变为「已过期」。
 *
 * 运行（需先启动服务，并安装 jsdom）：
 *   npm install jsdom   # 任意目录
 *   NODE_PATH=<jsdom 所在 node_modules> node tests/ui_jsdom_check.js [BASE_URL]
 *
 * 这不是 Docker 交付的必需部分；Python 侧 tests/verify_drill.py 与
 * tests/live_smoke.py 已覆盖全部业务语义与 HTTP 链路。
 */

const BASE = process.argv[2] || 'http://127.0.0.1:8000';

async function main() {
  let JSDOM;
  try {
    ({ JSDOM } = require('jsdom'));
  } catch (e) {
    console.error('未找到 jsdom：请先 `npm install jsdom` 并用 NODE_PATH 指向其 node_modules。');
    process.exit(2);
  }

  const failures = [];
  let checks = 0;
  const check = (cond, label) => {
    checks += 1;
    console.log(`  [${cond ? 'PASS' : 'FAIL'}] ${label}`);
    if (!cond) failures.push(label);
  };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function waitFor(fn, timeout = 6000, label) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      try { if (fn()) return true; } catch (_) {}
      await sleep(100);
    }
    console.log(`  [FAIL] 等待超时：${label}`);
    failures.push('wait timeout: ' + label);
    return false;
  }

  // 1) 让服务端进入经典互锁开场
  await fetch(BASE + '/api/scenario/classic', { method: 'POST' });

  // 2) 取真实渲染的首页并装入 jsdom
  const html = await (await fetch(BASE + '/')).text();
  const dom = new JSDOM(html, { url: BASE + '/', runScripts: 'outside-only' });
  const { window } = dom;
  window.confirm = () => true;            // 测试中自动确认
  window.alert = () => {};
  window.CSS = window.CSS || {};
  window.CSS.escape = window.CSS.escape || ((s) => String(s).replace(/[^a-zA-Z0-9_-]/g, '\\$&'));
  // 把页面内相对 fetch 桥接到 Node 的全局 fetch（指向真实服务）
  window.fetch = (p, opts) => fetch(new URL(p, BASE + '/').toString(), opts);

  const appJs = await (await fetch(BASE + '/static/app.js')).text();
  window.eval(appJs);
  window.document.dispatchEvent(new window.Event('DOMContentLoaded'));

  const doc = window.document;

  // 3) 首屏渲染断言
  await waitFor(() => doc.querySelectorAll('#inventory-body tr').length === 6, 6000, '库存表 6 行');
  check(doc.querySelectorAll('#inventory-body tr').length === 6, '公共库存表渲染 6 行（已提交值）');
  const invText = doc.querySelector('#inventory-body').textContent;
  check(invText.includes('无线鼠标') && invText.includes('100'), '库存表含 R1 无线鼠标 / 已提交 100');
  check(doc.querySelectorAll('#tx-grid .tx-card:not(.slot-empty)').length === 2, '渲染 2 张进行中事务卡（T1/T2）');
  check(doc.querySelectorAll('#tx-grid .slot-empty').length === 2, '渲染 2 个空事务槽位（上限 4）');
  await waitFor(() => doc.querySelector('#diagnosis .cycle-card'), 6000, '诊断卡出现');
  const diagText = doc.querySelector('#diagnosis').textContent;
  check(diagText.includes('T1') && diagText.includes('T2'), '诊断链包含 T1/T2');
  check(diagText.includes('建议回滚 T2'), '诊断建议按钮为「确认按建议回滚 T2」');
  check(diagText.includes('快照仍有效'), '快照初始标记为仍有效');
  check(doc.querySelectorAll('#event-log .event-line').length > 0, '事件日志有内容');
  check(doc.querySelector('#open-count').textContent.trim() === '2/4', '顶栏计数 2/4');

  // 4) 点击确认回滚（走真实 fetch -> 真实引擎）
  const confirmBtn = doc.querySelector('#diagnosis button[data-act="confirm"]');
  check(!!confirmBtn, '找到确认按钮');
  confirmBtn.click();
  await waitFor(() => doc.querySelector('#diagnosis .diag-empty') &&
    doc.querySelector('#diagnosis .diag-empty').textContent.includes('没有等待环'), 6000, '确认后诊断区变为无环');
  const stAfter = await (await fetch(BASE + '/api/state')).json();
  check(stAfter.state.cycles.length === 0, '服务端等待环已解除');
  const t2 = stAfter.state.transactions.find((t) => t.id === 'T2');
  check(t2.status === 'rolled_back', '服务端 T2 已回滚');
  const t1 = stAfter.state.transactions.find((t) => t.id === 'T1');
  check(t1.status === 'active' && t1.holds.includes('R2'), 'T1 已接手 R2 并保持进行中');

  // 5) 重新载入经典场景 -> 重新诊断 -> 环内变化 -> 卡片变过期
  await fetch(BASE + '/api/scenario/classic', { method: 'POST' });
  await sleep(1500); // 等页面轮询拿到新状态
  doc.querySelector('#btn-rediagnose').click();
  await waitFor(() => doc.querySelector('#diagnosis .cycle-card'), 6000, '重新诊断出环卡');
  check(!doc.querySelector('#diagnosis .cycle-card.is-stale'), '新快照初始有效');
  await fetch(BASE + '/api/transactions/T1/rollback', { method: 'POST' }); // 环内关系变化
  await waitFor(() => doc.querySelector('#diagnosis .cycle-card.is-stale'), 5000, '轮询后环卡标记过期');
  const staleCard = doc.querySelector('#diagnosis .cycle-card.is-stale');
  check(!!staleCard, '环内变化后诊断卡变为 is-stale');
  check(!!staleCard.querySelector('button[data-act="rediagnose"]'), '过期卡提供「请重新诊断」按钮（不再允许旧确认）');
  check(!staleCard.querySelector('button[data-act="confirm"]'), '过期卡上旧确认按钮已移除');

  console.log(`\njsdom UI 验证完成：${checks} 项检查，失败 ${failures.length} 项`);
  if (failures.length) {
    console.log('失败：' + failures.join('；'));
    process.exit(1);
  }
  console.log('RESULT: UI DOM CHECKS PASSED ✅');
  process.exit(0);
}

main().catch((e) => { console.error(e); process.exit(1); });
