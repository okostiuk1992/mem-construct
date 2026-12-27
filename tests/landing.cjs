const assert = require('node:assert/strict');
const { after, before, test } = require('node:test');
const { pathToFileURL } = require('node:url');
const { chromium } = require('playwright-core');

const home = pathToFileURL('docs/index.html').href;

let browser;
before(async () => { browser = await chromium.launch({ channel: 'chrome' }); });
after(() => browser?.close());

for (const width of [320, 390, 1280]) {
  test(`Landing page at ${width}px`, async t => {
    const page = await browser.newPage({ viewport: { width, height: 740 } });
    t.after(() => page.close());
    page.setDefaultTimeout(3000);
    await page.goto(home);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);

    await page.click('a[href="#demo"]');
    assert.ok((await page.locator('#demo').boundingBox()).y >= 0);
    await page.click('#demo a[href="#use"]');
    const install = page.locator('section[aria-labelledby="use"]');
    const warning = install.locator('a[href="#upgrade"]');
    assert.equal(await warning.count(), 1);
    const box = await warning.boundingBox();
    assert.ok(box && box.y >= 0 && box.y + box.height <= 740);
    assert.match(await install.innerText(), /0\.4\.0.*Stop.*entire state directory.*uv tool install.*memc demo.*memc init/s);
    await warning.click();
    assert.match(await page.innerText('#upgrade'), /permanently deletes.*Stop all MemConstruct processes and hooks.*Back up the entire state directory/s);
    const upgrade = await page.locator('#upgrade').boundingBox();
    assert.ok(upgrade.y >= 0 && upgrade.y < 740);
    assert.match(await warning.innerText(), /entire state directory/);

    assert.match(await page.innerText('#setup'), /entire state directory.*memc doctor/s);
    assert.match(await page.innerText('#team-onboarding a[href="#upgrade"]'), /entire state directory/);
    for (const summary of await install.locator('summary').all()) {
      assert.ok((await summary.boundingBox()).height >= 44);
      const marker = () => summary.evaluate(node => getComputedStyle(node, '::before').transform);
      const initial = await marker();
      await summary.press('Enter');
      assert.notEqual(await marker(), initial);
      await summary.press('Space');
      assert.equal(await marker(), initial);
    }
    const copy = page.locator('.command button');
    assert.doesNotMatch(await page.locator('.command code').ariaSnapshot(), /\$/);
    const status = page.locator('.command [role="status"]');
    await page.evaluate(() => {
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: async text => { window.copied = text; } },
        configurable: true
      });
    });
    await copy.click();
    assert.equal(await page.evaluate(() => window.copied), 'memc demo');
    await status.filter({ hasText: 'Copied.' }).waitFor();
    await page.evaluate(() => {
      window.calls = 0;
      navigator.clipboard.writeText = () => new Promise(resolve => {
        window.calls++;
        window.finishCopy = resolve;
      });
    });
    await copy.click();
    assert.equal(await status.innerText(), '');
    assert.equal(await copy.getAttribute('aria-disabled'), 'true');
    await copy.evaluate(button => button.click());
    assert.equal(await page.evaluate(() => window.calls), 1);
    assert.equal(await status.innerText(), '');
    await page.evaluate(() => window.finishCopy());
    await status.filter({ hasText: 'Copied.' }).waitFor();
    await page.evaluate(() => {
      navigator.clipboard.writeText = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
    });
    await copy.click();
    await status.filter({ hasText: /manually/ }).waitFor();
    assert.equal(await page.evaluate(() => getSelection().toString()), 'memc demo');
    await page.evaluate(() => {
      getSelection().removeAllRanges();
      Object.defineProperty(navigator, 'clipboard', { value: undefined });
    });
    assert.equal(await page.evaluate(() => getSelection().toString()), '');
    await copy.click();
    await status.filter({ hasText: /manually/ }).waitFor();
    assert.equal(await page.evaluate(() => getSelection().toString()), 'memc demo');

    const views = page.locator('.gallery nav a');
    assert.equal(await views.count(), 6);
    for (const view of await views.all()) {
      await view.press('Enter');
      const href = await view.evaluate(link => link.href);
      const alt = await view.getAttribute('data-alt');
      assert.equal(await view.getAttribute('aria-current'), 'true');
      assert.equal(await page.locator('.preview').evaluate(link => link.href), href);
      const image = page.locator('.preview img');
      await image.evaluate(img => img.decode());
      assert.equal(await image.getAttribute('loading'), 'lazy');
      assert.deepEqual(await image.evaluate(img => [img.naturalWidth, img.naturalHeight]), [1440, 810]);
      assert.equal(await image.evaluate(img => img.src), href);
      assert.equal(await image.getAttribute('alt'), alt);
      assert.equal(await page.textContent('.gallery [role="status"]'), alt);
    }
    for (const key of ['ctrlKey', 'metaKey', 'shiftKey', 'altKey']) {
      const followsLink = await views.first().evaluate((link, key) => {
        const click = new MouseEvent('click', { [key]: true, cancelable: true });
        let allowed = false;
        link.addEventListener('click', event => {
          allowed = !event.defaultPrevented;
          event.preventDefault();
        }, { once: true });
        link.dispatchEvent(click);
        return allowed;
      }, key);
      assert.ok(followsLink);
    }
    for (const skill of await page.locator('.showcase nav a').all()) {
      await skill.click();
      await page.locator(await skill.getAttribute('href')).waitFor();
      assert.equal(await skill.getAttribute('aria-current'), 'location');
    }
  });
}
