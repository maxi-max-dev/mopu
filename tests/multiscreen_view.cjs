// Offline regression for independent previews when the window cannot decode video.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');

async function verify(browser) {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const jobs = [
    { id: 'xhs', app: '小红书', display: 41, color: 'red' },
    { id: 'douyin', app: '抖音', display: 42, color: 'blue' },
  ];
  for (const job of jobs) {
    const png = await page.evaluate(color => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 2;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = color;
      ctx.fillRect(0, 0, 2, 2);
      return canvas.toDataURL().split(',')[1];
    }, job.color);
    job.png = Buffer.from(png, 'base64');
    job.screens = [{ app: job.app, id: job.display }];
  }
  let inventoryUnavailable = false;
  const requests = [];
  await page.addInitScript(() => {
    delete window.VideoDecoder;
    window.PhoneConnection = { request: (...args) => fetch(...args) };
  });
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    assert.equal(url.hostname, 'mopu.test');
    if (url.pathname === '/') return route.fulfill({
      contentType: 'text/html',
      headers: { 'Content-Security-Policy': "img-src 'self' data:" },
      body: `<meta charset="utf-8"><button id="multiscreenOpen"></button>
        <dialog id="multiscreenView"><button data-close>关闭</button>
        <button id="multiscreenAll">全部接管</button><p id="multiscreenNote"></p>
        <div id="multiscreenGrid"></div></dialog><script src="/multiscreen.js"></script>`,
    });
    if (url.pathname === '/multiscreen.js') return route.fulfill({
      path: path.join(__dirname, '../src/mopu/web/multiscreen.js'), contentType: 'text/javascript',
    });
    if (url.pathname === '/api/state') return route.fulfill({
      json: { multiscreen_jobs: jobs.map(({ id, screens }) => ({ id, screens, scope: 'display', status: 'running' })) },
    });
    const [, , , owner, operation, display] = url.pathname.split('/');
    const job = jobs.find(item => item.id === owner);
    if (!job) return route.fulfill({ status: 404, json: { error: 'closed' } });
    if (operation === 'list') {
      if (inventoryUnavailable && owner === 'xhs') return route.fulfill({ status: 503, json: { error: 'offline' } });
      return route.fulfill({ json: { screens: job.screens } });
    }
    assert.equal(Number(display), job.display);
    if (operation === 'frame') return route.fulfill({
      body: job.png, contentType: 'image/png', headers: { 'X-Frame-Time': String(Date.now() / 1000) },
    });
    assert.equal(operation, 'takeover');
    requests.push(owner);
    return route.fulfill({ json: {} });
  });
  await page.goto('http://mopu.test/');
  await page.getByRole('button', { name: '查看副屏 · 2' }).click();
  await page.waitForFunction(() => [...document.querySelectorAll('article small')]
    .filter(el => el.textContent.includes('副屏快照')).length === 2);
  const pixels = await page.locator('canvas').evaluateAll(canvases =>
    canvases.map(c => [...c.getContext('2d').getImageData(0, 0, 1, 1).data]));
  assert.deepEqual(pixels, [[255, 0, 0, 255], [0, 0, 255, 255]]);
  const douyin = page.locator('article').filter({ hasText: '抖音' });
  inventoryUnavailable = true;
  await page.getByText('部分副屏状态暂不可用').waitFor();
  assert.ok(await page.locator('article').filter({ hasText: '小红书' }).getByText('接管', { exact: true }).isDisabled());
  await douyin.getByText('接管', { exact: true }).click();
  assert.deepEqual(requests, ['douyin']);
  const canvas = await douyin.locator('canvas').elementHandle();
  jobs.shift();
  await page.waitForFunction(() => document.querySelectorAll('article').length === 1);
  assert.ok(await canvas.evaluate(el => el.isConnected));
  jobs.pop();
  await page.getByText('当前没有打开的副屏。').waitFor();
  assert.ok(await page.getByText('全部接管').isDisabled());
  assert.deepEqual(errors, []);
}
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.MOPU_TEST_BROWSER });
  try { await verify(browser); console.log('Independent preview and control checks passed'); }
  finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
