const assert = require('node:assert/strict');
const { test } = require('node:test');
const { chromium } = require('playwright-core');

async function appPage(t) {
  const browser = await chromium.launch({ channel: 'chrome' });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(3000);
  const assets = 'src/mem_construct/ui/interface/static';
  await page.addStyleTag({ path: assets + '/ui.css' });
  await page.addScriptTag({ path: assets + '/app.js' });
  return page;
}

test('Page help stays in place and supports touch and keyboard input', async t => {
  const page = await appPage(t);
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

test('Task controls stay accessible when the table stacks', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [] };
    const tasks = Array.from({ length: 21 }, (_, index) => ({
      id: String(index), agent: 'codex', scopes: [], delivered: [],
      query_title: 'Review the refund export', first_query: 'Attachment details', query_shortened: true,
      domains_catalog_changed: index < 19, summary_draft: index ? null : { status: 'ready' }
    }));
    projectApi = async path => {
      if (path === 'tasks?visibility=all') { return tasks; }
      if (path === 'tasks/query?task=1') { return '<b>Original prompt</b>'; }
      return [];
    };
    document.body.append(await tasksView());
  });
  const help = page.locator('.page-intro summary');
  await help.press('Enter');
  const select = page.locator('thead #select-all');
  for (const width of [1280, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    const heading = await page.locator('h1').boundingBox();
    const label = await help.boundingBox();
    assert.equal(label.x, heading.x);
    assert.ok(label.y >= heading.y + heading.height + 4);
    assert.ok(await select.isVisible());
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    if (width === 1280) {
      const message = await page.locator('.catalog-change p').boundingBox();
      const action = await page.locator('.catalog-change button').boundingBox();
      assert.ok(message.y >= action.y && message.y < action.y + action.height);
    }
  }
  await select.click();
  assert.equal(await page.locator('.task-select input:checked').count(), 20);
  await select.click();
  assert.equal(await page.locator('.task-select input:checked').count(), 0);
  await page.locator('#task-toggle-1').click();
  await page.getByText('History', { exact: true }).click();
  await page.getByText('Task metadata').click();
  await page.getByText('Show saved prompt').click();
  assert.equal(await page.locator('.task-query').innerText(), '<b>Original prompt</b>');
});
