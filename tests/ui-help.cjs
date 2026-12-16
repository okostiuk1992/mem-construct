const assert = require('node:assert/strict');
const { test } = require('node:test');
const { chromium } = require('playwright-core');

test('Page help stays in place and supports touch and keyboard input', async t => {
  const browser = await chromium.launch({ channel: 'chrome' });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const assets = 'src/mem_construct/ui/interface/static';
  await page.addStyleTag({ path: assets + '/ui.css' });
  await page.addScriptTag({ path: assets + '/app.js' });
  await page.evaluate(() => {
    document.body.append(memoriesIntro(memoriesHeading()),
      h('header', { class: 'projects-title' }, h('h1', {}, 'Overview'), projectSessions([])),
      h('details', {}, h('summary', {}, 'Why this recommendation?'), h('p', {}, 'Evidence')));
  });
  const panels = await page.locator('details').all();
  assert.equal(panels.length, 3);
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 740 });
    for (const panel of panels) {
      const help = panel.locator('summary');
      const closed = await help.boundingBox();
      if (width <= 760) { assert.ok(closed.height >= 44); }
      const marker = () => help.evaluate(node => getComputedStyle(node, '::before').transform);
      const initial = await marker();
      await help.press('Enter');
      assert.notEqual(await marker(), initial);
      assert.ok(await panel.locator('p').isVisible());
      assert.deepEqual(await help.boundingBox(), closed);
      await help.press('Space');
      assert.ok(await panel.locator('p').isHidden());
    }
  }
});
