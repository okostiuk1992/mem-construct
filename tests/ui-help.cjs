const assert = require('node:assert/strict');
const { test } = require('node:test');
const { chromium } = require('playwright-core');

async function appPage(t) {
  const browser = await chromium.launch({ channel: 'chrome' });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(3000);
  await page.setContent('<!doctype html><body></body>');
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
    assert.equal(await page.locator('.catalog-change').count(), 0);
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

test('Task history lists the four recalled memories when the task created none', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [] };
    state.digest = 'project';
    projectApi = async path => {
      if (path === 'tasks?visibility=all') {
        return [{ id: 'task', agent: 'codex', scopes: [], query_title: 'Review the dropdown', delivered: [1, 2, 3, 4], created_count: 0 }];
      }
      if (path === 'tasks/produced?task=task') { return []; }
      if (path === 'tasks/delivered?task=task') {
        return { 1: 'Use the shared menu.', 2: 'Keep keyboard focus visible.',
          3: 'Show the selected option.', 4: 'Close the menu on Escape.' };
      }
      throw Error(path);
    };
    document.body.append(await tasksView());
  });
  assert.equal(await page.locator('.task-tabs').count(), 0);
  assert.match(await page.locator('.task-table .row-meta').first().innerText(), /4 memories recalled · 0 created/);
  await page.locator('#task-toggle-task').click();
  const tabs = page.locator('.task-tabs button');
  assert.deepEqual(await tabs.allTextContents(), ['Summary', 'Recalled (4)', 'Created (0)', 'History']);
  const recalled = page.getByRole('button', { name: 'Recalled (4)' });
  const created = page.getByRole('button', { name: 'Created (0)' });
  await recalled.click();
  const panel = page.locator('.task-recalled');
  const links = panel.getByRole('link');
  await links.last().waitFor();
  assert.equal(await links.count(), 4);
  assert.equal(await links.last().getAttribute('href'), '#/project/records?record=4');
  assert.doesNotMatch(await panel.innerText(), /This task has no memories/);
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    assert.ok(await links.last().isVisible());
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    const rows = await tabs.evaluateAll(items => items.map(item => item.offsetTop));
    assert.equal(rows[0], rows[1]);
    assert.equal(rows[2], rows[3]);
    assert.equal(new Set(rows).size, width === 320 ? 2 : 1);
    await created.click();
    assert.ok(await panel.isHidden());
    assert.match(await page.locator('.task-review').innerText(), /did not create any memories/);
    await recalled.click();
  }
});

test('Memories keep the claim compact and show evidence in the inspector', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [{ id: 'billing', name: 'Billing' }], kinds: ['rule'] };
    state.filters.issue = 'changed';
    state.preferences = {};
    const records = Array.from({ length: 22 }, (_, i) => ({
      id: 1000 + i, status: 'active', kind: 'rule', scopes: '["billing"]', scopes_catalog_changed: true,
      deliveries: i, last_recalled: '2026-12-15 18:30:00', evidence: 'The refund export test passed.',
      proof: 'Verified in the billing test suite.', review_history: [],
      text: 'The refund export lists each transaction once. ' + 'A retry must preserve its original reference. '.repeat(6)
    }));
    projectApi = async path => path === 'preferences' ? {} : records;
    document.body.append(h('main', {}, await recordsView()));
  });
  const select = page.locator('.memory-table thead #select-all');
  const first = page.locator('.memory-table tbody tr').first();
  const evidence = 'The refund export test passed.';
  for (const width of [1280, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    assert.ok(await select.isVisible());
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    assert.equal(await first.locator('.memory-line code').evaluate(el => {
      const range = document.createRange();
      range.selectNodeContents(el);
      return range.getClientRects().length;
    }), 1);
    assert.ok(await first.locator('.record-claim').evaluate(el =>
      el.scrollHeight > el.clientHeight && el.clientHeight <= 2 * parseFloat(getComputedStyle(el).lineHeight) + 1));
    assert.ok(!(await first.innerText()).includes(evidence));
  }
  await page.getByLabel('Sort by').selectOption('deliveries');
  assert.equal(await first.locator('code').innerText(), '#1021');
  await select.click();
  assert.equal(await page.locator('.memory-table input:checked').count(), 20);
  assert.ok(await first.locator('input').isChecked());
  await select.click();
  await first.getByText('Show details').click();
  assert.ok((await page.locator('.inspector').innerText()).includes(evidence));
  await page.locator('.inspector').getByText('Close', { exact: true }).click();
  assert.ok(await first.getByText('Show details').evaluate(el => el === document.activeElement));
  await page.getByText('Saved filters').click();
  await page.getByLabel('Filter name').fill('Review billing');
  await page.getByText('Save current filter').click();
  await page.getByText('Saved filters').click();
  assert.ok(await page.getByText('Review billing', { exact: true }).isVisible());
});

test('Domain changes stay readable and keyboard accessible on narrow screens', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    const records = [{
      id: 7, status: 'active', kind: 'rule', scopes: '["Billing","Shipping"]',
      text: 'Keep the original reference when you retry a refund.',
      domain_review: { status: 'differs', suggestions: [
        { id: 'Refunds', reason: 'The rule describes refund retries.' },
        { id: 'Billing', reason: 'The rule applies to billing references.' }
      ] }
    }];
    records.push({ ...records[0], id: 8 });
    projectApi = async () => records;
    api = async path => {
      const record = records.find(item => path.endsWith(`/records/${item.id}/domains/keep`));
      record.domain_review = null;
    };
    document.body.append(h('main', {}, await recordsView()), h('div', { id: 'status' }));
  });
  const review = page.getByRole('button', { name: /Review changes for memory 7/ });
  const dialog = page.getByRole('dialog');
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 760 });
    assert.ok(await review.isVisible());
    await review.press('Enter');
    assert.ok(await dialog.isVisible());
    assert.equal(await page.locator('.inspector').count(), 0);
    assert.deepEqual(await dialog.locator('li strong').allTextContents(), ['Refunds', 'Shipping', 'Billing']);
    assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    await page.keyboard.press('Escape');
    assert.ok(await dialog.isHidden());
    assert.ok(await review.evaluate(el => el === document.activeElement));
  }
  await page.getByRole('button', { name: 'Suggestions (2)' }).click();
  for (const id of [7, 8]) {
    await page.locator('#review-domains-' + id).press('Enter');
    await dialog.getByText('Keep current').press('Enter');
    const target = id === 7 ? '#review-domains-8' : '#domain-status';
    assert.ok(await page.locator(target).evaluate(el => el === document.activeElement));
  }
});
