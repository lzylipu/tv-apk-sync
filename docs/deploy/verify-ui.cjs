#!/usr/bin/env node
/**
 * tv-apk-sync 界面验收（当前液态玻璃结构）
 * 用法：BASE_URL=http://192.168.1.10:8088/ node docs/deploy/verify-ui.cjs
 * 覆盖：桌面两框等顶等底 / 移动端透镜贴合选中项 / 移动端零过渡与无点击高亮 / 明暗图标对应当前主题
 */
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const BASE = process.env.BASE_URL || 'http://192.168.1.10:8088/';
// 可选：指定本机 Chromium，留空则用 Playwright 自带的浏览器
// Optional: point at a local Chromium; empty means Playwright's bundled browser
const CHROME = process.env.CHROMIUM_PATH || '';
const SHOTS = path.join(__dirname, 'shots');
fs.mkdirSync(SHOTS, { recursive: true });

let failed = 0;
const report = [];
function check(name, ok, detail) {
  if (!ok) failed++;
  report.push({ name, ok, detail });
  console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${name}${ok || !detail ? '' : '  → ' + JSON.stringify(detail)}`);
}

(async () => {
  const browser = await chromium.launch({
    ...(CHROME ? { executablePath: CHROME } : {}),
    headless: true,
    args: ['--no-sandbox'],
  });

  // ── 桌面 ────────────────────────────────────────────────
  for (const theme of ['light', 'dark']) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    page.on('console', m => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
    await page.addInitScript(t => localStorage.setItem('tv-theme', t), theme);
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForTimeout(2500);
    console.log(`\n[desktop-${theme}]`);
    const measure = () => page.evaluate(() => {
      const r = el => { const b = el.getBoundingClientRect(); return { x: b.x, y: b.y, w: b.width, h: b.height, bottom: b.bottom }; };
      const ind = document.getElementById('navGlass');
      const on = document.querySelector('nav button.on');
      const a = on.getBoundingClientRect();
      const m2 = /translate\(([-\d.]+)px,\s*([-\d.]+)px\)/.exec(ind.style.transform || '');
      return {
        canvases: document.querySelectorAll('canvas').length,
        aside: r(document.querySelector('aside')),
        pane: r(document.querySelector('.pane.on')),
        glassLeft: { x: parseFloat(document.getElementById('sidebarGlass').style.left), w: parseFloat(document.getElementById('sidebarGlass').style.width) },
        glassRight: { x: parseFloat(document.getElementById('contentGlass').style.left), w: parseFloat(document.getElementById('contentGlass').style.width) },
        indW: parseFloat(ind.style.width), indH: parseFloat(ind.style.height),
        dx: m2 ? Math.abs(parseFloat(m2[1]) - a.left) : 999,
        dy: m2 ? Math.abs(parseFloat(m2[2]) - a.top) : 999,
        paneBf: getComputedStyle(document.querySelector('.pane.on')).backdropFilter,
        overflowX: document.documentElement.scrollWidth > innerWidth + 1,
        iconSun: getComputedStyle(document.querySelector('.theme .sun')).display,
        iconMoon: getComputedStyle(document.querySelector('.theme .moon')).display,
      };
    });
    // 面板进场动画带 scale(.995)：动画没落定时量到的宽度会差几个像素，重试几次再判定，
    // 否则偶发一条「右框贴合 pane」假失败（2026-12-05 真出现过一次）。
    let m = await measure();
    for (let i = 0; i < 4; i++) {
      const fitted = Math.abs(m.glassRight.x - m.pane.x) < 1.5 && Math.abs(m.glassRight.w - m.pane.w) < 1.5
        && Math.abs(m.glassLeft.x - m.aside.x) < 1.5 && Math.abs(m.glassLeft.w - m.aside.w) < 1.5;
      if (fitted) break;
      await page.waitForTimeout(700);
      m = await measure();
    }
    check('玻璃画布 ≥4', m.canvases >= 4, m.canvases);
    check('左右框等顶等底', Math.abs(m.aside.y - m.pane.y) < 1 && Math.abs(m.aside.bottom - m.pane.bottom) < 1, { aside: m.aside, pane: m.pane });
    check('左框贴合 aside', Math.abs(m.glassLeft.x - m.aside.x) < 1.5 && Math.abs(m.glassLeft.w - m.aside.w) < 1.5, { glass: m.glassLeft, aside: m.aside });
    check('右框贴合 pane', Math.abs(m.glassRight.x - m.pane.x) < 1.5 && Math.abs(m.glassRight.w - m.pane.w) < 1.5, { glass: m.glassRight, pane: m.pane });
    check('选中透镜贴合按钮', m.dx < 1.5 && m.dy < 1.5, { dx: m.dx, dy: m.dy });
    check('内容层无 backdrop-filter', m.paneBf === 'none', m.paneBf);
    check('无横向溢出', !m.overflowX);
    check('明暗图标对应当前主题', theme === 'light' ? (m.iconSun === 'block' && m.iconMoon === 'none') : (m.iconSun === 'none' && m.iconMoon === 'block'), { sun: m.iconSun, moon: m.iconMoon });
    check('控制台无错误', errors.length === 0, errors.slice(0, 3));
    await page.screenshot({ path: path.join(SHOTS, `live-desktop-${theme}.png`) });
    await ctx.close();
  }

  // ── 移动端 ──────────────────────────────────────────────
  for (const theme of ['light', 'dark']) {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.addInitScript(t => localStorage.setItem('tv-theme', t), theme);
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForTimeout(2500);
    console.log(`\n[mobile-${theme}]`);
    const before = await page.evaluate(() => {
      const on = document.querySelector('nav button.on');
      const cs = getComputedStyle(on);
      const ind = document.getElementById('navGlass');
      const b = on.getBoundingClientRect();
      const m2 = /translate\(([-\d.]+)px,\s*([-\d.]+)px\)/.exec(ind.style.transform || '');
      return {
        tapHighlight: cs.webkitTapHighlightColor,
        transition: cs.transition.split(',')[0].trim(),
        onBg: cs.backgroundColor, onBf: cs.backdropFilter, onShadow: cs.boxShadow,
        radius: cs.borderRadius,
        dx: m2 ? Math.abs(parseFloat(m2[1]) - b.left) : 999,
        dy: m2 ? Math.abs(parseFloat(m2[2]) - b.top) : 999,
        dw: Math.abs(parseFloat(ind.style.width) - b.width),
        dh: Math.abs(parseFloat(ind.style.height) - b.height),
        canvases: document.querySelectorAll('canvas').length,
        iconSun: getComputedStyle(document.querySelector('.theme .sun')).display,
        iconMoon: getComputedStyle(document.querySelector('.theme .moon')).display,
        overflowX: document.documentElement.scrollWidth > innerWidth + 1,
      };
    });
    check('点击高亮已关闭（无直角方块）', before.tapHighlight === 'rgba(0, 0, 0, 0)', before.tapHighlight);
    check('选中项无过渡动画', before.transition === 'none', before.transition);
    check('选中项无 CSS 底色/模糊/投影（交给 WebGL 透镜）', before.onBg === 'rgba(0, 0, 0, 0)' && before.onBf === 'none' && before.onShadow === 'none', { bg: before.onBg, bf: before.onBf, shadow: before.onShadow });
    check('选中项圆角 22px', before.radius === '22px', before.radius);
    check('透镜贴合选中项 4 边', before.dx < 1.5 && before.dy < 1.5 && before.dw < 1.5 && before.dh < 1.5, { dx: before.dx, dy: before.dy, dw: before.dw, dh: before.dh });
    check('移动端仍有 WebGL 透镜', before.canvases >= 2, before.canvases);
    check('无横向溢出', !before.overflowX);
    check('明暗图标对应当前主题', theme === 'light' ? (before.iconSun === 'block' && before.iconMoon === 'none') : (before.iconSun === 'none' && before.iconMoon === 'block'));

    // 点第 4 项，确认透镜立刻到位、无中间态
    await page.locator('nav button').nth(3).tap();
    const during = await page.evaluate(() => {
      const ind = document.getElementById('navGlass');
      return { transition: getComputedStyle(ind).transition, hasTransform: (ind.style.transform || '').startsWith('translate') };
    });
    await page.waitForTimeout(350);
    const after = await page.evaluate(() => {
      const on = document.querySelector('nav button.on');
      const ind = document.getElementById('navGlass');
      const b = on.getBoundingClientRect();
      const m2 = /translate\(([-\d.]+)px,\s*([-\d.]+)px\)/.exec(ind.style.transform || '');
      return { label: on.textContent.trim(), dx: m2 ? Math.abs(parseFloat(m2[1]) - b.left) : 999, dy: m2 ? Math.abs(parseFloat(m2[2]) - b.top) : 999 };
    });
    check('切换后透镜立即跟随（无过渡）', during.transition === 'none' && after.dx < 1.5 && after.dy < 1.5, { during, after });
    check('控制台无错误', errors.length === 0, errors.slice(0, 3));
    await page.screenshot({ path: path.join(SHOTS, `live-mobile-${theme}.png`) });
    await ctx.close();
  }

  // ── 明暗跟随：暗色下导航底板必须跟着变暗（玻璃要采到压暗后的背景）──────
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, deviceScaleFactor: 2 });
    const page = await ctx.newPage();
    await page.addInitScript(() => localStorage.setItem('tv-theme', 'light'));
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForTimeout(2500);
    console.log('\n[mobile-theme-follow]');
    const clip = await page.evaluate(() => {
      const b = document.querySelector('nav').getBoundingClientRect();
      return { x: Math.round(b.x), y: Math.round(b.y), width: Math.round(b.width), height: Math.round(b.height) };
    });
    const shotLight = await page.screenshot({ clip });
    await page.evaluate(() => document.getElementById('themeBtn').click());
    await page.waitForTimeout(1800);
    const shotDark = await page.screenshot({ clip });
    const probe = await browser.newPage();
    const lum = (buf) => probe.evaluate(async (b64) => {
      const img = new Image(); img.src = 'data:image/png;base64,' + b64; await img.decode();
      const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
      const cx = c.getContext('2d'); cx.drawImage(img, 0, 0);
      const d = cx.getImageData(0, 0, c.width, c.height).data;
      let s = 0, n = 0;
      for (let i = 0; i < d.length; i += 4) { s += 0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2]; n++; }
      return s / n;
    }, buf.toString('base64'));
    const l1 = await lum(shotLight), l2 = await lum(shotDark);
    check('暗色下导航底板跟着变暗', l2 < l1 * 0.8, { light: Math.round(l1), dark: Math.round(l2), ratio: +(l2 / l1).toFixed(3) });
    await probe.close();
    await ctx.close();
  }

  // ── 主按钮透镜：没有主按钮的面板必须清零，内容长高要跟着走 ─────────────
  // 2026-12-05 用户报的「切到本地包还留一块保存按钮的玻璃阴影」「点添加设备
  // 前面加行了背后那块阴影还在」就是这两条。必须留回归。
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    await page.addInitScript(() => localStorage.setItem('tv-theme', 'light'));
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForTimeout(2500);
    console.log('\n[button-lens]');
    const readBtn = () => page.evaluate(() => {
      const g = document.getElementById('buttonGlass');
      const r = g.getBoundingClientRect();
      const pane = document.querySelector('.pane.on');
      const prim = pane && pane.querySelector('button.primary');
      const p = prim ? prim.getBoundingClientRect() : null;
      return {
        pane: pane && pane.id,
        glass: { x: +r.x.toFixed(1), y: +r.y.toFixed(1), w: +r.width.toFixed(1), h: +r.height.toFixed(1) },
        primary: p ? { x: +p.x.toFixed(1), y: +p.y.toFixed(1), w: +p.width.toFixed(1), h: +p.height.toFixed(1) } : null,
        animating: pane ? pane.getAnimations().some(a => a.playState === 'running') : false,
      };
    });
    // 等面板进场动画落定再量（headless 下动画时钟被节流，可能要好几次）
    const settle = async () => {
      let m = await readBtn();
      for (let i = 0; i < 8 && m.animating; i++) { await page.waitForTimeout(600); m = await readBtn(); }
      return m;
    };
    const near = (a, b) => Math.abs(a.x - b.x) < 1 && Math.abs(a.y - b.y) < 1 && Math.abs(a.w - b.w) < 1 && Math.abs(a.h - b.h) < 1;

    await page.click('nav button[data-pane="cache"]');
    let m = await settle();
    check('无主按钮的面板不留按钮透镜', m.primary === null && m.glass.w === 0 && m.glass.h === 0, m);

    await page.click('nav button[data-pane="devices"]');
    await settle();
    for (let i = 0; i < 2; i++) { await page.click('#devices button.ghost'); await page.waitForTimeout(250); }
    m = await settle();
    check('添加设备后按钮透镜跟着主按钮走', m.primary && near(m.glass, m.primary), m);

    await page.click('nav button[data-pane="apps"]');
    m = await settle();
    check('切回有主按钮的面板透镜归位', m.primary && near(m.glass, m.primary), m);
    await ctx.close();
  }

  // ── 设备行：方式切换要换列布局（ADB 5 格 / 无线调试 7 格），窄屏不溢出 ────
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForTimeout(2000);
    await page.click('nav button[data-pane="devices"]');
    await page.waitForTimeout(600);
    console.log('\n[device-rows]');
    const rows = () => page.evaluate(() => [...document.querySelectorAll('#deviceList .dev-row')].map(row => ({
      mode: row.dataset.mode,
      cells: row.children.length,
      labels: [...row.querySelectorAll('label')].map(l => l.textContent).join(','),
      bottoms: [...row.children].map(c => +c.getBoundingClientRect().bottom.toFixed(1)),
      selClip: [...row.querySelectorAll('select')].some(s => s.scrollWidth > s.clientWidth + 1),
      nameW: +row.querySelector('[data-k="name"]').getBoundingClientRect().width.toFixed(1),
      ipW: +row.querySelector('[data-k="ip"]').getBoundingClientRect().width.toFixed(1),
      // 方式:名称:IP:端口 必须严格 1:2:3:1（fr 比例，用户定的）
      ratios: [...row.children].slice(0, 4).map(c => +(c.getBoundingClientRect().width / row.children[0].getBoundingClientRect().width).toFixed(2)),
    })));
    await page.click('#devices button.ghost');
    await page.waitForTimeout(400);
    let r = await rows();
    const adb = r[r.length - 1];
    check('ADB 行 5 格含端口', adb.mode === 'adb' && adb.cells === 5 && adb.labels.includes('端口') && !adb.labels.includes('配对码'), adb);
    await page.selectOption('#deviceList .dev-row:last-child select', 'pair');
    await page.waitForTimeout(500);
    r = await rows();
    const pair = r[r.length - 1];
    check('无线调试行 7 格含配对码', pair.mode === 'pair' && pair.cells === 7 && pair.labels.includes('配对码') && pair.labels.includes('配对端口'), pair);
    check('行内控件底边对齐', new Set(pair.bottoms).size === 1, pair.bottoms);
    // 「方式」列要放得下「无线调试」+ 箭头；IP 只是 15 个字符，不该比名称还宽
    check('方式下拉文字未被裁切', !adb.selClip && !pair.selClip, { adb: adb.selClip, pair: pair.selClip });
    // 列宽必须按 fr 比例：方式:名称:IP:端口 = 1:2:3:1（不固定 px）
    const near = (a, b) => Math.abs(a - b) < 0.08;
    check('ADB 行列宽 1:2:3:1', near(adb.ratios[0], 1) && near(adb.ratios[1], 2) && near(adb.ratios[2], 3) && near(adb.ratios[3], 1), adb.ratios);
    check('无线调试行列宽 1:2:3:1', near(pair.ratios[0], 1) && near(pair.ratios[1], 2) && near(pair.ratios[2], 3) && near(pair.ratios[3], 1), pair.ratios);
    // 设备区不应该再有底部那段「连不上？Google TV…」说明（已并入顶部提示）
    const tailHint = await page.evaluate(() => [...document.querySelectorAll('#devices .hint')].map(h => h.textContent));
    check('底部无多余说明段', tailHint.length === 1, tailHint.map(t => t.slice(0, 12)));
    // 窄屏：两列布局、IP 独占一行、不横向溢出
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(700);
    const mob = await page.evaluate(() => ({
      overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      cols: getComputedStyle(document.querySelector('#deviceList .dev-row')).gridTemplateColumns,
      ipW: document.querySelector('#deviceList .dev-row .ipcell').getBoundingClientRect().width,
      rowW: document.querySelector('#deviceList .dev-row').getBoundingClientRect().width,
    }));
    check('窄屏设备行两列且 IP 独占一行', mob.cols.split(' ').length === 2 && mob.ipW > mob.rowW * 0.9 && !mob.overflow, mob);
    await ctx.close();
  }

  await browser.close();
  fs.writeFileSync(path.join(SHOTS, 'report.json'), JSON.stringify({ base: BASE, failed, report }, null, 2));
  console.log(`\n${failed ? `FAILED: ${failed} 项` : 'ALL PASSED'} — 报告 docs/deploy/shots/report.json`);
  process.exit(failed ? 1 : 0);
})();
