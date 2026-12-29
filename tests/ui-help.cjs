const assert = require('node:assert/strict');
const { after, before, test } = require('node:test');
const { chromium } = require('playwright-core');

// The tests share one browser. Each page has its own browser context.
let browser;
before(async () => { browser = await chromium.launch({ channel: 'chrome' }); });
after(() => browser?.close());

async function appPage(t) {
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(3000);
  await page.setContent('<!doctype html><body></body>');
  const assets = 'src/mem_construct/ui/interface/static';
  await page.addStyleTag({ path: assets + '/ui.css' });
  await page.addScriptTag({ path: assets + '/app.js' });
  // Each test sets the catalog of its page. The server of a test answers other requests,
  // so a fresh read of the catalog returns the catalog that the test set.
  await page.evaluate(() => {
    const read = loadCatalog;
    loadCatalog = async refresh => state.catalog || read(refresh);
  });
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
      domains_catalog_changed: index < 19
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
  assert.match(await page.locator('.task-table .row-meta').first().innerText(), /4 memories recalled$/);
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

test('Switching detail sections keeps the tabs in place near the bottom of the page', async t => {
  const page = await appPage(t);
  await page.addStyleTag({ content: 'main { padding-top: 900px } section[aria-label="Summary"] { min-height: 1200px }' });
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 740 });
    for (const memory of [true, false]) {
      await page.evaluate(memory => {
        state.catalog = { domains: [] };
        const detail = memory
          ? recordDetail({ id: 1, status: 'active', scopes: '[]', text: 'Claim.', evidence: 'Test.' }, () => {})
          : taskDetail({ id: 'task', delivered: [], agent: 'codex' }, () => {});
        document.body.replaceChildren(h('main', {}, detail));
      }, memory);
      const tabs = page.locator('.task-tabs');
      await tabs.evaluate(node => window.scrollBy(0, node.getBoundingClientRect().top - 100));
      const before = await tabs.boundingBox();
      await tabs.locator('button').nth(1).click();
      assert.equal((await tabs.boundingBox()).y, before.y);
      await tabs.locator('button').first().press('Enter');
      assert.equal((await tabs.boundingBox()).y, before.y);
    }
  }
});

test('Memories show evidence below the selected row without narrowing the list', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [{ id: 'billing', name: 'Billing' }], kinds: ['rule'] };
    state.recordTab = 'all';
    state.preferences = { memorySort: 'id' };
    const records = Array.from({ length: 22 }, (_, i) => ({
      id: 1000 + i, status: 'active', kind: 'rule', scopes: i === 21 ? '["unknown"]' : '["billing"]', scopes_catalog_changed: i !== 20,
      source_removed: i === 21, source_lines: [{ path: 'README.md', line: 'Retry once.', state: 'removed', commit: 'abc123' }],
      deliveries: i, last_recalled: '2026-12-15 18:30:00', evidence: 'The refund export test passed.',
      proof: 'Verified in the billing test suite.', review_history: [],
      text: i === 0 ? 'Keep the original payment reference and transaction date when a refund request times out during a retry on a device with an intermittent network connection and the server has already processed the first request.'
        : 'Applies when the export runs. List each transaction once. Keep the original reference.\nExceptions: Reversals.'
    }));
    state.judge = 'Codex';
    const lines = records.at(-1).source_lines;
    const line = 'Retry only once before asking for confirmation.';
    projectApi = async path => path.endsWith('/source-changes') ? {
      head: 'def456', lines, changes: [{ ...lines[0], diff: ['-Retry once.', '+' + line],
        suggestions: [{ path: 'README.md', line }] }],
    } : path.endsWith('/review') ? {} : path === 'preferences' ? {} : records;
    document.body.append(h('main', {}, await recordsView()));
  });
  const select = page.locator('.memory-table thead #select-all');
  const first = page.locator('.memory-table tbody tr').first();
  const evidence = 'The refund export test passed.';
  for (const width of [1280, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    assert.ok(await select.isVisible());
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    assert.equal(await first.locator('.row-meta code').evaluate(el => {
      const range = document.createRange();
      range.selectNodeContents(el);
      return range.getClientRects().length;
    }), 1);
    assert.ok(await first.locator('.record-claim').evaluate(el =>
      el.scrollHeight > el.clientHeight && el.clientHeight <= 2 * parseFloat(getComputedStyle(el).lineHeight) + 1));
    assert.ok(!(await first.innerText()).includes(evidence));
  }
  const firstId = first.locator('.row-meta code');
  await page.getByLabel('Sort by').selectOption({ label: 'Newest first' });
  assert.equal(await firstId.innerText(), '#1021');
  await page.getByLabel('Sort by').selectOption({ label: 'Oldest first' });
  assert.equal(await firstId.innerText(), '#1000');
  await page.getByLabel('Sort by').selectOption('deliveries');
  assert.equal(await firstId.innerText(), '#1021');
  assert.match(await first.innerText(), /21 recalls/);
  assert.ok(await first.getByText('Source changed').isVisible());
  await select.click();
  assert.equal(await page.locator('.memory-table input:checked').count(), 22);
  assert.ok(await first.locator('input').isChecked());
  await select.click();
  assert.equal(await page.getByText('Saved filters').count(), 0);
  assert.ok(await page.getByRole('search').getByLabel('Sort by').isVisible());
  const toggle = first.locator('.row-expand');
  const detail = page.locator('#record-detail-1021');
  for (const width of [1440, 980, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    assert.equal(await first.locator('.record-claim').innerText(), 'List each transaction once.');
    assert.equal(await first.locator('.evidence-preview').innerText(), 'Applies when the export runs.');
    assert.doesNotMatch(await first.innerText(), /Keep the original|Reversals|Verified with proof|Last recalled/);
    const before = await first.boundingBox();
    await toggle.press('Enter');
    assert.equal((await first.boundingBox()).width, before.width);
    assert.ok(await detail.evaluate(row => row.previousElementSibling.matches('tr.open')));
    assert.ok((await detail.innerText()).includes(evidence));
    assert.match(await detail.innerText(), /Keep the original reference/);
    assert.match(await detail.innerText(), /Exceptions: Reversals/);
    assert.ok(await first.locator('.evidence-preview').isHidden());
    const tabs = detail.getByRole('group', { name: 'Memory details' }).getByRole('button');
    assert.deepEqual(await tabs.allTextContents(), ['Summary', 'Verification', 'Related', 'History']);
    assert.ok(await detail.getByText('Save my proof').isHidden());
    const rows = await tabs.evaluateAll(items => items.map(item => item.offsetTop));
    assert.equal(new Set(rows).size, width === 320 ? 2 : 1);
    for (const [index, label] of ['Summary', 'Verification', 'Related', 'History'].entries()) {
      await tabs.nth(index).press('Enter');
      assert.equal(await tabs.nth(index).getAttribute('aria-pressed'), 'true');
      assert.equal(await detail.locator(':scope > td > div > section:visible').getAttribute('aria-label'), label);
      assert.ok(await detail.getByText('Edit', { exact: true }).isVisible());
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      if (label === 'Verification') {
        await detail.getByRole('button', { name: 'Verify against code' }).waitFor();
        assert.ok(await detail.getByRole('button', { name: 'Use in editor' }).isVisible());
        assert.equal(await detail.locator('.source-diff .removed').textContent(), '-Retry once.');
        assert.equal(await detail.locator('.source-diff .added').textContent(), '+Retry only once before asking for confirmation.');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
        if (!(await detail.getByText('Save my proof').isVisible())) { await detail.getByText('I checked this myself').click(); }
        assert.ok(await detail.getByText('Agents still receive the claim and example as they are now, with a warning.').isVisible());
        await detail.getByLabel('What did you verify?').fill('I checked the export.');
      }
    }
    await tabs.nth(1).click();
    await first.locator('input').check();
    assert.equal(await detail.getByLabel('What did you verify?').inputValue(), 'I checked the export.');
    assert.ok(await detail.getByText('Save my proof').isVisible());
    await first.locator('input').uncheck();
    for (const label of ['Active', 'Unclassified']) {
      const badge = first.getByText(label, { exact: true });
      assert.ok(await badge.evaluate(el => el.clientHeight < 2 * parseFloat(getComputedStyle(el).lineHeight)));
    }
    await toggle.press('Space');
    assert.ok(await detail.isHidden());
    assert.ok(await toggle.evaluate(el => el === document.activeElement));
  }
  await first.locator('.record-claim').click();
  await page.locator('#record-toggle-1020').click();
  assert.ok(await detail.isHidden());
  assert.ok(await page.locator('#record-detail-1020').isVisible());
  assert.ok(await page.locator('#record-toggle-1020').evaluate(button => {
    const rect = button.getBoundingClientRect();
    return button.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
  }));
  const sort = page.getByLabel('Sort by');
  const search = page.getByPlaceholder('Claim, evidence, proof, or example');
  assert.equal((await sort.boundingBox()).y, (await page.getByLabel('Status').boundingBox()).y);
  await page.getByRole('button', { name: 'Active 22' }).click();
  assert.equal((await sort.boundingBox()).width, (await search.boundingBox()).width);
  assert.ok(await first.getByText('Source changed').isVisible());
  assert.ok(await first.getByText('Active', { exact: true }).isHidden());
  assert.ok(await page.locator('.memory-table tr.selectable').nth(1).locator('[data-label="Status"]').isHidden());
});

test('Domain changes stay readable and keyboard accessible on narrow screens', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'attention';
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
    assert.equal(await page.locator('tr.detail:visible').count(), 0);
    assert.deepEqual(await dialog.locator('li strong').allTextContents(), ['Refunds', 'Shipping', 'Billing']);
    assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    await page.keyboard.press('Escape');
    assert.ok(await dialog.isHidden());
    assert.ok(await review.evaluate(el => el === document.activeElement));
  }
  // One reason repeats the whole list, so its filter stays hidden.
  assert.equal(await page.getByRole('button', { name: /^Domain suggestions/ }).count(), 0);
  for (const id of [7, 8]) {
    await page.locator('#review-domains-' + id).press('Enter');
    await dialog.getByText('Keep current').press('Enter');
    const target = id === 7 ? page.locator('#review-domains-8') : page.getByRole('button', { name: 'Needs attention 0' });
    assert.ok(await target.evaluate(el => el === document.activeElement));
  }
});

test('A domain suggestion stays apart from the text of the memory', async t => {
  const page = await appPage(t);
  await page.evaluate(() => {
    state.catalog = { domains: [{ id: 'extension', name: 'Chrome extension' }] };
    window.calls = [];
    api = async (path, { body }) => { calls.push(body.scopes); };
    document.body.append(h('div', { id: 'status' }));
    domainSuggestionDialog({
      id: 5, status: 'active', scopes: '["extension"]',
      text: 'Configure `extension` as a background domain. Keep `platform` as a background domain.',
      domain_review: { status: 'differs', suggestions: [] }
    }, async () => { calls.push('reload'); }, 'none', { next: () => { calls.push('next'); return true; } });
  });
  const dialog = page.getByRole('dialog');
  assert.match(await dialog.locator('.domain-changes').innerText(), /Remove\s+Chrome extension/);
  const quote = dialog.locator('blockquote');
  assert.deepEqual(await quote.locator('code').allTextContents(), ['extension', 'platform']);
  // The suggestion comes first, so the text of the memory does not read as the suggestion.
  assert.ok((await dialog.locator('.domain-changes').boundingBox()).y < (await quote.boundingBox()).y);
  assert.equal(await dialog.locator('button.primary').innerText(), 'Keep current');
  await page.setViewportSize({ width: 320, height: 740 });
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  for (const name of ['Skip', 'Make unclassified', 'Keep current', 'Cancel']) {
    assert.ok(await dialog.getByRole('button', { name }).evaluate(button => button.scrollWidth <= button.clientWidth));
  }
  await dialog.getByRole('button', { name: 'Make unclassified' }).click();
  await dialog.waitFor({ state: 'detached' });
  assert.deepEqual(await page.evaluate(() => calls), [['unknown'], 'reload', 'next']);
});

test('The question about the background module check keeps its answers together', async t => {
  const page = await appPage(t);
  await page.evaluate(() => {
    state.judge = 'Claude';
    state.preferences = {};
    const modules = { uncovered_modules: ['src/sample/modules/orders_write/domain/operation.py'],
      suggestions: {}, errors: {}, stale_module_aliases: [], stale_shared_modules: [], placed: [], count: 1 };
    document.body.append(h('main', {}, modulesTab(modules, { domains: [{ id: 'orders', name: 'Orders' }] }, 'example')));
  });
  const question = page.getByRole('group', { name: 'Let Claude suggest domains in the background?' });
  for (const width of [1280, 1000, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 740 });
    const [on, off] = await Promise.all(['Turn on', 'Keep off'].map(name => question.getByRole('button', { name }).boundingBox()));
    assert.equal(on.y, off.y);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }
});

test('A domain change of the judge stays compact and does not open the memory', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [{ id: 'integration', name: 'Clinic integration' }, { id: 'access', name: 'Clinic internal API access' },
      { id: 'writes', name: 'Clinic write operations' }, { id: 'patients', name: 'Patients' }], kinds: ['fact'] };
    state.judge = 'Codex';
    state.recordTab = 'active';
    const record = { status: 'active', kind: 'fact', deliveries: 6,
      text: 'The referral endpoint accepts a source, a clinic and notes without a name, and returns the ID of the new referral.' };
    const records = [
      { ...record, id: 35, scopes: '["access","writes","patients"]', automatic_domains: { previous: ['integration', 'patients'], reasons: {
        access: 'The record specifies internal POST endpoints, the clinic binding and the response validation.',
        writes: 'The record documents referral creation, patient linking, verification and cleanup.',
        patients: 'The record links a patient.' } } },
      { ...record, id: 34, scopes: '["patients"]' }];
    globalThis.calls = [];
    projectApi = async path => { if (path.includes('/domains/')) { calls.push(path); } return records; };
    document.body.append(h('main', {}, await recordsView()), h('div', { id: 'status' }));
  });
  const cell = page.locator('tr.selectable td[data-label="Domains"]').first();
  assert.deepEqual(await cell.locator('.tag').allInnerTexts().then(all => all.map(item => item.replace(/\s+/g, ' '))),
    ['+ Added: Clinic internal API access', '+ Added: Clinic write operations', 'Patients', '− Removed: Clinic integration']);
  const why = cell.locator('summary');
  const reason = cell.getByText('The record links a patient.');
  for (const width of [1280, 1000, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 760 });
    assert.ok(await reason.isHidden());
    const [undo, keep] = await Promise.all(['Undo', 'Keep'].map(name =>
      cell.getByRole('button', { name: `${name} the domain change of memory 35` }).boundingBox()));
    assert.equal(undo.y, keep.y);
    await why.click();
    assert.ok(await reason.isVisible());
    assert.equal(await page.locator('tr.detail:visible').count(), 0);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    await why.press('Enter');
  }
  // A repaint keeps the reasons as the user left them.
  await why.click();
  await page.getByRole('checkbox', { name: 'Select memory 34' }).click();
  assert.ok(await reason.isVisible());
  await why.click();
  await page.evaluate(() => state.repaintDomains(null));
  assert.ok(await reason.isHidden());
  assert.ok(await why.evaluate(node => node === document.activeElement));
  // Another project can use the same memory ID, and each memory keeps its own state.
  await why.click();
  const open = () => page.evaluate(() => {
    const record = { id: 35, status: 'active', scopes: '["access"]', automatic_domains: { previous: [], reasons: { access: 'Why' } } };
    const isOpen = item => domainChange(item, () => {})[1].querySelector('details').open;
    const own = [isOpen(record), isOpen({ ...record, id: 34 })];
    const digest = state.digest;
    state.digest = 'other';
    own.push(isOpen(record));
    state.digest = digest;
    return own;
  });
  assert.deepEqual(await open(), [true, false, false]);
  // A check that waits, runs or has a result replaces the whole change in the row.
  const parts = await page.evaluate(() => {
    const record = { id: 35, status: 'active', text: 'Claim', scopes: '["access"]',
      automatic_domains: { previous: ['integration'], reasons: { access: 'Why' } } };
    const count = (item, step) => {
      state.revalidation = step ? { digest: state.digest, steps: new Map([[35, step]]), agrees: new Map() } : null;
      const table = recordTable([item], () => {});
      state.revalidation = null;
      return [table.querySelectorAll('.tag.domain-add, .tag.domain-remove').length, table.querySelectorAll('.judge-change').length];
    };
    return [count(record), count(record, 'waiting'), count(record, 'running'),
      count({ ...record, domain_review: { status: 'differs', suggestions: [] } }),
      count({ ...record, domain_review: { status: 'failed', suggestions: [], error: 'Timeout.' } })];
  });
  assert.deepEqual(parts, [[2, 1], [0, 0], [0, 0], [0, 0], [0, 0]]);
  await cell.getByRole('button', { name: /^Undo/ }).click();
  assert.deepEqual(await page.evaluate(() => calls), ['records/35/domains/undo']);
});

test('A long domain check keeps the focus on Stop and leaves the focused row visible', async t => {
  const page = await appPage(t);
  await page.setViewportSize({ width: 320, height: 740 });
  await page.evaluate(async () => {
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'active';
    const records = Array.from({ length: 30 }, (_, id) => ({
      id, status: 'active', kind: 'rule', scopes: '["Billing"]', text: 'Keep the original reference.',
      scopes_catalog_changed: id > 0, missing_domains: id ? [] : ['Billing'],
    }));
    projectApi = async () => records;
    window.checks = 0;
    api = () => new Promise(resolve => { window.checks++; window.finish = () => resolve({ review: { status: 'agrees' } }); });
    document.body.append(h('main', {}, await recordsView()));
  });
  const uncovered = button => {
    button.focus();
    const rect = button.getBoundingClientRect();
    return button.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
  };
  await page.locator('#record-toggle-29').focus();
  assert.ok(await page.locator('#record-toggle-15').evaluate(uncovered));
  await page.getByText('Select all (30)').click();
  await page.locator('#record-toggle-29').focus();
  assert.ok(await page.locator('#record-toggle-15').evaluate(uncovered));
  await page.getByText('Clear selection').click();
  await page.getByText('Revalidate 30 memories').click();
  const stop = page.getByRole('button', { name: 'Stop' });
  await stop.focus();
  await page.evaluate(() => finish());
  await page.getByText('checked 1 of 30').waitFor();
  assert.ok(await stop.evaluate(el => el === document.activeElement));
  const tab = page.getByRole('button', { name: 'Active 30' });
  await tab.click();
  await page.evaluate(() => finish());
  await page.getByText('checked 2 of 30').waitFor();
  assert.ok(await tab.evaluate(el => el === document.activeElement));
  await page.getByLabel('Select memory 15', { exact: true }).check();
  const exportSelected = page.getByRole('button', { name: 'Export selected' });
  await exportSelected.focus();
  await page.evaluate(() => finish());
  await page.getByText('checked 3 of 30').waitFor();
  assert.ok(await exportSelected.evaluate(el => el === document.activeElement));
  await stop.press('Enter');
  const toggle = page.locator('#record-toggle-15');
  await toggle.focus();
  await page.evaluate(() => finish());
  await stop.waitFor({ state: 'detached' });
  await page.evaluate(() => new Promise(requestAnimationFrame));
  assert.ok(await toggle.evaluate(el => el === document.activeElement));
  assert.equal(await page.evaluate(() => window.checks), 4);
});

test('A domain check shows results live and opens each suggestion for review', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.preferences = { memorySort: 'id' };
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'active';
    // Each read returns new objects, as the API does.
    const stored = Array.from({ length: 6 }, (_, id) => ({
      id, status: 'active', kind: 'rule', scopes: '["Billing"]', text: 'Keep reference ' + id + '.',
      record_version: 'v1', scopes_catalog_changed: true,
    }));
    const read = () => structuredClone(stored);
    window.decisions = [];
    projectApi = async () => {
      const rows = read();
      if (window.holdRead) { await new Promise(resolve => { window.releaseRead = resolve; }); }
      return rows;
    };
    api = async path => {
      const [, , , id, action, step] = path.split('/');
      const record = stored[Number(id)];
      if (step === 'revalidate') {
        const review = await new Promise(resolve => { window.answer = resolve; });
        if (review.status === 'agrees') { record.scopes_catalog_changed = false; } else { record.domain_review = review; }
        return { review: structuredClone(review) };
      }
      window.decisions.push([Number(id), step || action]);
      record.domain_review = null;
      record.scopes_catalog_changed = false;
    };
    document.body.append(h('main', {}, await recordsView()), h('div', { id: 'status' }));
  });
  const rows = page.locator('.memory-table tr.selectable');
  const dialog = page.getByRole('dialog');
  const checked = n => page.getByText(`Codex checked ${n} of 6`).waitFor();
  const answer = status => page.evaluate(value => answer({ status: value, suggestions: [{ id: 'Refunds', reason: 'Retries.' }] }), status);
  await page.getByText('Revalidate 6 memories').click();
  await answer('agrees');
  await checked(1);
  assert.equal(await rows.getByText('Catalog changed').count(), 5);
  assert.ok(await page.getByRole('button', { name: 'Needs attention 0' }).isVisible());
  for (const n of [2, 3, 4]) {
    await answer('differs');
    await checked(n);
  }
  assert.ok(await page.getByText('1 agreed · 3 with suggestions').isVisible());
  assert.equal(await page.getByRole('progressbar').evaluate(bar => bar.value), 4);
  for (const [width, height] of [[320, 740], [640, 320], [768, 1024], [1280, 800]]) {
    await page.setViewportSize({ width, height });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }

  await page.getByText('Review 3 suggestions').click();
  await dialog.getByText('Memory #1').waitFor();
  await page.setViewportSize({ width: 320, height: 740 });
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  for (const label of ['Cancel', 'Skip', 'Keep current', 'Apply changes']) {
    assert.ok(await dialog.getByText(label, { exact: true }).evaluate(button => {
      const rect = button.getBoundingClientRect();
      return button.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
    }));
  }
  await dialog.getByText('Skip').click();
  await dialog.getByText('Memory #2').waitFor();
  // A result arrives while the page reads the records again after a decision.
  await page.evaluate(() => { window.holdRead = true; });
  await dialog.getByText('Apply changes').click();
  await page.waitForFunction(() => window.releaseRead);
  // The dialog covers the old suggestions until the list is current.
  assert.equal(await dialog.count(), 1);
  assert.ok(await dialog.getByText('Apply changes').isDisabled());
  await answer('differs');
  await checked(5);
  await page.evaluate(() => { window.holdRead = false; releaseRead(); });
  await dialog.getByText('Memory #3').waitFor();
  assert.ok(await page.locator('#review-domains-4').isVisible());
  await dialog.getByText('Keep current').click();
  await dialog.getByText('Memory #4').waitFor();
  assert.ok(await dialog.getByText('Skip').isVisible());
  await answer('failed');
  await page.getByText('Codex checked 6 of 6 memories: 1 agreed · 4 with suggestions · 1 failed.').waitFor();
  await dialog.getByText('Cancel').click();
  await page.waitForFunction(() => document.activeElement.id === 'review-suggestions');
  assert.deepEqual(await page.evaluate(() => window.decisions), [[2, 'scope'], [3, 'keep']]);
  assert.ok(await page.getByText('Review 2 suggestions').isVisible());
  assert.ok(await page.getByText('Retry failed (1)').isVisible());
  await page.getByText('Dismiss results').click();
  assert.equal(await page.getByText('Codex checked').count(), 0);
  assert.ok(await page.getByRole('button', { name: 'Active 6' }).evaluate(el => el === document.activeElement));
  // The failed check and the two open suggestions wait there.
  await page.getByRole('button', { name: 'Needs attention 3' }).click();
  assert.ok(await page.getByText('Review 2 suggestions').isVisible());
});

test('The suggestion queue offers only open decisions of the shown project', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.preferences = { memorySort: 'id' };
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'attention';
    const review = { status: 'differs', suggestions: [{ id: 'Refunds', reason: 'Retries.' }] };
    window.stored = [1, 2, 3, 4].map(id => ({
      id, status: id === 3 ? 'contradicted' : 'active', kind: 'rule', scopes: '["Billing"]', text: 'Keep reference ' + id + '.',
      record_version: 'v1', scopes_catalog_changed: true, domain_review: review,
    }));
    projectApi = async () => {
      const rows = structuredClone(stored);
      if (window.holdRead) {
        window.holdRead = false;
        await new Promise((resolve, reject) => { window.releaseRead = resolve; window.failRead = reject; });
      }
      return rows;
    };
    api = async path => {
      const record = stored.find(({ id }) => path.includes(`/records/${id}/`));
      if (path.endsWith('/revalidate')) { return { review: await new Promise(resolve => { window.answer = resolve; }) }; }
      record.domain_review = null;
      record.scopes_catalog_changed = false;
    };
    document.body.append(h('main', {}, await recordsView()), h('div', { id: 'status' }));
  });
  const dialog = page.getByRole('dialog');
  const review = count => page.getByRole('button', { name: `Review ${count}` });

  // The contradicted memory has no decision.
  await review('3 suggestions').click();
  await dialog.getByText('Memory #1').waitFor();
  // Another page replaces the list behind the dialog.
  await page.evaluate(() => { state.renderCount++; });
  await dialog.getByText('Skip').click();
  assert.equal(await dialog.count(), 0);

  // A memory that waits for a check leaves the queue.
  await page.getByLabel('Select memory 1', { exact: true }).check();
  await page.getByText('Revalidate selected').click();
  await review('2 suggestions').click();
  await dialog.getByText('Memory #2').waitFor();
  // The last check ends while the page reads the records after a decision.
  await page.evaluate(() => { window.holdRead = true; });
  await dialog.getByText('Keep current').click();
  await page.waitForFunction(() => window.releaseRead);
  await page.evaluate(() => {
    window.releaseFirst = releaseRead;
    window.holdRead = true;
    answer(stored[0].domain_review);
  });
  await page.getByText('Codex checked 1 of 1 memory').waitFor();
  // The read at the end of the run replaces the first read. The decision waits for it.
  await page.evaluate(() => new Promise(resolve => { releaseFirst(); setTimeout(resolve); }));
  assert.match(await dialog.innerText(), /Memory #2/);
  assert.ok(await dialog.getByText('Skip').isDisabled());
  await page.evaluate(() => releaseRead());
  await dialog.getByText('Memory #1').waitFor();

  // A failed read ends the review.
  await page.evaluate(() => { window.holdRead = true; window.releaseRead = null; });
  await dialog.getByText('Keep current').click();
  await page.waitForFunction(() => window.releaseRead);
  await page.evaluate(() => failRead(new Error('The read failed.')));
  await page.getByText('The read failed.').waitFor();
  assert.equal(await dialog.count(), 0);
});

test('A run keeps refused requests for a retry and protects changed memories', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'active';
    window.stored = [1, 2, 3].map(id => ({
      id, status: 'active', kind: 'rule', scopes: '["Billing"]', text: 'Keep reference ' + id + '.',
      record_version: 'v1', scopes_catalog_changed: true,
    }));
    const suggestion = { status: 'differs', suggestions: [{ id: 'Refunds', reason: 'Retries.' }] };
    stored[0].domain_review = suggestion;
    window.reads = 0;
    projectApi = async () => { window.reads++; return structuredClone(stored); };
    api = () => new Promise((resolve, reject) => {
      window.answer = review => resolve({ review });
      window.refuse = () => reject(new Error('The server refused.'));
    });
    document.body.append(h('main', {}, await recordsView()));
  });
  await page.getByText('Select all (3)').click();
  await page.getByText('Revalidate selected').click();
  await page.evaluate(() => refuse());
  await page.getByText('Codex checked 1 of 3').waitFor();
  // The user changes memory 2 while the judge reads its old content.
  await page.evaluate(async () => {
    stored[1].record_version = 'v2';
    document.querySelector('.memories').replaceWith(await recordsView());
    answer({ status: 'differs', suggestions: [{ id: 'Refunds', reason: 'Retries.' }] });
  });
  await page.getByText('Codex checked 2 of 3').waitFor();
  assert.equal(await page.locator('#review-domains-2').count(), 0);
  const reads = await page.evaluate(() => {
    stored[2].scopes_catalog_changed = false;
    answer({ status: 'agrees' });
    return window.reads;
  });
  await page.waitForFunction(before => window.reads > before, reads);
  await page.locator('tr.selectable:has(#record-toggle-3)').getByText('Catalog changed').waitFor({ state: 'detached' });
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve)));
  assert.ok(await page.getByText('The server refused.').isVisible());
  assert.ok(await page.getByText('Retry failed (1)').isVisible());
  // The store still has the earlier suggestion of memory 1.
  await page.getByText('Dismiss results').click();
  await page.getByRole('button', { name: /^Needs attention/ }).click();
  await page.getByText('Review 1 suggestion').waitFor();
});

test('A run recovers after a failed read and keeps a refused memory in the list', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'attention';
    // The suggestion is the only reason for attention.
    const stored = [{
      id: 1, status: 'active', kind: 'rule', scopes: '["Billing"]', text: 'Keep it.', record_version: 'v1',
      domain_review: { status: 'differs', suggestions: [{ id: 'Refunds', reason: 'Retries.' }] },
    }];
    projectApi = async () => {
      if (window.failReads) { throw new Error('The read failed.'); }
      return structuredClone(stored);
    };
    api = () => new Promise((resolve, reject) => { window.refuse = () => reject(new Error('The server refused.')); });
    document.body.append(h('main', {}, await recordsView()));
  });
  await page.getByText('Select all (1)').click();
  await page.getByText('Revalidate selected').click();
  await page.evaluate(() => { window.failReads = true; });
  await page.getByLabel('Kind').selectOption('rule');
  await page.getByText('The read failed.').waitFor();
  await page.evaluate(() => { window.failReads = false; refuse(); });
  await page.getByText('Retry failed (1)').waitFor();
  assert.ok(await page.getByText('The server refused.').isVisible());
});

test('A run updates the page that the user returned to', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'active';
    const stored = [{ id: 1, status: 'active', kind: 'rule', scopes: '["Billing"]', text: 'Keep it.', scopes_catalog_changed: true }];
    projectApi = async path => {
      if (!path.startsWith('records?')) { return {}; }
      const rows = structuredClone(stored);
      if (window.holdReads) { await new Promise(resolve => window.holdReads.push(resolve)); }
      return rows;
    };
    api = async () => {
      const review = await new Promise(resolve => { window.answer = resolve; });
      stored[0].scopes_catalog_changed = false;
      return { review };
    };
    document.body.append(h('main', {}, await recordsView()));
  });
  await page.getByText('Revalidate 1 memory').click();
  await page.evaluate(async () => document.querySelector('.memories').replaceWith(await recordsView()));
  await page.locator('#record-toggle-1').click();
  await page.evaluate(() => answer({ status: 'agrees' }));
  await page.getByRole('button', { name: 'Needs attention 0' }).waitFor();

  // A run that ends during the first load does not return a page without its table.
  const tables = await page.evaluate(async () => {
    const settle = () => new Promise(resolve => setTimeout(resolve));
    const run = startRevalidation([{ id: 1 }]);
    window.holdReads = [];
    const opening = recordsView();
    await settle();
    answer({ status: 'agrees' });
    await settle();
    const [first, ...later] = window.holdReads;
    window.holdReads = null;
    first();
    await settle();
    later.forEach(resolve => resolve());
    const view = await opening;
    await run;
    return view.querySelectorAll('.memory-toolbar').length;
  });
  assert.equal(tables, 1);
});

test('The new domain dialog keeps unsaved memory edits and restores focus', async t => {
  const page = await appPage(t);
  await page.evaluate(() => {
    state.catalog = { domains: [] };
    state.judge = 'Codex';
    window.writes = [];
    projectApi = async (path, options) => {
      if (path === 'catalog') { return state.catalog; }
      window.writes.push(path);
      return options.body;
    };
    memoryEditDialog({ id: 7, status: 'candidate', kind: 'fact', scopes: '["unknown"]' }, () => {});
  });
  const editor = page.getByRole('dialog', { name: 'Edit memory #7' });
  const shortcut = editor.getByText('+ New domain');
  const dialog = page.getByRole('dialog', { name: 'New domain' });
  await editor.getByLabel('Claim').fill('Unsaved claim.');
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 600 });
    await shortcut.press('Enter');
    assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
    await editor.getByText('Save changes').focus();
    assert.ok(await dialog.evaluate(el => el.contains(document.activeElement)));
    await page.keyboard.press('Escape');
    assert.ok(await dialog.isHidden());
    assert.ok(await shortcut.evaluate(el => el === document.activeElement));
  }
  await shortcut.click();
  await dialog.getByLabel('Domain ID').fill('audit');
  await dialog.getByLabel('Domain name').fill('Audit');
  await dialog.getByText('Create domain', { exact: true }).click();
  assert.equal(await editor.getByLabel('Claim').inputValue(), 'Unsaved claim.');
  assert.ok(await editor.getByRole('checkbox', { name: /Audit/ }).isChecked());
  await editor.getByText('Cancel').click();
  assert.deepEqual(await page.evaluate(() => window.writes), ['catalog/domains']);
  assert.equal(await page.evaluate(() => state.catalog.domains[0].id), 'audit');
});

test('A commit review applies only the decisions the user selected', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.preferences = { memorySort: 'id' };
    const commit = 'a'.repeat(40);
    const line = { path: 'rules.md', line: 'Round down.', state: 'removed', commit };
    const records = [1, 2, 3].map(id => ({
      id, status: 'active', text: 'Refund rule ' + id, source_removed: true, source_lines: [line, line], proposal_ready: true,
    }));
    records[0].drafts = [{ id: 87, text: 'Previous draft.', evidence: 'Old evidence.' }];
    window.requests = [];
    confirmRequest = async () => true;
    projectApi = async (path, options) => {
      if (path === 'catalog') { return { domains: [], kinds: [], source_batch_max: 6 }; }
      if (path.startsWith('records?')) { return records; }
      requests.push([path, options.body]);
      if (path.endsWith('/preview')) { return { records, token: 'preview', agent: 'Codex' }; }
      if (path.endsWith('/assess')) {
        return { decisions: ['keep', 'contradict', 'investigate'].map((action, index) => ({
          action, memory: index + 1, reason: 'See rules.md.', verification: 'Test rounding.',
          lines: index ? [] : [{ path: 'rules.md', line: 'Round refunds down.' }],
        })) };
      }
      return { 1: 1 };
    };
    state.recordTab = 'attention';
    document.body.append(h('main', {}, await recordsView()));
  });
  await page.getByText('Review source changes by commit (3)').click();
  const button = page.getByRole('button', { name: 'Review recommendations (3)' });
  assert.equal(await button.count(), 1);
  for (const width of [1280, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }
  await button.click();
  const dialog = page.getByRole('dialog');
  assert.equal(await dialog.getByRole('checkbox').count(), 2);
  assert.ok(await dialog.getByText('Approval also closes draft #87').isVisible());
  assert.ok(await dialog.getByText('Investigate further').isVisible());
  assert.ok(await dialog.getByText('rules.md: Round refunds down.').isVisible());
  for (const width of [1280, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  }
  assert.ok(await dialog.getByText('Apply selected (0)').isDisabled());
  await dialog.getByLabel('Apply to memory #1').check();
  await dialog.getByText('Apply selected (1)').click();
  await dialog.getByText('Applied 1 decision.').waitFor();
  assert.deepEqual(await page.evaluate(() => requests), [
    ['source-reviews/preview', { commit: 'a'.repeat(40), memories: [1, 2, 3] }],
    ['source-reviews/assess', { token: 'preview' }],
    ['source-reviews/apply', { token: 'preview', memories: [1], confirm_resolution: true }],
  ]);
});

test('Approve opens a single review for a linked draft and the approved revision link closes it', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    const commit = 'a'.repeat(40);
    const line = { path: 'rules.md', line: 'Round down.', state: 'removed', commit };
    state.catalog = { domains: [] };
    const draft = { id: 87, status: 'candidate', kind: 'rule', scopes: '[]', approval_needs_proof: true, text: 'Previous draft.', revision_of: 79,
      proposed_review: { accept: true, record_version: 'v1', evidence: 'Reviewed.' },
      source_lines: [line], source_removed: true };
    const original = { id: 79, drafts: [draft], text: 'Round down.', source_lines: [line] };
    window.requests = [];
    render = () => {};
    confirmRequest = async () => requests.length > 1;
    projectApi = async (path, options) => {
      if (path.endsWith('source-changes')) {
        return { lines: [line], changes: [{ ...line, diff: [], suggestions: [] }] };
      }
      if (path === 'records/79') { return { ...original, scopes: '[]' }; }
      requests.push([path, options.body]);
      if (path.endsWith('preview')) { return { records: [original], token: 'token', agent: 'Codex' }; }
      if (path.endsWith('assess')) {
        return { decisions: [{ action: 'revise', memory: 79, reason: 'New policy.', verification: 'Check the policy.',
          lines: [{ path: 'rules.md', line: 'Round up.' }], revision: { text: 'Round up.', evidence: 'New policy.' } }] };
      }
      return { 79: 88 };
    };
    document.body.append(candidateCard(draft, () => {}, () => {}));
  });
  assert.doesNotMatch(await page.locator('body').innerText(), /makes the memory active/);
  await page.getByText('Review with #79').click();
  await page.getByRole('button', { name: 'Approve', exact: true }).click();
  await page.getByLabel('Apply to memory #79').check();
  await page.getByText('Apply selected (1)').click();
  await page.getByText('Memory #88').click();
  assert.equal(await page.locator('dialog[open]').count(), 0);
  assert.deepEqual(await page.evaluate(() => requests), [
    ['source-reviews/preview', { commit: 'a'.repeat(40), memories: [79] }],
    ['source-reviews/preview', { commit: 'a'.repeat(40), memories: [79] }],
    ['source-reviews/assess', { token: 'token' }],
    ['source-reviews/apply', { token: 'token', memories: [79], confirm_resolution: true }],
  ]);
});

test('Needs attention counts each current case once and filters overlapping reasons', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.catalog = { domains: [], kinds: ['rule'] };
    state.preferences = {};
    state.digest = 'example';
    const project = { digest: state.digest, records: { active: 3, contradicted: 1, candidate: 1, forgotten: 1 } };
    state.projects = [project];
    const records = [
      { status: 'active', source_removed: true, check_failed: true, proposal_ready: true },
      // A catalog change alone needs no decision.
      { status: 'active', scopes_catalog_changed: true },
      { status: 'active', deliveries: 0 },
      { status: 'contradicted' },
      { status: 'candidate', source_removed: true },
      { status: 'forgotten', check_failed: true },
      { status: 'active', source_removed: true },
      { status: 'active', check_failed: true, check_reviewed: true },
      // A failed check alone needs no decision of the user.
      { status: 'active', check_failed: true },
      { status: 'active', check_failed: true, check_review_open: true },
    ].map((item, id) => ({ id: id + 1, text: 'Example ' + id, kind: 'rule', scopes: '[]', source_lines: [], ...item }));
    projectApi = async path => path.startsWith('attention') ? { records, version: 'one' } : path === 'preferences' ? {} : records;
    document.body.append(h('a', { 'data-count': 'attention' }), await recordsView());
    await refreshAttention(project);
    window.resolveAttention = async () => {
      records.splice(0, records.length);
      await refreshAttention(project, true);
    };
  });
  const badge = page.locator('[data-count=attention]');
  assert.equal(await badge.textContent(), '3');
  assert.equal(await page.getByRole('link', { name: '3 memories needing attention' }).getAttribute('href'), '#/example/records?attention=1');
  await page.getByRole('button', { name: 'Needs attention 3' }).click();
  const rows = page.locator('.memory-table tr.selectable');
  assert.equal(await rows.count(), 3);
  for (const [width, height] of [[320, 740], [640, 320], [768, 1024], [1280, 800]]) {
    await page.setViewportSize({ width, height });
    for (const label of ['Check reviews', 'Contradicted', 'Source reviews']) {
      await page.getByRole('button', { name: label + ' (1)' }).click();
      assert.equal(await rows.count(), 1);
    }
    assert.ok(await rows.getByText('Recommendation ready').isVisible());
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }
  await page.evaluate(async () => document.querySelector('.memories').replaceWith(await recordsView()));
  assert.equal(await rows.count(), 1);
  assert.ok(await rows.getByText('Recommendation ready').isVisible());
  await page.evaluate(() => resolveAttention());
  assert.equal(await badge.textContent(), '');
});

test('Verify against code shows progress and approves one recommendation', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.judge = 'Codex';
    state.catalog = { domains: [], kinds: ['rule'] };
    const commit = 'a'.repeat(40);
    const line = { path: 'rules.py', line: 'reject(provider)', state: 'removed', commit };
    const record = { id: 87, status: 'active', kind: 'rule', scopes: '[]', text: 'Reject other offices.', example: 'Office B is rejected.',
      proof: 'Accept other offices.', record_version: 'v1', source_removed: true, source_lines: [line], review_history: [] };
    window.posts = [];
    window.saved = [];
    say = message => { window.said = message; };
    refreshChrome = render = () => {};
    confirmRequest = async () => true;
    projectApi = async (path, options) => {
      if (path.endsWith('/source-changes')) { return { head: 'b', lines: [line], changes: [{ ...line, diff: [], suggestions: [] }] }; }
      if (path.endsWith('/preview')) {
        await new Promise(resolve => { window.prepare = resolve; });
        return { records: [record], saved: [], token: 'token', agent: 'Codex' };
      }
      if (path.endsWith('/assess')) {
        return { decisions: [{ memory: 87, action: 'revise', reason: 'The code accepts them.', verification: 'Run the test.',
          lines: [{ path: 'rules.py', line: 'accept(provider)' }],
          revision: { text: 'Accept other offices.', evidence: 'See rules.py.', example: 'Office B is accepted.', check: null } }] };
      }
      window.posts.push([path, options.body]);
      return { 87: 88 };
    };
    api = async (path, options) => { saved.push([path, options?.body]); return {}; };
    const reload = () => {};
    const table = h('table', {}, h('tbody', {}, h('tr', {}, h('td', {}, recordDetail(record, reload, [record], { id: 87, tab: 1 })))));
    document.body.append(h('main', {}, table));
  });
  const button = page.getByRole('button', { name: 'Verify against code' });
  await button.click();
  await page.getByText('Reading the commit…').waitFor();
  await page.evaluate(() => prepare());
  const dialog = page.getByRole('dialog');
  await dialog.getByText('Apply selected (1)').waitFor();
  assert.match(await dialog.innerText(), /Office B is accepted/);
  for (const width of [320, 1280]) {
    await page.setViewportSize({ width, height: 740 });
    assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  }
  await dialog.getByText('Apply selected (1)').click();
  await dialog.getByText('Applied 1 decision.').waitFor();
  assert.deepEqual((await page.evaluate(() => posts)).at(-1)[1].memories, [87]);
  await dialog.getByText('Close', { exact: true }).click();
  assert.ok(await button.isEnabled());

  await page.getByText('I checked this myself').click();
  await page.getByLabel('What did you verify?').fill('I read the code.');
  await page.getByText('Save my proof').click();
  await page.waitForFunction(() => window.said);
  const proof = (await page.evaluate(() => [...posts, ...saved])).find(([path]) => path.endsWith('/verify'));
  assert.equal(proof[1].example, null);
  assert.match(await page.evaluate(() => said), /saved the proof of memory #87\. Agents still receive the claim with a warning/);
});

test('A review that ends after the dialog closed refreshes the page', async t => {
  const page = await appPage(t);
  await page.evaluate(() => {
    state.digest = 'example';
    window.renders = 0;
    render = () => { window.renders++; };
    confirmRequest = async () => true;
    const record = { id: 1, text: 'Keep this rule.', source_lines: [] };
    projectApi = async path => {
      if (path.endsWith('preview')) { return { records: [record], token: 'token', agent: 'Codex' }; }
      return new Promise(resolve => { window.answer = () => resolve({ decisions: [{ action: 'investigate', memory: 1, reason: 'Unclear.', verification: 'Test it.', lines: [] }] }); });
    };
    reviewCommit(state.digest, 'abc123', [record]);
  });
  await page.getByRole('dialog').getByText('Close', { exact: true }).click();
  assert.equal(await page.evaluate(() => window.renders), 0);
  await page.evaluate(() => answer());
  await page.waitForFunction(() => window.renders === 1);
  assert.equal(await page.getByRole('dialog').count(), 0);
  // The answer can come after the dialog closes and before its close event. The page still refreshes once.
  await page.evaluate(() => {
    window.renders = 0;
    reviewCommit(state.digest, 'abc123', [{ id: 1, text: 'Keep this rule.', source_lines: [] }]);
  });
  await page.getByRole('dialog').waitFor();
  await page.evaluate(() => { document.querySelector('dialog').close(); answer(); });
  await page.waitForFunction(() => !document.querySelector('dialog'));
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 50)));
  assert.equal(await page.evaluate(() => window.renders), 1);
});

test('A saved recommendation cannot start a second review during approval', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    const records = [{ id: 1, text: 'Keep this rule.', source_lines: [] }];
    confirmRequest = () => { throw new Error('Unexpected request'); };
    projectApi = async path => {
      if (path.endsWith('preview')) { return { records, saved: [1], token: 'token' }; }
      if (path.endsWith('assess')) {
        return { decisions: [{ action: 'keep', memory: 1, lines: [{ path: 'rules.md', line: 'Keep this rule.' }] }] };
      }
      return new Promise((resolve, reject) => { window.finishApproval = resolve; window.failApproval = reject; });
    };
    await reviewCommit(state.digest, 'abc123', records);
  });
  await page.getByLabel('Apply to memory #1').check();
  await page.getByText('Apply selected (1)').click();
  assert.ok(await page.getByText('Request a fresh review').isDisabled());
  await page.evaluate(() => failApproval(new Error('Retry approval.')));
  await page.getByText('Retry approval.', { exact: true }).waitFor();
  assert.ok(await page.getByText('Request a fresh review').isEnabled());
  await page.getByText('Apply selected (1)').click();
  await page.evaluate(() => finishApproval({ 1: 1 }));
  await page.getByText('Applied 1 decision.').waitFor();
});

test('Attention polling backs off after errors and repaints only for later evidence changes', async t => {
  const page = await appPage(t);
  const result = await page.evaluate(async () => {
    state.digest = 'example';
    state.view = 'records';
    const project = { digest: state.digest, records: { active: 1 } };
    state.projects = [project];
    const signature = () => liveSignature([project]);
    const initial = signature();
    let calls = 0;
    let errors = 0;
    say = () => { errors++; };
    projectApi = async () => {
      calls++;
      if (calls < 3) { throw new Error('Temporary error.'); }
      return { records: [], version: 'v' + calls };
    };
    await refreshAttention(project);
    await refreshAttention(project);
    const immediate = calls;
    await refreshAttention(project, true);
    await refreshAttention(project, true);
    const loaded = signature();
    await refreshAttention(project, true);
    return { immediate, errors, initialPaint: initial === loaded, changed: loaded !== signature() };
  });
  assert.deepEqual(result, { immediate: 1, errors: 1, initialPaint: true, changed: true });
});

test('An investigation can wait, resume or use a clarification without approving the memory', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    window.calls = [];
    window.allow = false;
    window.confirmations = 0;
    render = () => {};
    confirmRequest = async () => { confirmations++; return window.allow; };
    const records = [{ id: 87, text: 'Keep this rule.', source_lines: [] }];
    projectApi = async (path, options) => {
      calls.push([path, options.body]);
      if (path.endsWith('preview')) {
        return { records, saved: options.body.resume ? [] : [87], token: 'token', agent: 'Codex' };
      }
      return { decisions: [{ action: 'investigate', memory: 87, reason: 'Unclear.', verification: 'Check the boundary.', lines: [] }] };
    };
    window.reopen = () => reviewCommit(state.digest, 'abc123', records);
    await reopen();
  });
  const button = name => page.getByRole('button', { name, exact: true });
  assert.equal(await button('Apply selected (0)').count(), 0);
  await button('Keep for later').click();
  assert.equal(await page.locator('dialog[open]').count(), 0);
  await page.evaluate(() => reopen());
  await button('Investigate in Codex').click();
  assert.equal(await page.evaluate(() => calls.at(-1)[1].resume), 'token');
  await button('Clarify requirement').click();
  const field = page.getByLabel('What should happen?');
  await field.fill('Only use the selected office.');
  for (const [width, height] of [[320,740],[640,320],[768,1024],[1280,800]]) {
    await page.setViewportSize({ width, height });
    assert.ok(await page.locator('dialog[open]').evaluate(el => el.scrollWidth <= el.clientWidth));
  }
  await button('Preview updated request').click();
  assert.equal(await field.inputValue(), 'Only use the selected office.');
  assert.equal(await page.evaluate(() => calls.at(-1)[1].clarification), 'Only use the selected office.');
  await page.evaluate(() => { window.allow = true; });
  await button('Preview updated request').click();
  await button('Keep for later').waitFor();
  assert.equal(await page.locator('dialog[open]').count(), 1);
  assert.equal(await page.evaluate(() => calls.filter(([path]) => path.endsWith('apply')).length), 0);
  await page.evaluate(() => {
    const original = projectApi;
    projectApi = (...args) => new Promise(resolve => { window.release = () => resolve(original(...args)); });
  });
  await button('Investigate in Codex').click();
  await button('Close').click();
  await page.evaluate(() => release());
  assert.equal(await page.evaluate(() => confirmations), 3);
});

test('Recall preview separates its sections and keeps labels compact', async t => {
  const page = await appPage(t);
  await page.setViewportSize({ width: 1200, height: 900 });
  await page.evaluate(() => {
    projectApi = async () => ({
      scopes: ['refunds'], source: 'rules', size: 228, budget: 2048, delivery: [{ id: 2 }], omitted: 1,
      ranking: [{ id: 2, text: 'Use `int()` for refunds.', key: [0, 2.7], selected: true, reason: 'The memory met the rules.' }]
    });
    document.body.append(recallView());
  });
  await page.fill('textarea', 'When does a refund expire?');
  await page.click('text=Preview recall');
  const card = page.locator('.recall-preview .result');
  await card.waitFor();
  assert.ok((await card.locator('.tag').first().boundingBox()).width < 100);
  assert.equal(await card.locator('a code').innerText(), 'int()');
  assert.match(await page.locator('.recall-preview').innerText(), /1 other memory is hidden\./);
  const facts = await page.locator('.recall-preview > *').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect()).map(box => [box.top, box.bottom]));
  assert.ok(facts.slice(1).every(([top], i) => top - facts[i][1] >= 12));
});

test('A tidy-up plan says the effect of each change and keeps its action in view', async t => {
  const page = await appPage(t);
  await page.evaluate(() => {
    const names = { calls: 'Calls', usage: 'Usage', hours: 'Clinic hours', groups: 'Organizations', old: 'Old calls', legacy: 'Legacy' };
    state.catalog = { domains: Object.entries(names).map(([id, name]) => ({ id, name, aliases: { legacy: ['old usage'], old: ['old dialer'] }[id] || [] })) };
    state.digest = 'example';
    state.preferences = {};
    const pair = (id, domain, other, alias) => ({ id, kind: 'keep_overlap', risk: 'safe',
      reason: 'No recent task got both domains for these terms.', overlaps: [{ domain, alias, also_labels: other }] });
    const plan = { token: 'one', created: '2026-01-02T03:04:05+00:00', judge: 'Claude', recent: 200, catalog_version: 'v1',
      tasks: 200, problems: [], refused: [], unanswered: [], unread_pairs: 0, items: [
        { id: 't1', kind: 'aliases', risk: 'safe', domain: 'calls', add_aliases: ['phone call', 'dialer'], drop_aliases: [], reason: '15 active memories but no matches.' },
        pair('t2', 'hours', 'groups', 'organization_clinic_identifier'), pair('t3', 'calls', 'usage', 'call meter'),
        pair('t8', 'usage', 'hours', 'hour meter'), pair('t9', 'groups', 'usage', 'group meter'),
        { id: 't4', kind: 'remove', risk: 'review', domain: 'legacy', reason: 'No memories, lookups or files.' },
        { id: 't5', kind: 'foreground', risk: 'review', domain: 'usage', reason: 'Matches mostly alone.' },
        { id: 't6', kind: 'merge', risk: 'review', domain: 'old', merge_into: 'calls', memories: 3, reason: 'Both hold calls.' },
        { id: 't7', kind: 'split', risk: 'advice', domain: 'groups', reason: 'It holds two features.' }] };
    const tab = tidyTab({ plan, run: { running: false, error: null } }, { digest: 'example', judge: 'Claude', catalogVersion: 'v1',
      tasks: new Map(), stillShown: () => true });
    document.body.append(h('section', { class: 'domain-health' }, h('section', { class: 'domain-content' }, tab.nodes())));
  });
  const apply = page.getByRole('button', { name: /^Apply/ });
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 700 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    const box = await apply.boundingBox();
    assert.ok(box.y + box.height <= 700, 'The action is in view at the top of the plan');
  }
  assert.equal(await page.getByRole('status').textContent(), '5 of 8 selected');
  // The bar has one row, and the status line of the page does not cover it.
  assert.ok((await page.locator('.tidy-bar').boundingBox()).height < 700 * 0.12);
  // A row is one line and its reason until the user opens its details.
  await page.setViewportSize({ width: 1280, height: 700 });
  const heights = await page.locator('.tidy-row').evaluateAll(rows => rows.map(row => row.getBoundingClientRect().height));
  assert.ok(heights.every(height => height < 72), String(heights));
  // Each box is in the middle of the first line of its title.
  const offsets = await page.locator('.tidy-line > label').evaluateAll(labels => labels.map(label => {
    const [box, title] = [...label.children].map(node => node.getBoundingClientRect());
    return Math.abs(box.top + box.height / 2 - title.top - title.height / 2);
  }));
  assert.ok(offsets.every(offset => offset <= 1.5), String(offsets));
  await page.setViewportSize({ width: 320, height: 700 });
  for (const row of await page.locator('.tidy-more > summary').all()) { await row.click(); }
  // A removal and a merge name the terms of the domain that leaves the catalog.
  assert.match(await page.locator('.tidy-row', { hasText: 'Merge the Old calls' }).locator('.tidy-line').innerText(), /old dialer[^]*3 memories move/);
  assert.match(await page.locator('.tidy-row', { hasText: 'Remove the Legacy domain' }).locator('.tidy-line').innerText(), /old usage/);
  // The bar does not cover a control that gets the focus from the keyboard.
  const last = page.getByRole('button', { name: 'Review the change: Merge the Old calls domain into Calls' });
  await page.evaluate(() => scrollTo(0, 0));
  await last.focus();
  const [focused, bar] = [await last.boundingBox(), await page.locator('.tidy-bar').boundingBox()];
  assert.ok(focused.y + focused.height <= bar.y);
  // One row holds the safe changes. Its box follows the boxes of the changes.
  const all = page.getByRole('checkbox', { name: '5 safe changes' });
  const pair = page.getByRole('checkbox', { name: 'Keep the shared terms of Calls and Usage' });
  assert.ok(await all.isChecked());
  await pair.uncheck();
  assert.equal(await all.evaluate(node => node.indeterminate), true);
  assert.equal(await apply.innerText(), 'Apply 4 changes');
  await all.check();
  assert.ok(await pair.isChecked());
  await all.uncheck();
  assert.ok(await apply.isDisabled());
});

test('Each column of the domain table describes itself on hover', async t => {
  const page = await appPage(t);
  await page.evaluate(() => document.body.append(domainHistory(
    { api: { active: 3, lookups: 2, hits: 1, hidden: 4 }, web: { active: 0, lookups: 2, hits: 2, hidden: 0 } },
    { domains: [{ id: 'api', name: 'API', background: true, aliases: Array.from({ length: 10 }, (_, n) => 'term ' + n) },
      { id: 'web', name: 'Web', description: 'The pages.' }] }, 'project', null, () => {})));
  const headers = await page.locator('thead th').evaluateAll(nodes => nodes.map(node => [node.textContent, node.title]));
  const phrases = { 'Domain': /groups its memories/, 'Description and terms': /names in a prompt/, 'Active memories': /confirmed memories/,
    'Lookups': /first prompt lookup.*returned a memory/, 'Hidden matches': /only its priority to foreground/ };
  assert.deepEqual(headers.map(([label]) => label), Object.keys(phrases));
  for (const [label, title] of headers) { assert.match(title, phrases[label]); }
  // The lookups with memories show only when they differ.
  assert.deepEqual(await page.locator('td.n').evaluateAll(nodes => nodes.map(node => [node.dataset.label, node.textContent])),
    [['Active memories', '3'], ['Lookups', '21 with memories'], ['Hidden matches', '4'],
      ['Active memories', '0'], ['Lookups', '2'], ['Hidden matches', '—']]);
  const rows = page.locator('tbody tr');
  assert.match(await rows.nth(1).innerText(), /No active memories[^]*The pages\./);
  assert.ok(await rows.nth(0).getByText('No active memories').isHidden());
  // The row shows the first terms, and the user can open the others.
  assert.equal(await page.locator('.domain-terms code:visible').count(), 3);
  await page.getByText('7 more').click();
  assert.equal(await page.locator('.domain-terms code:visible').count(), 10);
  assert.match(await page.getByText('Background').getAttribute('title'), /only when no foreground domain matches/);
});

test('The domain table sorts and filters its rows in place', async t => {
  const page = await appPage(t);
  const draw = () => page.evaluate(() => document.body.replaceChildren(domainHistory(
    { b: { active: 1, lookups: 9, hits: 9, hidden: 0 }, a: { active: 5, lookups: 0, hits: 0, hidden: 0 }, c: { active: 0, lookups: 3, hits: 3, hidden: 0 } },
    { domains: [{ id: 'b', name: 'Billing', aliases: ['invoice', 'refund', 'tax', 'receipt'] }, { id: 'a', name: 'Agenda', description: 'Visits and refunds.' }, { id: 'c', name: 'calls' }] },
    'project', null, () => {})));
  await draw();
  const names = () => page.locator('tbody tr:visible th a').allTextContents();
  const sort = page.getByLabel('Sort by');
  const search = page.getByLabel('Search domains');
  const status = page.getByRole('status').filter({ hasText: 'domains' });
  assert.deepEqual(await names(), ['Agenda', 'Billing', 'calls']);
  assert.equal(await status.innerText(), '3 domains · 1 without active memories');
  // No background domain is in the catalog, so the table has no column for hidden matches.
  assert.ok(await page.getByText('Hidden matches').isHidden());
  await page.getByText('1 more').click();
  await sort.selectOption({ label: 'Most lookups' });
  assert.deepEqual(await names(), ['Billing', 'calls', 'Agenda']);
  assert.ok(await page.getByText('receipt').isVisible());
  await sort.selectOption({ label: 'Fewest active memories' });
  assert.deepEqual(await names(), ['calls', 'Billing', 'Agenda']);
  await search.fill('REFUND');
  assert.deepEqual(await names(), ['Billing', 'Agenda']);
  assert.equal(await status.innerText(), '2 of 3 domains');
  // The page draws the table again after a change of a domain.
  await draw();
  assert.equal(await search.inputValue(), 'REFUND');
  assert.deepEqual(await names(), ['Billing', 'Agenda']);
});

test('The first filter after a domain link ends the link and keeps its domain', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'a'.repeat(64);
    state.catalog = { domains: [{ id: 'api', name: 'API' }], kinds: ['rule', 'fact'] };
    state.preferences = {};
    window.links = [];
    dropRecordLink = () => { links.push(location.hash); location.hash = `#/${state.digest}/records`; };
    projectApi = async () => [];
    location.hash = `#/${state.digest}/records?health=active&domain=api`;
    restoreView({ view: 'records' });
    document.body.append(h('main', {}, await recordsView()));
  });
  await page.getByLabel('Kind').selectOption('fact');
  await page.getByLabel('Search memories').fill('refund');
  const saved = await page.evaluate(() => {
    restoreView({ view: 'records' });
    return [links.length, state.recordTab, state.filters];
  });
  assert.deepEqual(saved, [1, 'active', { status: '', kind: 'fact', domain: 'api', q: 'refund' }]);
});

test('A selected memory stays in place when the toolbar changes its height', async t => {
  const page = await appPage(t);
  await page.evaluate(async () => {
    state.digest = 'example';
    state.catalog = { domains: [], kinds: ['rule'] };
    state.recordTab = 'active';
    projectApi = async () => Array.from({ length: 40 }, (_, n) => (
      { id: n + 1, status: 'active', kind: 'rule', scopes: '["project"]', text: 'Keep reference ' + n + '.' }));
    document.body.append(h('main', {}, await recordsView()));
  });
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 800 });
    const box = page.getByLabel('Select memory 20');
    await box.scrollIntoViewIfNeeded();
    const top = () => box.evaluate(node => Math.round(node.getBoundingClientRect().top));
    const before = await top();
    await box.press('Space');
    assert.ok(await page.getByText('1 memory selected').count());
    assert.equal(await top(), before);
    assert.ok(await box.evaluate(node => node === document.activeElement));
    await box.press('Space');
    assert.equal(await top(), before);
  }
});
