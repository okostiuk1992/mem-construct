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
    state.preferences = {};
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
  await page.getByLabel('Sort by').selectOption('deliveries');
  assert.equal(await first.locator('.row-meta code').innerText(), '#1021');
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
    assert.ok(await detail.getByText('Verify again').isHidden());
    const rows = await tabs.evaluateAll(items => items.map(item => item.offsetTop));
    assert.equal(new Set(rows).size, width === 320 ? 2 : 1);
    for (const [index, label] of ['Summary', 'Verification', 'Related', 'History'].entries()) {
      await tabs.nth(index).press('Enter');
      assert.equal(await tabs.nth(index).getAttribute('aria-pressed'), 'true');
      assert.equal(await detail.locator(':scope > td > div > section:visible').getAttribute('aria-label'), label);
      assert.ok(await detail.getByText('Edit', { exact: true }).isVisible());
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      if (label === 'Verification') {
        await detail.getByRole('button', { name: 'Review source change' }).waitFor();
        assert.ok(await detail.getByRole('button', { name: 'Use in editor' }).isVisible());
        assert.equal(await detail.locator('.source-diff .removed').textContent(), '-Retry once.');
        assert.equal(await detail.locator('.source-diff .added').textContent(), '+Retry only once before asking for confirmation.');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
        assert.ok(await detail.getByText('Verify again').isVisible());
        await detail.getByLabel('What did you verify?').fill('I checked the export.');
      }
    }
    await tabs.nth(1).click();
    await first.locator('input').check();
    assert.equal(await detail.getByLabel('What did you verify?').inputValue(), 'I checked the export.');
    assert.ok(await detail.getByText('Verify again').isVisible());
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
    return document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2) === button;
  }));
  const sort = page.getByLabel('Sort by');
  const search = page.getByPlaceholder('Claim, evidence, proof, or example');
  assert.equal((await sort.boundingBox()).y, (await page.getByLabel('Status').boundingBox()).y);
  await page.getByRole('button', { name: 'Active (22)' }).click();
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
  await page.getByRole('button', { name: 'Domain suggestions (2)' }).click();
  for (const id of [7, 8]) {
    await page.locator('#review-domains-' + id).press('Enter');
    await dialog.getByText('Keep current').press('Enter');
    const target = id === 7 ? page.locator('#review-domains-8') : page.getByRole('button', { name: 'Needs attention (0)' });
    assert.ok(await target.evaluate(el => el === document.activeElement));
  }
});

test('A long domain check keeps the focus on Stop and leaves the focused row visible', async t => {
  const page = await appPage(t);
  await page.setViewportSize({ width: 320, height: 740 });
  await page.evaluate(async () => {
    state.catalog = { domains: [], kinds: ['rule'] };
    state.judge = 'Codex';
    state.recordTab = 'attention';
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
    return document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2) === button;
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
  await page.getByText('reading memory 2 of 30').waitFor();
  assert.ok(await stop.evaluate(el => el === document.activeElement));
  const reason = page.getByRole('button', { name: 'Catalog changed (29)' });
  await reason.click();
  await page.evaluate(() => finish());
  await page.getByText('reading memory 3 of 30').waitFor();
  assert.ok(await reason.evaluate(el => el === document.activeElement));
  await page.getByLabel('Select memory 15', { exact: true }).check();
  const exportSelected = page.getByRole('button', { name: 'Export selected' });
  await exportSelected.focus();
  await page.evaluate(() => finish());
  await page.getByText('reading memory 4 of 30').waitFor();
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
    const commit = 'a'.repeat(40);
    const line = { path: 'rules.md', line: 'Round down.', state: 'removed', commit };
    const records = [1, 2, 3].map(id => ({
      id, status: 'active', text: 'Refund rule ' + id, source_removed: true, source_lines: [line, line],
    }));
    records[0].drafts = [{ id: 87, text: 'Previous draft.', evidence: 'Old evidence.' }];
    window.requests = [];
    confirmRequest = async () => true;
    projectApi = async (path, options) => {
      if (path === 'health') { return { records, source_batch_max: 6 }; }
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
    document.body.append(h('main', {}, await healthView()));
  });
  const button = page.getByRole('button', { name: 'Review by commit (3)' });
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
      { status: 'active', scopes_catalog_changed: true },
      { status: 'active', deliveries: 0 },
      { status: 'contradicted' },
      { status: 'candidate', source_removed: true },
      { status: 'forgotten', check_failed: true },
    ].map((item, id) => ({ id: id + 1, text: 'Example ' + id, kind: 'rule', scopes: '[]', ...item }));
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
  await page.getByRole('button', { name: 'Needs attention (3)' }).click();
  const rows = page.locator('.memory-table tr.selectable');
  assert.equal(await rows.count(), 3);
  const byCommit = page.getByRole('link', { name: 'Review by commit' });
  assert.ok(await byCommit.isHidden());
  for (const [width, height] of [[320, 740], [640, 320], [768, 1024], [1280, 800]]) {
    await page.setViewportSize({ width, height });
    for (const label of ['Check failed', 'Contradicted', 'Catalog changed', 'Source changed']) {
      await page.getByRole('button', { name: label + ' (1)' }).click();
      assert.equal(await rows.count(), 1);
    }
    assert.ok(await rows.getByText('Recommendation ready').isVisible());
    await byCommit.focus();
    await page.evaluate(() => state.repaintDomains());
    assert.ok(await byCommit.evaluate(el => el === document.activeElement));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  }
  await page.evaluate(async () => document.querySelector('.memories').replaceWith(await recordsView()));
  assert.equal(await rows.count(), 1);
  assert.ok(await rows.getByText('Recommendation ready').isVisible());
  await page.evaluate(() => resolveAttention());
  assert.equal(await badge.textContent(), '');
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
